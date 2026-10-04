"""Idle-only, file-backed SQLite backup and restore for one local coordinator."""

from datetime import datetime, timezone
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import uuid

from .coordinator_lock import CoordinatorLock
from .schema import (
    CATALOG_VERSION, SUPPORTED_CATALOG_VERSIONS, WORKSPACE_VERSION,
    known_workspace_version, migrate_catalog, migrate_workspace,
)
from .session import connect, transaction
from ..kaggle_gate import custom_policy_is_valid, policy_is_valid, safe_identity


_FORMAT = "agent-platform-local-backup"
_FORMAT_VERSION = 1
_WORKSPACE_ID = re.compile(r"ws_[0-9a-f]{32}\Z")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z")
_ACCOUNT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_ACTIVE_RUN_STATES = {"PENDING", "QUEUED", "STARTING", "RUNNING", "CANCEL_REQUESTED"}
# The exact non-secret local Kaggle operational state. It is not free-form
# data-directory content: the gate derives the launch allowance from the number
# of reservation files, and reconciliation resolves an exact attempt through its
# package journal, so these paths are archived by name and verified by content.
_KAGGLE_STATE_FILES = (
    ("kaggle-smoke-policy.json", "kaggle_policy"),
    ("kaggle-custom-policy.json", "kaggle_custom_policy"),
    ("kaggle-verified-identity.json", "kaggle_identity"),
    ("kaggle-runtime-profile.json", "kaggle_runtime_profile"),
)
_KAGGLE_PACKAGE_FILES = (
    ("intent.json", "kaggle_package_intent"),
    ("receipt.json", "kaggle_package_receipt"),
    ("kernel.ipynb", "kaggle_package_kernel"),
)
_KAGGLE_STATE_KINDS = dict(_KAGGLE_STATE_FILES)
_KAGGLE_PACKAGE_KINDS = dict(_KAGGLE_PACKAGE_FILES)
_KAGGLE_RESERVATIONS = "kaggle-smoke-reservations"
_KAGGLE_CUSTOM_RESERVATIONS = "kaggle-custom-reservations"
# Each reservation directory keeps its own filename contract and its own record kind,
# so a restored custom allowance preserves exactly the custom spend it recorded and
# can never be confused with the separate smoke allowance.
_RESERVATION_ROOTS = {
    _KAGGLE_RESERVATIONS: frozenset({"smoke", "runtime_probe"}),
    _KAGGLE_CUSTOM_RESERVATIONS: frozenset({"custom"}),
}
_KAGGLE_PACKAGES = "kaggle-packages"
# Written locks and partial writes are transient platform files, never state.
_KAGGLE_TRANSIENT_SUFFIXES = (".lock", ".tmp")
_RESERVATION_FILE = re.compile(r"([0-9a-f]{64})\.json\.(run_[0-9a-f]{32})\.json\Z")
_ATTEMPT_ID = re.compile(r"[0-9a-f]{32}\Z")
_RUN_ID = re.compile(r"run_[0-9a-f]{32}\Z")
_KAGGLE_PATH_FIELDS = ("bundle_ref", "package_path")
_SAFE_ACCOUNT_FIELDS = {
    "account_ref", "provider", "state", "identity_verified", "credential_present",
    "alias", "username", "observed_at", "required_action", "refresh_detail",
    "capabilities", "quota", "sessions", "session_count", "sessions_observed_at",
    "sessions_stale", "stale", "discovery_error", "quota_stale", "quota_error",
}


class LocalBackup:
    """Concrete filesystem/SQLite adapter; never starts or stops the coordinator."""

    def backup(self, data_dir: Path, destination: Path) -> dict:
        source = self._existing_directory(data_dir, "data directory")
        catalog_path = source / "catalog.sqlite3"
        self._regular_file(catalog_path, "catalog database")
        target = self._new_destination(destination, "backup destination")
        self._disjoint(source, target, "Backup destination must be outside the live data directory")

        lock = CoordinatorLock(source / "coordinator.lock")
        lock.acquire()
        stage = None
        try:
            inventory, reasons = self._inspect_source(source)
            if reasons:
                detail = "\n".join(f"- {item}" for item in reasons)
                raise RuntimeError("Backup refused because local work is not quiescent:\n" + detail)
            catalog_version = inventory["catalog_version"]

            stage = self._stage_directory(target, "backup")
            file_records = []
            catalog_copy = stage / "catalog.sqlite3"
            self._sqlite_backup(catalog_path, catalog_copy, scrub_auth=True)
            self._verify_database(catalog_copy, catalog_version, "catalog snapshot")
            self._verify_catalog_auth_empty(catalog_copy)
            file_records.append(self._file_record(catalog_copy, "catalog.sqlite3", "catalog"))

            for workspace in inventory["workspaces"]:
                rel = workspace["path"]
                output = stage.joinpath(*PurePosixPath(rel).parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                self._sqlite_backup(source / "workspaces" / f"{workspace['id']}.sqlite3", output)
                self._verify_database(
                    output, workspace["schema_version"], f"workspace {workspace['id']} snapshot")
                file_records.append(self._file_record(output, rel, "workspace_database"))

            for path, relative in self._tree_files(source / "artifacts", "artifacts"):
                copied = self._copy_file(path, stage, relative)
                file_records.append(self._file_record(copied, relative, "run_artifact"))

            for request in inventory["requests"]:
                request_root = source / "research" / request["id"]
                if request_root.exists():
                    self._reject_link(request_root, "research request artifact directory")
                    # Retain the authoritative final proposal source and diff. Transient
                    # runtime scratch, logs, and unrelated request files are out of scope.
                    authoritative = [(request_root / "proposed.diff", f"research/{request['id']}/proposed.diff")]
                    authoritative.extend(self._tree_files(
                        request_root / "source", f"research/{request['id']}/source"
                    ))
                    for path, relative in authoritative:
                        if not path.exists():
                            continue
                        copied = self._copy_file(path, stage, relative)
                        file_records.append(self._file_record(copied, relative, "research_artifact"))

            file_records.extend(self._kaggle_state_records(source, stage))

            file_records.sort(key=lambda item: item["path"])
            self._verify_report_artifacts(stage, inventory["requests"])
            manifest = {
                "format": _FORMAT,
                "format_version": _FORMAT_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "catalog_schema_version": catalog_version,
                "workspace_schema_version": inventory["workspace_schema_version"],
                "workspaces": inventory["workspaces"],
                "requests": inventory["requests"],
                "files": file_records,
            }
            (stage / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            self._verify_bundle(stage)
            stage.rename(target)
            stage = None
            return {
                "backup": str(target),
                "workspace_count": len(inventory["workspaces"]),
                "request_count": len(inventory["requests"]),
                "file_count": len(file_records),
            }
        finally:
            if stage is not None:
                self._remove_stage(stage, target, "backup")
            lock.release()

    def restore(self, backup_dir: Path, destination: Path) -> dict:
        backup = self._existing_directory(backup_dir, "backup directory")
        target = self._new_destination(destination, "restore destination")
        self._disjoint(backup, target, "Restore destination must be separate from the backup")
        inventory = self._verify_bundle(backup)
        archived_catalog_version = self._known_catalog_version(
            inventory.get("catalog_schema_version"), "Backup catalog")
        archived_workspace_version = self._known_workspace_version(
            inventory.get("workspace_schema_version"), "Backup workspace")
        stage = self._stage_directory(target, "restore")
        try:
            for record in inventory["files"]:
                relative = record["path"]
                source = backup.joinpath(*PurePosixPath(relative).parts)
                copied = self._copy_file(source, stage, relative)
                if copied.stat().st_size != record["size_bytes"] or self._sha256(copied) != record["sha256"]:
                    raise ValueError(f"Backup file changed while restoring: {relative}")

            self._verify_database(stage / "catalog.sqlite3", archived_catalog_version, "restored catalog")
            if archived_catalog_version != CATALOG_VERSION:
                # Only the staged restored copy advances, and only through the
                # application's own migrations; the archive and the source data
                # directory stay untouched.
                self._migrate_staged_catalog(stage / "catalog.sqlite3")
                self._verify_database(stage / "catalog.sqlite3", CATALOG_VERSION, "restored catalog")
            self._verify_catalog_auth_empty(stage / "catalog.sqlite3")
            catalog_inventory = self._inspect_restored_catalog(stage)
            if catalog_inventory["workspaces"] != inventory["workspaces"]:
                raise ValueError("Restored catalog workspace IDs or paths differ from the manifest")
            if catalog_inventory["requests"] != inventory["requests"]:
                raise ValueError("Restored workspace request IDs differ from the manifest")
            _, active_reasons = self._inspect_source(stage)
            if active_reasons:
                raise ValueError("Backup contains work that is not safe to restore offline:\n- " + "\n- ".join(active_reasons))
            self._verify_report_artifacts(stage, catalog_inventory["requests"])
            if archived_workspace_version != WORKSPACE_VERSION:
                # Only the staged copies advance, and only through the application's
                # own additive migration; the archive, its manifest and the source
                # data directory keep their original bytes and hashes.
                for workspace in catalog_inventory["workspaces"]:
                    self._migrate_staged_workspace(
                        stage.joinpath(*PurePosixPath(workspace["path"]).parts), archived_workspace_version)
                self._reindex_staged_workspaces(stage, catalog_inventory["workspaces"])
                self._verify_database(stage / "catalog.sqlite3", CATALOG_VERSION, "restored catalog")
                self._verify_catalog_auth_empty(stage / "catalog.sqlite3")
            for workspace in catalog_inventory["workspaces"]:
                self._verify_database(
                    stage.joinpath(*PurePosixPath(workspace["path"]).parts),
                    WORKSPACE_VERSION,
                    f"restored workspace {workspace['id']}",
                )
            # A restored directory must never be launchable on its own: the policy
            # flags are cleared (every limit is retained), then the copied package
            # journals are rebound to the restored paths and the staged state is
            # re-verified against the restored root before publication.
            policy_state = self._disable_staged_policy(stage)
            journals = self._rebase_kaggle_journals(stage, target)
            self._rebase_bundle_references(stage, target, catalog_inventory["workspaces"])
            self._verify_staged_kaggle_handles(stage, target, catalog_inventory["workspaces"])
            kaggle_state = self._verify_operational_state(stage, required_root=target)
            for workspace in catalog_inventory["workspaces"]:
                self._verify_database(
                    stage.joinpath(*PurePosixPath(workspace["path"]).parts),
                    WORKSPACE_VERSION,
                    f"restored workspace {workspace['id']}",
                )
            stage.rename(target)
            stage = None
            return {
                "data_dir": str(target),
                "catalog": str(target / "catalog.sqlite3"),
                "workspace_count": len(inventory["workspaces"]),
                "request_count": len(inventory["requests"]),
                "scheduler_started": False,
                "kaggle_state": {
                    "policy_present": policy_state["policy_present"],
                    "policy_enabled": kaggle_state["policy_enabled"],
                    "policy_changed_fields": policy_state["policy_changed_fields"],
                    "retained_limits": policy_state["limits"],
                    "reservations_preserved": kaggle_state["reservations"],
                    "packages_preserved": kaggle_state["packages"],
                    "custom_policy_present": policy_state["custom_policy_present"],
                    "custom_policy_enabled": kaggle_state["custom_policy_enabled"],
                    "custom_policy_changed_fields": policy_state["custom_policy_changed_fields"],
                    "custom_retained_limits": policy_state["custom_limits"],
                    "custom_reservations_preserved": kaggle_state["custom_reservations"],
                    "journals_rebased": journals,
                },
            }
        finally:
            if stage is not None:
                self._remove_stage(stage, target, "restore")

    def _inspect_source(self, data_dir: Path) -> tuple[dict, list[str]]:
        catalog_path = data_dir / "catalog.sqlite3"
        # A known catalog version is read first and then verified strictly, so a
        # readable v3 data directory is archived at its real version instead of
        # being migrated or rewritten here.
        catalog_version = self._known_catalog_version(self._database_version(catalog_path), "Source catalog")
        self._verify_database(catalog_path, catalog_version, "source catalog")
        workspaces = []
        requests = []
        reasons = []
        with self._readonly(catalog_path) as catalog:
            self._verify_account_metadata(catalog)
            for row in catalog.execute(
                "SELECT id,database_name,provisioning_state,schema_version FROM workspaces ORDER BY id"
            ):
                workspace_id = row["id"]
                if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
                    raise ValueError("Catalog contains a workspace ID outside the generated path contract")
                expected = f"workspaces/{workspace_id}.sqlite3"
                if row["database_name"] != expected:
                    raise ValueError(f"Catalog workspace {workspace_id} has an invalid database path")
                if row["provisioning_state"] not in {"READY", "FAILED"}:
                    reasons.append(f"workspace {workspace_id} is {row['provisioning_state']}")
                workspace_version = self._known_workspace_version(
                    row["schema_version"], f"Workspace {workspace_id}")
                db_path = data_dir / "workspaces" / f"{workspace_id}.sqlite3"
                self._regular_file(db_path, f"workspace {workspace_id} database")
                self._verify_database(db_path, workspace_version, f"workspace {workspace_id}")
                workspaces.append({
                    "id": workspace_id,
                    "path": expected,
                    "provisioning_state": row["provisioning_state"],
                    "schema_version": workspace_version,
                })
                with self._readonly(db_path) as workspace_db:
                    for job in workspace_db.execute(
                        "SELECT id,kind,state FROM jobs WHERE state IN ('pending','running') ORDER BY id"
                    ):
                        reasons.append(
                            f"workspace {workspace_id} has {job['state']} job {job['id']} ({job['kind']})"
                        )
                    for run in workspace_db.execute(
                        "SELECT id,status FROM runs WHERE status IN "
                        "('PENDING','QUEUED','STARTING','RUNNING','CANCEL_REQUESTED') ORDER BY id"
                    ):
                        reasons.append(
                            f"workspace {workspace_id} has active run {run['id']} ({run['status']})"
                        )
                    for request_row in workspace_db.execute("SELECT id,payload FROM requests ORDER BY id"):
                        payload = self._json_object(request_row["payload"], "research request")
                        request_id = request_row["id"]
                        if (not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id)
                                or payload.get("id") != request_id):
                            raise ValueError("Workspace contains a research request outside its ID contract")
                        if payload.get("workspace_id") != workspace_id:
                            raise ValueError(f"Research request {request_id} has a mismatched workspace")
                        status = payload.get("status")
                        if status in {"PENDING", "RUNNING"}:
                            reasons.append(f"workspace {workspace_id} has active research request {request_id} ({status})")
                        requests.append({"id": request_id, "workspace_id": workspace_id})

            for job in catalog.execute(
                "SELECT id,account_ref,state FROM account_refresh_jobs "
                "WHERE state IN ('pending','running') ORDER BY id"
            ):
                reasons.append(
                    f"catalog has {job['state']} account refresh job {job['id']} ({job['account_ref']})"
                )
        if len({request["id"] for request in requests}) != len(requests):
            raise ValueError("Research request IDs must be unique across workspaces for path-safe backup")
        requests.sort(key=lambda item: (item["workspace_id"], item["id"]))
        workspaces.sort(key=lambda item: item["id"])
        # A single manifest field describes the archived workspace shape, so a data
        # directory that mixes released workspace versions is refused instead of
        # being archived under one of them.
        versions = {item["schema_version"] for item in workspaces}
        if len(versions) > 1:
            raise ValueError("Data directory mixes workspace schema versions")
        return {
            "workspaces": workspaces,
            "requests": requests,
            "catalog_version": catalog_version,
            "workspace_schema_version": versions.pop() if versions else WORKSPACE_VERSION,
        }, sorted(reasons)

    def _inspect_restored_catalog(self, data_dir: Path) -> dict:
        catalog_path = data_dir / "catalog.sqlite3"
        workspaces = []
        requests = []
        with self._readonly(catalog_path) as catalog:
            self._verify_account_metadata(catalog)
            for row in catalog.execute(
                "SELECT id,database_name,provisioning_state,schema_version FROM workspaces ORDER BY id"
            ):
                workspace_id = row["id"]
                if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
                    raise ValueError("Restored catalog has an invalid workspace ID")
                expected = f"workspaces/{workspace_id}.sqlite3"
                if row["database_name"] != expected:
                    raise ValueError(f"Restored catalog entry for {workspace_id} is incompatible")
                if row["provisioning_state"] not in {"READY", "FAILED"}:
                    raise ValueError(f"Restored workspace {workspace_id} was not quiescent")
                workspace_path = data_dir / "workspaces" / f"{workspace_id}.sqlite3"
                self._regular_file(workspace_path, f"restored workspace {workspace_id} database")
                workspaces.append({
                    "id": workspace_id,
                    "path": expected,
                    "provisioning_state": row["provisioning_state"],
                    "schema_version": self._known_workspace_version(
                        row["schema_version"], f"Restored workspace {workspace_id}"),
                })
                with self._readonly(workspace_path) as workspace_db:
                    for request_row in workspace_db.execute("SELECT id,payload FROM requests ORDER BY id"):
                        payload = self._json_object(request_row["payload"], "restored research request")
                        request_id = request_row["id"]
                        if (not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id)
                                or payload.get("id") != request_id
                                or payload.get("workspace_id") != workspace_id):
                            raise ValueError("Restored research request identity does not match its database")
                        requests.append({"id": request_id, "workspace_id": workspace_id})
        if len({request["id"] for request in requests}) != len(requests):
            raise ValueError("Restored research request IDs are not unique")
        return {
            "workspaces": sorted(workspaces, key=lambda item: item["id"]),
            "requests": sorted(requests, key=lambda item: (item["workspace_id"], item["id"])),
        }

    def _verify_account_metadata(self, catalog: sqlite3.Connection) -> None:
        for row in catalog.execute("SELECT account_ref,provider,payload FROM account_snapshots ORDER BY account_ref"):
            payload = self._json_object(row["payload"], "account snapshot")
            if (
                not isinstance(row["account_ref"], str)
                or not _ACCOUNT_REF.fullmatch(row["account_ref"])
                or row["provider"] != "kaggle"
                or payload.get("account_ref") != row["account_ref"]
                or payload.get("provider") != "kaggle"
                or set(payload) - _SAFE_ACCOUNT_FIELDS
            ):
                raise ValueError("Catalog account snapshot is outside the safe metadata contract")

    def _verify_report_artifacts(self, data_dir: Path, requests: list[dict]) -> None:
        for request in requests:
            workspace_path = data_dir / "workspaces" / f"{request['workspace_id']}.sqlite3"
            with self._readonly(workspace_path) as workspace_db:
                row = workspace_db.execute("SELECT payload FROM requests WHERE id=?", (request["id"],)).fetchone()
            if row is None:
                raise ValueError(f"Research request {request['id']} is missing from its workspace database")
            payload = self._json_object(row["payload"], "research request")
            report = payload.get("report")
            if not isinstance(report, dict) or not report.get("code_diff"):
                continue
            relative = report.get("code_diff")
            diff_hash = report.get("diff_sha256")
            parts = self._relative_parts(relative)
            if len(parts) < 2 or parts[0] != request["id"] or parts[-1] != "proposed.diff":
                raise ValueError(f"Research request {request['id']} has an invalid saved diff path")
            diff = data_dir.joinpath("research", *parts)
            request_root = (data_dir / "research" / request["id"]).resolve()
            resolved = diff.resolve(strict=True)
            try:
                resolved.relative_to(request_root)
            except ValueError as exc:
                raise ValueError(f"Research request {request['id']} diff escapes its artifact directory") from exc
            self._regular_file(resolved, f"research request {request['id']} diff")
            if not isinstance(diff_hash, str) or not _SHA256.fullmatch(diff_hash) or self._sha256(resolved) != diff_hash:
                raise ValueError(f"Research request {request['id']} diff does not match its stored SHA-256")

    def _rebase_bundle_references(self, data_dir: Path, target: Path, workspaces: list[dict]) -> None:
        for workspace in workspaces:
            db_path = data_dir.joinpath(*PurePosixPath(workspace["path"]).parts)
            with closing(sqlite3.connect(db_path)) as connection:
                rows = connection.execute(
                    "SELECT e.run_id,e.handle FROM run_execution AS e ORDER BY e.run_id"
                ).fetchall()
                for run_id, raw in rows:
                    handle = self._json_object(raw, "run execution handle")
                    changed = False
                    bundle_ref = handle.get("bundle_ref")
                    if bundle_ref:
                        if not isinstance(bundle_ref, str):
                            raise ValueError(f"Run {run_id} has a malformed bundle reference")
                        # Remote references and opaque runtime handles are preserved. A local
                        # artifact reference is rebased only when its path shape and pinned
                        # bundle manifest identify the copied, run-owned artifact directory.
                        if "://" not in bundle_ref:
                            expected_name = str(run_id)
                            source_ref = Path(bundle_ref)
                            if (source_ref.is_absolute() and source_ref.name == expected_name
                                    and source_ref.parent.name == "artifacts"):
                                copied_root = data_dir / "artifacts" / expected_name
                                self._reject_link(copied_root, f"run {run_id} artifact directory")
                                expected_manifest = handle.get("manifest_sha256")
                                manifest_path = copied_root / "manifest.json"
                                self._regular_file(manifest_path, f"run {run_id} artifact manifest")
                                if (
                                    not isinstance(expected_manifest, str)
                                    or not _SHA256.fullmatch(expected_manifest)
                                    or self._sha256(manifest_path) != expected_manifest
                                ):
                                    raise ValueError(f"Run {run_id} local bundle does not match its pinned manifest hash")
                                handle["bundle_ref"] = str((target / "artifacts" / expected_name).resolve())
                                changed = True
                    # A provider handle nested in the row carries the same two local
                    # path fields, so it is rebound with the same bounded rule.
                    if self._rebase_handle_paths(handle, data_dir, target):
                        changed = True
                    if changed:
                        connection.execute(
                            "UPDATE run_execution SET handle=? WHERE run_id=?",
                            (json.dumps(handle, sort_keys=True, allow_nan=False), run_id),
                        )
                connection.commit()

    def _rebase_handle_paths(self, handle: dict, data_dir: Path, target: Path) -> bool:
        """Rebind the two known local path fields of one handle; every other field is untouched."""
        changed = False
        for key in _KAGGLE_PATH_FIELDS:
            value = handle.get(key)
            if isinstance(value, str):
                rebound = self._rebound_local_path(value, data_dir, target)
                if rebound is not None and rebound != value:
                    handle[key] = rebound
                    changed = True
        nested = handle.get("handle")
        if isinstance(nested, str):
            try:
                inner = json.loads(nested)
            except ValueError:
                return changed
            if isinstance(inner, dict) and self._rebase_handle_paths(inner, data_dir, target):
                handle["handle"] = json.dumps(inner, sort_keys=True, allow_nan=False)
                changed = True
        return changed

    def _rebound_local_path(self, value: str, data_dir: Path, target: Path) -> str | None:
        """Map a copied local run path to its restored location, or None when it is not one."""
        if "://" in value:
            return None
        path = Path(value)
        if not path.is_absolute():
            return None
        if (path.name == "kernel.ipynb" and _ATTEMPT_ID.fullmatch(path.parent.name)
                and path.parent.parent.name == _KAGGLE_PACKAGES):
            copied = data_dir / _KAGGLE_PACKAGES / path.parent.name / "kernel.ipynb"
            if copied.exists():
                return str((target / _KAGGLE_PACKAGES / path.parent.name / "kernel.ipynb").resolve())
            return None
        if path.parent.name == "artifacts" and _RUN_ID.fullmatch(path.name):
            if (data_dir / "artifacts" / path.name).exists():
                return str((target / "artifacts" / path.name).resolve())
            return None
        return None

    def _kaggle_state_records(self, source: Path, stage: Path) -> list[dict]:
        """Archive only the exact known local Kaggle state files, never other data-directory content."""
        records = []
        for name, kind in _KAGGLE_STATE_FILES:
            path = source / name
            if not path.exists():
                continue
            self._regular_file(path, f"local Kaggle state {name}")
            records.append(self._file_record(self._copy_file(path, stage, name), name, kind))
        records.extend(self._reservation_records(source, stage))
        records.extend(self._package_records(source, stage))
        return records

    def _reservation_records(self, source: Path, stage: Path) -> list[dict]:
        records = []
        for root_name, kinds in _RESERVATION_ROOTS.items():
            root = source / root_name
            if not root.exists():
                continue
            self._reject_link(root, f"local Kaggle reservation directory {root_name}")
            if not root.is_dir():
                raise ValueError("Local Kaggle reservation state must be a directory")
            for entry in sorted(os.scandir(root), key=lambda item: item.name):
                if entry.name.endswith(_KAGGLE_TRANSIENT_SUFFIXES):
                    continue
                path = Path(entry.path)
                self._reject_link(path, "local Kaggle reservation")
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError(f"Local Kaggle reservation state has a non-file entry: {entry.name}")
                if not _RESERVATION_FILE.fullmatch(entry.name):
                    raise ValueError(f"Unexpected file in the local Kaggle reservation directory: {entry.name}")
                self._verify_reservation(path, entry.name, kinds)
                relative = f"{root_name}/{entry.name}"
                copied = self._copy_file(path, stage, relative)
                records.append(self._file_record(copied, relative, "kaggle_reservation"))
        return records

    def _package_records(self, source: Path, stage: Path) -> list[dict]:
        root = source / _KAGGLE_PACKAGES
        if not root.exists():
            return []
        self._reject_link(root, "local Kaggle package directory")
        if not root.is_dir():
            raise ValueError("Local Kaggle package state must be a directory")
        records = []
        for attempt in sorted(os.scandir(root), key=lambda item: item.name):
            if attempt.name.endswith(_KAGGLE_TRANSIENT_SUFFIXES):
                continue
            attempt_root = Path(attempt.path)
            self._reject_link(attempt_root, "local Kaggle package attempt")
            if not attempt.is_dir(follow_symlinks=False) or not _ATTEMPT_ID.fullmatch(attempt.name):
                raise ValueError(f"Unexpected entry in the local Kaggle package directory: {attempt.name}")
            for name, kind in _KAGGLE_PACKAGE_FILES:
                path = attempt_root / name
                if not path.exists():
                    continue
                relative = f"{_KAGGLE_PACKAGES}/{attempt.name}/{name}"
                copied = self._copy_file(path, stage, relative)
                records.append(self._file_record(copied, relative, kind))
            for entry in sorted(os.scandir(attempt_root), key=lambda item: item.name):
                if entry.name in _KAGGLE_PACKAGE_KINDS or entry.name.endswith(_KAGGLE_TRANSIENT_SUFFIXES):
                    continue
                raise ValueError(f"Unexpected file in a local Kaggle package attempt: {entry.name}")
        return records

    def _verify_operational_state(self, data_dir: Path, *, required_root: Path | None = None) -> dict:
        """Validate the known local Kaggle state; damaged, unexpected or escaped state is refused."""
        state = {"policy_present": False, "policy_enabled": False, "max_runs": None,
                 "custom_policy_present": False, "custom_policy_enabled": False,
                 "custom_max_runs": None, "custom_reservations": 0,
                 "reservations": 0, "packages": 0}
        policy_path = data_dir / "kaggle-smoke-policy.json"
        if policy_path.exists():
            self._regular_file(policy_path, "local Kaggle smoke policy")
            policy = self._json_object(policy_path.read_text(encoding="utf-8"), "local Kaggle smoke policy")
            if not policy_is_valid(policy):
                raise ValueError("Local Kaggle smoke policy is invalid")
            state["policy_present"] = True
            state["policy_enabled"] = bool(policy["enabled"])
            state["max_runs"] = policy["max_runs"]
        custom_path = data_dir / "kaggle-custom-policy.json"
        if custom_path.exists():
            self._regular_file(custom_path, "local Kaggle custom policy")
            custom = self._json_object(custom_path.read_text(encoding="utf-8"), "local Kaggle custom policy")
            if not custom_policy_is_valid(custom):
                raise ValueError("Local Kaggle custom policy is invalid")
            state["custom_policy_present"] = True
            state["custom_policy_enabled"] = bool(custom["enabled"])
            state["custom_max_runs"] = custom["max_runs"]
        for name in ("kaggle-verified-identity.json", "kaggle-runtime-profile.json"):
            path = data_dir / name
            if path.exists():
                self._regular_file(path, f"local Kaggle state {name}")
                self._json_object(path.read_text(encoding="utf-8"), f"local Kaggle state {name}")
        for root_name, kinds in _RESERVATION_ROOTS.items():
            reservations_root = data_dir / root_name
            if not reservations_root.is_dir():
                continue
            for entry in sorted(os.scandir(reservations_root), key=lambda item: item.name):
                if entry.name.endswith(_KAGGLE_TRANSIENT_SUFFIXES):
                    continue
                if not _RESERVATION_FILE.fullmatch(entry.name):
                    raise ValueError(f"Unexpected file in the local Kaggle reservation directory: {entry.name}")
                self._verify_reservation(Path(entry.path), entry.name, kinds)
                if root_name == _KAGGLE_CUSTOM_RESERVATIONS:
                    state["custom_reservations"] += 1
                else:
                    state["reservations"] += 1
        packages_root = data_dir / _KAGGLE_PACKAGES
        if packages_root.is_dir():
            for attempt in sorted(os.scandir(packages_root), key=lambda item: item.name):
                if attempt.name.endswith(_KAGGLE_TRANSIENT_SUFFIXES):
                    continue
                if not _ATTEMPT_ID.fullmatch(attempt.name):
                    raise ValueError(f"Unexpected entry in the local Kaggle package directory: {attempt.name}")
                self._verify_package_journal(data_dir, attempt.name, required_root=required_root)
                state["packages"] += 1
        return state

    def _verify_reservation(self, path: Path, name: str, kinds: frozenset[str] | None = None) -> dict:
        """A reservation keeps the gate's exact filename contract: it is the spent allowance."""
        self._regular_file(path, f"local Kaggle reservation {name}")
        match = _RESERVATION_FILE.fullmatch(name)
        record = self._json_object(path.read_text(encoding="utf-8"), f"local Kaggle reservation {name}")
        account_ref = record.get("account_ref")
        run_id = record.get("run_id")
        if (match is None or record.get("policy_version") != 1
                or record.get("kind") not in (kinds or frozenset({"smoke", "runtime_probe"}))
                or not safe_identity(account_ref) or not isinstance(run_id, str)
                or not _RUN_ID.fullmatch(run_id) or run_id != match.group(2)
                or hashlib.sha256(account_ref.encode()).hexdigest() != match.group(1)):
            raise ValueError(f"Local Kaggle reservation {name} does not match its account and run identity")
        return record

    def _verify_package_journal(self, data_dir: Path, attempt_id: str,
                                *, required_root: Path | None = None) -> dict:
        """Verify one package attempt against its immutable intent and pinned run bundle."""
        attempt_root = data_dir / _KAGGLE_PACKAGES / attempt_id
        self._reject_link(attempt_root, "local Kaggle package attempt")
        if not any((attempt_root / name).exists() for name, _ in _KAGGLE_PACKAGE_FILES):
            return {}
        intent_path = attempt_root / "intent.json"
        if not intent_path.exists():
            raise ValueError(f"Kaggle package attempt {attempt_id} has no durable submission intent")
        intent = self._json_object(intent_path.read_text(encoding="utf-8"), "Kaggle submission intent")
        run_id = intent.get("run_id")
        if intent.get("attempt_id") != attempt_id or not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"Kaggle submission intent {attempt_id} does not match its attempt directory")
        self._verify_self_digest(intent, "intent_sha256", "Kaggle submission intent")
        for key in _KAGGLE_PATH_FIELDS:
            value = intent.get(key)
            if not isinstance(value, str) or "://" in value or not Path(value).is_absolute():
                raise ValueError(f"Kaggle submission intent {attempt_id} has no local {key}")
            if required_root is not None and not Path(value).is_relative_to(required_root):
                raise ValueError(f"Kaggle submission intent {attempt_id} {key} escapes the restored data directory")
        package_path = Path(intent["package_path"])
        if (package_path.name != "kernel.ipynb" or package_path.parent.name != attempt_id
                or package_path.parent.parent.name != _KAGGLE_PACKAGES):
            raise ValueError(f"Kaggle submission intent {attempt_id} package path is outside its private attempt directory")
        bundle_ref = Path(intent["bundle_ref"])
        if bundle_ref.name != run_id or bundle_ref.parent.name != "artifacts":
            raise ValueError(f"Kaggle submission intent {attempt_id} bundle reference is not the run artifact directory")
        if package_path.parent.parent.parent != bundle_ref.parent.parent:
            raise ValueError(f"Kaggle submission intent {attempt_id} references two different local data directories")
        kernel = attempt_root / "kernel.ipynb"
        self._regular_file(kernel, f"Kaggle package {attempt_id}")
        if self._sha256(kernel) != intent.get("package_sha256"):
            raise ValueError("Kaggle package changed after the durable submission intent was recorded")
        manifest_path = data_dir / "artifacts" / run_id / "manifest.json"
        self._regular_file(manifest_path, f"Kaggle package {attempt_id} run bundle manifest")
        if self._sha256(manifest_path) != intent.get("manifest_sha256"):
            raise ValueError(f"Kaggle package {attempt_id} run bundle does not match its pinned manifest hash")
        receipt_path = attempt_root / "receipt.json"
        if receipt_path.exists():
            receipt = self._json_object(receipt_path.read_text(encoding="utf-8"), "Kaggle provider receipt")
            self._verify_self_digest(receipt, "receipt_sha256", "Kaggle provider receipt")
            if receipt.get("intent_sha256") != intent.get("intent_sha256"):
                raise ValueError("Kaggle provider receipt belongs to a different immutable attempt intent")
        return intent

    def _verify_staged_kaggle_handles(self, data_dir: Path, target: Path, workspaces: list[dict]) -> None:
        """A restored provider handle must match its journal and resolve inside the restored root."""
        for workspace in workspaces:
            db_path = data_dir.joinpath(*PurePosixPath(workspace["path"]).parts)
            with self._readonly(db_path) as connection:
                for row in connection.execute("SELECT run_id,handle FROM run_execution ORDER BY run_id"):
                    handle = self._json_object(row["handle"], "run execution handle")
                    nested = handle.get("handle")
                    if not isinstance(nested, str):
                        continue
                    try:
                        value = json.loads(nested)
                    except ValueError:
                        continue
                    if not isinstance(value, dict) or value.get("adapter") != "kaggle-v1":
                        continue
                    attempt_id = value.get("attempt_id")
                    if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
                        raise ValueError(f"Restored run {row['run_id']} has a malformed Kaggle attempt identity")
                    intent_path = data_dir / _KAGGLE_PACKAGES / attempt_id / "intent.json"
                    if not intent_path.exists():
                        # An archive without the optional package journals stays
                        # restorable; its untouched handle is simply not usable.
                        continue
                    intent = self._json_object(intent_path.read_text(encoding="utf-8"), "Kaggle submission intent")
                    for key in _KAGGLE_PATH_FIELDS + ("adapter", "attempt_id", "run_id", "account_ref",
                                                      "username", "slug", "manifest_sha256", "package_sha256"):
                        if value.get(key) != intent.get(key):
                            raise ValueError(
                                f"Restored run {row['run_id']} handle differs from its durable submission intent")
                    for key in _KAGGLE_PATH_FIELDS:
                        if not Path(value[key]).is_relative_to(target):
                            raise ValueError(
                                f"Restored run {row['run_id']} handle {key} is outside the restored data directory")

    def _disable_staged_policy(self, data_dir: Path) -> dict:
        """Clear only the launch flags of a restored policy, keeping every recorded limit."""
        result = {"policy_present": False, "policy_changed_fields": [], "limits": None,
                  "custom_policy_present": False, "custom_policy_changed_fields": [],
                  "custom_limits": None}
        path = data_dir / "kaggle-smoke-policy.json"
        if path.exists():
            policy = self._json_object(path.read_text(encoding="utf-8"), "restored Kaggle smoke policy")
            if not policy_is_valid(policy):
                raise ValueError("Restored Kaggle smoke policy is invalid")
            result["limits"] = {key: policy.get(key) for key in (
                "account_ref", "username", "max_runs", "max_runtime_seconds", "max_package_bytes",
                "target_python", "accelerator", "data_scope")}
            policy["enabled"] = False
            policy["launch_authorized"] = False
            if not policy_is_valid(policy):
                raise ValueError("Restored Kaggle smoke policy cannot be disabled without changing its limits")
            path.write_text(json.dumps(policy, sort_keys=True, indent=2), encoding="utf-8")
            result.update(policy_present=True, policy_changed_fields=["enabled", "launch_authorized"])
        custom_path = data_dir / "kaggle-custom-policy.json"
        if custom_path.exists():
            custom = self._json_object(custom_path.read_text(encoding="utf-8"), "restored Kaggle custom policy")
            if not custom_policy_is_valid(custom):
                raise ValueError("Restored Kaggle custom policy is invalid")
            result["custom_limits"] = {key: custom.get(key) for key in (
                "account_ref", "username", "max_runs", "max_runtime_seconds", "max_package_bytes",
                "max_input_bytes", "max_output_bytes", "target_python", "accelerator", "data_scope",
                "allowed_recipes", "allowed_competitions", "allowed_datasets")}
            custom["enabled"] = False
            custom["launch_authorized"] = False
            if not custom_policy_is_valid(custom):
                raise ValueError("Restored Kaggle custom policy cannot be disabled without changing its limits")
            custom_path.write_text(json.dumps(custom, sort_keys=True, indent=2), encoding="utf-8")
            result.update(custom_policy_present=True,
                          custom_policy_changed_fields=["enabled", "launch_authorized"])
        return result

    def _rebase_kaggle_journals(self, data_dir: Path, target: Path) -> list[dict]:
        """Rebind the two known local path fields of each copied package journal, then reseal it."""
        root = data_dir / _KAGGLE_PACKAGES
        if not root.is_dir():
            return []
        rebased = []
        for attempt in sorted(os.scandir(root), key=lambda item: item.name):
            attempt_root = Path(attempt.path)
            intent_path = attempt_root / "intent.json"
            if not intent_path.exists():
                continue
            intent = self._json_object(intent_path.read_text(encoding="utf-8"), "Kaggle submission intent")
            previous = {key: intent.get(key) for key in _KAGGLE_PATH_FIELDS}
            attempt_id = attempt.name
            intent["package_path"] = str((target / _KAGGLE_PACKAGES / attempt_id / "kernel.ipynb").resolve())
            intent["bundle_ref"] = str((target / "artifacts" / intent["run_id"]).resolve())
            intent.pop("intent_sha256", None)
            intent["intent_sha256"] = self._canonical_digest(intent)
            intent_path.write_text(
                json.dumps(intent, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            entry = {"attempt_id": attempt_id, "changed_fields": list(_KAGGLE_PATH_FIELDS),
                     "previous": previous, "intent_sha256": intent["intent_sha256"]}
            receipt_path = attempt_root / "receipt.json"
            if receipt_path.exists():
                receipt = self._json_object(receipt_path.read_text(encoding="utf-8"), "Kaggle provider receipt")
                receipt["intent_sha256"] = intent["intent_sha256"]
                receipt.pop("receipt_sha256", None)
                receipt["receipt_sha256"] = self._canonical_digest(receipt)
                receipt_path.write_text(
                    json.dumps(receipt, sort_keys=True, separators=(",", ":")), encoding="utf-8")
                entry["receipt_sha256"] = receipt["receipt_sha256"]
            rebased.append(entry)
        return rebased

    @staticmethod
    def _verify_self_digest(value: dict, field: str, label: str) -> None:
        body = {key: item for key, item in value.items() if key != field}
        if value.get(field) != LocalBackup._canonical_digest(body):
            raise ValueError(f"{label} failed its integrity check")

    @staticmethod
    def _canonical_digest(value: dict) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def _verify_bundle(self, backup: Path) -> dict:
        manifest_path = backup / "manifest.json"
        self._regular_file(manifest_path, "backup manifest")
        if manifest_path.stat().st_size > 5_000_000:
            raise ValueError("Backup manifest exceeds the supported size")
        manifest = self._json_object(manifest_path.read_text(encoding="utf-8"), "backup manifest")
        if manifest.get("format") != _FORMAT or manifest.get("format_version") != _FORMAT_VERSION:
            raise ValueError("Unsupported backup format or version")
        catalog_version = self._known_catalog_version(manifest.get("catalog_schema_version"), "Backup catalog")
        # The archived workspace shape may be any released version, including a
        # previous one: acceptance is explicit and strict, and the manifest must
        # agree with every per-workspace entry below.
        workspace_version = self._known_workspace_version(
            manifest.get("workspace_schema_version"), "Backup workspace")
        if not isinstance(manifest.get("created_at"), str):
            raise ValueError("Backup creation timestamp is malformed")
        workspaces = manifest.get("workspaces")
        requests = manifest.get("requests")
        files = manifest.get("files")
        if not isinstance(workspaces, list) or not isinstance(requests, list) or not isinstance(files, list):
            raise ValueError("Backup manifest indexes are malformed")
        workspace_ids = set()
        for item in workspaces:
            if (
                not isinstance(item, dict)
                or set(item) != {"id", "path", "provisioning_state", "schema_version"}
                or not isinstance(item.get("id"), str)
                or not _WORKSPACE_ID.fullmatch(item["id"])
                or item.get("path") != f"workspaces/{item['id']}.sqlite3"
                or item.get("provisioning_state") not in {"READY", "FAILED"}
                or item.get("schema_version") != workspace_version
                or item["id"] in workspace_ids
            ):
                raise ValueError("Backup workspace index is malformed")
            workspace_ids.add(item["id"])
        request_ids = set()
        for item in requests:
            if (
                not isinstance(item, dict)
                or set(item) != {"id", "workspace_id"}
                or not isinstance(item.get("id"), str)
                or not _REQUEST_ID.fullmatch(item["id"])
                or item.get("workspace_id") not in workspace_ids
                or item["id"] in request_ids
            ):
                raise ValueError("Backup research request index is malformed")
            request_ids.add(item["id"])

        seen_paths = set()
        for item in files:
            if (
                not isinstance(item, dict)
                or set(item) != {"path", "kind", "size_bytes", "sha256"}
                or type(item.get("size_bytes")) is not int
                or item["size_bytes"] < 0
                or not isinstance(item.get("sha256"), str)
                or not _SHA256.fullmatch(item["sha256"])
            ):
                raise ValueError("Backup file manifest entry is malformed")
            relative = item.get("path")
            parts = self._relative_parts(relative)
            kind = item.get("kind")
            if relative == "catalog.sqlite3":
                valid = kind == "catalog"
            elif len(parts) == 2 and parts[0] == "workspaces":
                workspace_id = parts[1][:-len(".sqlite3")] if parts[1].endswith(".sqlite3") else ""
                valid = kind == "workspace_database" and workspace_id in workspace_ids
            elif len(parts) >= 2 and parts[0] == "artifacts":
                valid = kind == "run_artifact"
            elif len(parts) >= 3 and parts[0] == "research":
                valid = kind == "research_artifact" and parts[1] in request_ids
            elif relative in _KAGGLE_STATE_KINDS:
                valid = kind == _KAGGLE_STATE_KINDS[relative]
            elif len(parts) == 2 and parts[0] in _RESERVATION_ROOTS:
                valid = kind == "kaggle_reservation" and bool(_RESERVATION_FILE.fullmatch(parts[1]))
            elif len(parts) == 3 and parts[0] == _KAGGLE_PACKAGES and _ATTEMPT_ID.fullmatch(parts[1]):
                valid = kind == _KAGGLE_PACKAGE_KINDS.get(parts[2], "")
            else:
                valid = False
            if not valid or relative in seen_paths:
                raise ValueError(f"Backup contains an unsupported or duplicate path: {relative}")
            seen_paths.add(relative)
            source = backup.joinpath(*parts)
            self._regular_file(source, f"backup file {relative}")
            if source.stat().st_size != item["size_bytes"] or self._sha256(source) != item["sha256"]:
                raise ValueError(f"Backup hash or size check failed: {relative}")
        expected_db_paths = {"catalog.sqlite3"} | {f"workspaces/{wid}.sqlite3" for wid in workspace_ids}
        if not expected_db_paths.issubset(seen_paths):
            raise ValueError("Backup is missing a catalog or workspace database")
        actual_files = {rel for _, rel in self._tree_files(backup, "") if rel != "manifest.json"}
        if actual_files != seen_paths:
            raise ValueError("Backup directory has missing or unmanifested files")
        # The archived database must match its manifest exactly, at whichever
        # known version the manifest declares.
        self._verify_database(backup / "catalog.sqlite3", catalog_version, "backup catalog")
        self._verify_catalog_auth_empty(backup / "catalog.sqlite3")
        catalog_inventory = self._inspect_restored_catalog(backup)
        if catalog_inventory["workspaces"] != workspaces or catalog_inventory["requests"] != requests:
            raise ValueError("Backup catalog contents differ from its manifest indexes")
        for workspace in workspaces:
            self._verify_database(
                backup.joinpath(*PurePosixPath(workspace["path"]).parts),
                workspace_version,
                f"backup workspace {workspace['id']}",
            )
        self._verify_report_artifacts(backup, requests)
        self._verify_operational_state(backup)
        return manifest

    @staticmethod
    def _verify_catalog_auth_empty(path: Path) -> None:
        with LocalBackup._readonly(path) as connection:
            for table in ("sessions", "oauth_flows"):
                if connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                    raise ValueError(f"Backup catalog contains live {table} rows")

    @staticmethod
    def _sqlite_backup(source: Path, destination: Path, *, scrub_auth: bool = False) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_uri = source.resolve(strict=True).as_uri() + "?mode=ro"
        source_db = sqlite3.connect(source_uri, uri=True, timeout=5)
        destination_db = sqlite3.connect(destination)
        try:
            source_db.backup(destination_db)
            destination_db.commit()
        finally:
            destination_db.close()
            source_db.close()
        if scrub_auth:
            with closing(sqlite3.connect(destination)) as snapshot:
                snapshot.execute("PRAGMA secure_delete=ON")
                snapshot.execute("BEGIN IMMEDIATE")
                snapshot.execute("DELETE FROM sessions")
                snapshot.execute("DELETE FROM oauth_flows")
                snapshot.execute("UPDATE account_refresh_jobs SET lease_token=NULL")
                snapshot.commit()
                snapshot.execute("VACUUM")

    @staticmethod
    def _known_catalog_version(value: object, label: str) -> int:
        """Strict acceptance of a known catalog version; booleans and unknown values are refused."""
        if type(value) is not int or value not in SUPPORTED_CATALOG_VERSIONS:
            raise ValueError(f"{label} schema version is incompatible with this application")
        return value

    @staticmethod
    def _known_workspace_version(value: object, label: str) -> int:
        """Strict acceptance of a released workspace version; booleans and unknown values are refused."""
        try:
            return known_workspace_version(value)
        except ValueError as exc:
            raise ValueError(f"{label} schema version is incompatible with this application") from exc

    @staticmethod
    def _database_version(path: Path) -> int:
        """Read the declared schema version without writing, migrating or creating the file."""
        with LocalBackup._readonly(path) as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    @staticmethod
    def _migrate_staged_catalog(path: Path) -> None:
        """Advance only the staged restored copy with the application's own migration."""
        connection = connect(path)
        try:
            migrate_catalog(connection)
            granted = connection.execute("SELECT COUNT(*) FROM workspace_account_grants").fetchone()[0]
            if granted:
                raise ValueError("Migrated restore introduced workspace account grants")
        finally:
            connection.close()

    @staticmethod
    def _migrate_staged_workspace(path: Path, archived_version: int) -> None:
        """Advance only one staged restored workspace copy; the archive is never written."""
        connection = connect(path)
        try:
            migrate_workspace(connection)
            if archived_version == 9:
                # The released 9 -> 10 step is purely additive: it may only create
                # the empty log-mirror table, never fabricate sync state. Anything
                # that reappears here means the copy was not the released shape.
                created = connection.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0]
                if created:
                    raise ValueError("Migrated restore introduced Notion log sync rows")
        finally:
            connection.close()

    @staticmethod
    def _reindex_staged_workspaces(data_dir: Path, workspaces: list[dict]) -> None:
        """Record the advanced version of each staged copy in the staged catalog only."""
        connection = connect(data_dir / "catalog.sqlite3")
        try:
            with transaction(connection):
                for workspace in workspaces:
                    connection.execute(
                        "UPDATE workspaces SET schema_version=? WHERE id=?",
                        (WORKSPACE_VERSION, workspace["id"]),
                    )
        finally:
            connection.close()

    @staticmethod
    def _verify_database(path: Path, expected_version: int, label: str) -> None:
        LocalBackup._regular_file(path, label)
        with LocalBackup._readonly(path) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version != expected_version:
                raise ValueError(f"{label} schema {version} is incompatible; expected {expected_version}")
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"{label} failed SQLite integrity_check: {integrity}")
            foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_errors:
                raise ValueError(f"{label} failed SQLite foreign_key_check")

    @staticmethod
    @contextmanager
    def _readonly(path: Path):
        connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _json_object(raw: str, label: str) -> dict:
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{label} is not valid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{label} must be a JSON object")
        return value

    @staticmethod
    def _relative_parts(value: str) -> tuple[str, ...]:
        if (
            not isinstance(value, str)
            or not value
            or "\\" in value
            or value.startswith("/")
            or ":" in value
        ):
            raise ValueError("Backup path is not a safe relative POSIX path")
        pure = PurePosixPath(value)
        if pure.is_absolute() or not pure.parts or pure.as_posix() != value or any(
            part in {"", ".", ".."} for part in pure.parts
        ):
            raise ValueError("Backup path escapes its selected root")
        return pure.parts

    @staticmethod
    def _existing_directory(path: Path, label: str) -> Path:
        raw = Path(path).expanduser()
        LocalBackup._reject_link(raw, label)
        resolved = raw.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError(f"{label} must be a directory")
        return resolved

    @staticmethod
    def _new_destination(path: Path, label: str) -> Path:
        raw = Path(path).expanduser()
        if not raw.is_absolute():
            raw = Path.cwd() / raw
        if raw.exists() or raw.is_symlink():
            raise FileExistsError(f"{label} must not already exist: {raw}")
        parent = raw.parent.resolve(strict=True)
        if not parent.is_dir():
            raise ValueError(f"{label} parent must be an existing directory")
        return parent / raw.name

    @staticmethod
    def _disjoint(left: Path, right: Path, message: str) -> None:
        left_resolved = left.resolve()
        right_resolved = right.resolve(strict=False)
        if left_resolved == right_resolved or left_resolved in right_resolved.parents or right_resolved in left_resolved.parents:
            raise ValueError(message)

    @staticmethod
    def _stage_directory(target: Path, purpose: str) -> Path:
        stage = target.parent / f".{target.name}.{purpose}-{uuid.uuid4().hex}"
        stage.mkdir()
        return stage

    @staticmethod
    def _remove_stage(stage: Path, target: Path, purpose: str) -> None:
        parent = target.parent.resolve(strict=True)
        prefix = f".{target.name}.{purpose}-"
        if (
            stage.parent.resolve(strict=True) == parent
            and stage.name.startswith(prefix)
            and not stage.is_symlink()
        ):
            shutil.rmtree(stage)

    @staticmethod
    def _reject_link(path: Path, label: str) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        attrs = getattr(info, "st_file_attributes", 0)
        is_reparse = bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        if stat.S_ISLNK(info.st_mode) or is_reparse:
            raise ValueError(f"{label} must not be a symbolic link or reparse point")

    @classmethod
    def _regular_file(cls, path: Path, label: str) -> None:
        cls._reject_link(path, label)
        try:
            info = path.stat()
        except OSError as exc:
            raise ValueError(f"{label} is missing or unreadable") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{label} must be a regular file")

    @classmethod
    def _tree_files(cls, root: Path, prefix: str):
        cls._reject_link(root, "managed artifact directory")
        if not root.exists():
            return []
        if not root.is_dir():
            raise ValueError("Managed artifact path must be a directory")
        result = []
        stack = [(root, PurePosixPath(prefix) if prefix else PurePosixPath())]
        while stack:
            directory, relative_dir = stack.pop()
            cls._reject_link(directory, "managed artifact directory")
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda item: item.name, reverse=True):
                    item_path = Path(entry.path)
                    cls._reject_link(item_path, "managed artifact path")
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((item_path, relative_dir / entry.name))
                    elif entry.is_file(follow_symlinks=False):
                        relative = (relative_dir / entry.name).as_posix()
                        cls._relative_parts(relative)
                        result.append((item_path, relative))
                    else:
                        raise ValueError("Managed artifact tree contains a non-file entry")
        result.sort(key=lambda item: item[1])
        return result

    @classmethod
    def _copy_file(cls, source: Path, stage: Path, relative: str) -> Path:
        parts = cls._relative_parts(relative)
        cls._regular_file(source, f"source file {relative}")
        target = stage.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        before = source.stat()
        digest = hashlib.sha256()
        with source.open("rb") as reader, target.open("xb") as writer:
            while chunk := reader.read(1024 * 1024):
                digest.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Managed artifact changed while being backed up: {relative}")
        if target.stat().st_size != before.st_size or cls._sha256(target) != digest.hexdigest():
            raise RuntimeError(f"Managed artifact changed while being copied: {relative}")
        return target

    @staticmethod
    def _file_record(path: Path, relative: str, kind: str) -> dict:
        return {
            "path": relative,
            "kind": kind,
            "size_bytes": path.stat().st_size,
            "sha256": LocalBackup._sha256(path),
        }

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
