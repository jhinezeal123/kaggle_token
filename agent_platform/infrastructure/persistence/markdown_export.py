"""Read-only SQLite projection and local Markdown export adapter."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import uuid
from urllib.parse import urlsplit

from .schema import SUPPORTED_CATALOG_VERSIONS, known_workspace_version


_WORKSPACE_ID = re.compile(r"ws_[0-9a-f]{32}\Z")
_RUN_ID = re.compile(r"run_[0-9a-f]{32}\Z")
_EXPERIMENT_ID = re.compile(r"exp_[0-9a-f]{32}\Z")
_REQUEST_ID = re.compile(r"req_[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_DATA_FIELDS = {
    "dataset_id", "dataset_name", "name", "version", "sha256", "split", "scope",
    "synthetic", "synthetic_data_policy", "expected_outputs", "kind",
}
_EVALUATION_FIELDS = {
    "schema", "version", "metric", "metrics", "direction", "dataset", "split", "scope",
    "seed", "synthetic_data_policy",
}


class LocalMarkdownExporter:
    """Export one workspace without initializing or mutating the coordinator."""

    def read_workspace(self, data_dir: Path, workspace_id: str, *, include_logs: bool = False) -> dict:
        source = self._existing_directory(data_dir, "data directory")
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
            raise ValueError("Workspace ID must be a generated ws_ UUID")
        catalog_path = source / "catalog.sqlite3"
        self._regular_file(catalog_path, "catalog database")
        return self._read_workspace(source, workspace_id, include_logs=include_logs)

    def write_report(self, data_dir: Path, destination: Path, content: str) -> dict[str, str]:
        if not isinstance(content, str):
            raise ValueError("Markdown report content must be text")
        source = self._existing_directory(data_dir, "data directory")
        target = self._new_destination(destination)
        self._disjoint(source, target)

        stage = target.parent / f".{target.name}.report-export-{uuid.uuid4().hex}"
        try:
            stage.mkdir()
            report_path = stage / "report.md"
            with report_path.open("xb") as stream:
                stream.write(content.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            stage.rename(target)
            return {
                "destination": str(target),
                "report": str(target / "report.md"),
            }
        finally:
            if stage.exists() and stage.parent.resolve() == target.parent.resolve() and stage.name.startswith(f".{target.name}.report-export-"):
                shutil.rmtree(stage)

    def _read_workspace(self, data_dir: Path, workspace_id: str, *, include_logs: bool) -> dict:
        catalog_path = data_dir / "catalog.sqlite3"
        with self._readonly(catalog_path, "catalog") as catalog:
            if self._schema_version(catalog, "catalog") not in SUPPORTED_CATALOG_VERSIONS:
                raise ValueError("Catalog schema version is unsupported; use a compatible application version")
            row = catalog.execute(
                "SELECT id,slug,name,created_by,provisioning_state,schema_version,database_name "
                "FROM workspaces WHERE id=?", (workspace_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Workspace not found: {workspace_id}")
            expected = f"workspaces/{workspace_id}.sqlite3"
            if row["database_name"] != expected:
                raise ValueError("Catalog workspace database path does not match the generated workspace ID")
            if row["provisioning_state"] != "READY":
                raise ValueError("Workspace is not ready at the supported schema version")
            # A released archive keeps its recorded workspace shape readable: the
            # catalog row and the database header must agree on a known version.
            expected_workspace_version = known_workspace_version(row["schema_version"])
            workspace_db = data_dir / "workspaces" / f"{workspace_id}.sqlite3"
            self._regular_file(workspace_db, "workspace database")
            resolved_db = workspace_db.resolve(strict=True)
            if resolved_db.parent != (data_dir / "workspaces").resolve(strict=True):
                raise ValueError("Workspace database path escapes the generated workspace directory")
            safe_workspace = {
                "id": row["id"], "slug": row["slug"], "name": row["name"],
                "created_by": row["created_by"] or "unknown",
            }

        with self._readonly(workspace_db, "workspace") as workspace:
            if self._schema_version(workspace, "workspace") != expected_workspace_version:
                raise ValueError("Workspace database schema version is unsupported")
            experiments = [self._experiment(item) for item in workspace.execute(
                "SELECT id,payload FROM experiments WHERE workspace_id=? ORDER BY created_at,id", (workspace_id,)
            )]
            experiment_ids = {item["id"] for item in experiments}
            runs = []
            run_rows = workspace.execute(
                "SELECT id,experiment_id,payload FROM runs WHERE workspace_id=? ORDER BY created_at,id", (workspace_id,)
            ).fetchall()
            for row in run_rows:
                if row["experiment_id"] not in experiment_ids:
                    raise ValueError(f"Run {row['id']} refers to an experiment outside this workspace")
                runs.append(self._run(workspace_id, row, workspace, data_dir, include_logs=include_logs))
            comments = []
            for row in workspace.execute(
                "SELECT run_id,payload FROM comments WHERE workspace_id=? ORDER BY created_at,id", (workspace_id,)
            ):
                payload = self._object(row["payload"], "comment")
                comments.append({
                    "run_id": row["run_id"], "author_id": payload.get("author_id") or "unknown",
                    "created_at": payload.get("created_at"), "body": payload.get("body", ""),
                })
            events = [{
                "event_type": row["event_type"], "aggregate_type": row["aggregate_type"],
                "aggregate_id": row["aggregate_id"], "actor_id": row["actor_id"] or "unknown",
                "created_at": row["created_at"],
            } for row in workspace.execute(
                "SELECT event_type,aggregate_type,aggregate_id,actor_id,created_at "
                "FROM events WHERE workspace_id=? ORDER BY sequence", (workspace_id,)
            )]
            requests = [self._request(row, workspace, data_dir, workspace_id) for row in workspace.execute(
                "SELECT id,payload FROM requests WHERE workspace_id=? ORDER BY created_at,id", (workspace_id,)
            )]

        return {
            "workspace": safe_workspace,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "experiments": experiments,
            "runs": runs,
            "comments": comments,
            "events": events,
            "requests": requests,
        }

    def _experiment(self, row) -> dict:
        payload = self._object(row["payload"], "experiment")
        if not _EXPERIMENT_ID.fullmatch(row["id"]) or payload.get("id") != row["id"]:
            raise ValueError("Experiment identity is outside the generated ID contract")
        config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        return {
            "id": row["id"], "name": payload.get("name", ""), "objective": payload.get("objective", ""),
            "created_by": payload.get("created_by") or "unknown", "status": payload.get("status", "unknown"),
            "change_summary": payload.get("change_summary", ""), "code_ref": self._code_reference(payload.get("code_ref")),
            "dataset_version": payload.get("dataset_version", ""),
            "validation_scope": payload.get("validation_scope", "unspecified"),
            "tags": self._string_list(payload.get("tags")),
            "target_metrics": self._string_list(payload.get("target_metrics")),
            "notes": payload.get("notes", ""), "created_at": payload.get("created_at"),
            "recipe": config.get("recipe", "unknown"), "task_subtype": config.get("task_subtype", "unknown"),
        }

    def _run(self, workspace_id: str, row, db: sqlite3.Connection, data_dir: Path, *, include_logs: bool) -> dict:
        payload = self._object(row["payload"], "run")
        if (not _RUN_ID.fullmatch(row["id"]) or payload.get("workspace_id") != workspace_id
                or payload.get("id") != row["id"] or payload.get("experiment_id") != row["experiment_id"]):
            raise ValueError(f"Run {row['id']} identity does not match its workspace record")
        snapshot = payload.get("spec_snapshot") if isinstance(payload.get("spec_snapshot"), dict) else {}
        spec = snapshot.get("execution_spec") if isinstance(snapshot.get("execution_spec"), dict) else {}
        execution = db.execute("SELECT state FROM run_execution WHERE run_id=?", (row["id"],)).fetchone()
        artifacts = []
        for artifact in db.execute(
            "SELECT kind,relative_path,sha256,size_bytes FROM artifacts WHERE run_id=? ORDER BY created_at,id", (row["id"],)
        ):
            artifacts.append(self._run_artifact(data_dir, row["id"], artifact))
        result = {
            "id": row["id"], "experiment_id": row["experiment_id"], "status": payload.get("status", "unknown"),
            "provider": payload.get("provider", "unknown"), "requested_by": payload.get("requested_by") or "unknown",
            "created_at": payload.get("created_at"), "started_at": payload.get("started_at"),
            "finished_at": payload.get("finished_at"), "progress": payload.get("progress"),
            "eta_seconds": payload.get("eta_seconds"), "metrics": payload.get("metrics", {}),
            "primary_metric_name": payload.get("primary_metric_name"), "primary_metric_value": payload.get("primary_metric_value"),
            "notes": payload.get("notes", ""), "error_message": payload.get("error_message", ""),
            "task_subtype": spec.get("task_subtype", "unknown"), "notebook_type": spec.get("notebook_type", "unknown"),
            "recipe": spec.get("recipe", "unknown"), "source_sha256": spec.get("source_sha256", "unknown"),
            "scope_tags": self._string_list(spec.get("tags")) or self._string_list(snapshot.get("tags")),
            "data_pins": self._pick(spec.get("data_spec"), _DATA_FIELDS),
            "evaluation_pins": self._pick(spec.get("evaluation"), _EVALUATION_FIELDS),
            "execution_state": execution["state"] if execution and execution["state"] in {
                "PREPARING", "SUBMITTING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "SUBMISSION_UNCERTAIN"
            } else "not recorded",
            "artifacts": artifacts,
        }
        if include_logs:
            result["logs"] = [{"created_at": item["created_at"], "level": item["level"], "text": item["text"]}
                               for item in db.execute(
                                   "SELECT created_at,level,text FROM run_logs WHERE run_id=? "
                                   "ORDER BY sequence DESC LIMIT 200", (row["id"],)
                               ).fetchall()[::-1]]
        return result

    def _request(self, row, db: sqlite3.Connection, data_dir: Path, workspace_id: str) -> dict:
        payload = self._object(row["payload"], "research request")
        if (not _REQUEST_ID.fullmatch(row["id"]) or payload.get("id") != row["id"]
                or payload.get("workspace_id") != workspace_id):
            raise ValueError(f"Research request {row['id']} identity does not match its workspace record")
        budget = payload.get("budget") if isinstance(payload.get("budget"), dict) else {}
        safe_budget = {key: budget[key] for key, maximum in (("max_minutes", 120), ("max_repair_attempts", 3))
                       if type(budget.get(key)) is int and 0 <= budget[key] <= maximum}
        stages = []
        for stage in db.execute(
            "SELECT stage,state,updated_at,payload FROM request_stages WHERE request_id=? ORDER BY updated_at,id", (row["id"],)
        ):
            detail = self._object(stage["payload"], "research stage").get("detail", "")
            stages.append({"stage": stage["stage"], "state": stage["state"], "updated_at": stage["updated_at"], "detail": detail})
        report_raw = payload.get("report")
        report = None
        diff_artifact = None
        if isinstance(report_raw, dict):
            report = {
                "summary": report_raw.get("summary", ""),
                "recommendations": self._string_list(report_raw.get("recommendations")),
                "comparability": report_raw.get("comparability", "unknown"),
                "measured_run_id": report_raw.get("measured_run_id", "unknown"),
            }
            evidence_raw = report_raw.get("evidence")
            if (isinstance(evidence_raw, dict)
                    and evidence_raw.get("source_validation") == "static_syntax_and_ast_only"
                    and type(evidence_raw.get("source_executed")) is bool
                    and type(evidence_raw.get("runtime_verified")) is bool):
                report["evidence"] = {
                    "source_validation": "static_syntax_and_ast_only",
                    "source_executed": evidence_raw["source_executed"],
                    "runtime_verified": evidence_raw["runtime_verified"],
                }
            diff_path = report_raw.get("code_diff")
            digest = report_raw.get("diff_sha256")
            if diff_path:
                diff_artifact = self._research_diff(data_dir, row["id"], diff_path, digest)
        return {
            "id": row["id"], "workspace_id": payload.get("workspace_id"),
            "status": payload.get("status", "unknown"), "task_kind": payload.get("task_kind", "unknown"),
            "agent_profile": payload.get("agent_profile", "unknown"), "created_by": payload.get("created_by") or "unknown",
            "created_at": payload.get("created_at"), "updated_at": payload.get("updated_at"),
            "text": payload.get("text", ""), "budget": safe_budget, "autonomy": payload.get("autonomy", "unknown"),
            "baseline_id": payload.get("baseline_id", "unknown"),
            "data_pins": self._pick(payload.get("data_spec"), _DATA_FIELDS),
            "evaluation_pins": self._pick(payload.get("evaluation"), _EVALUATION_FIELDS),
            "waiting_reason": payload.get("waiting_reason", ""), "required_action": payload.get("required_action", ""),
            "stages": stages, "report": report, "diff_artifact": diff_artifact,
        }

    def _run_artifact(self, data_dir: Path, run_id: str, row) -> dict:
        kind, relative = row["kind"], row["relative_path"]
        result = {"kind": kind, "relative_path": relative, "sha256": row["sha256"], "local_link": None}
        if not isinstance(row["sha256"], str) or not _SHA256.fullmatch(row["sha256"]):
            result["verification"] = "unverified: stored SHA-256 is invalid"
            return result
        if kind == "bundle" and relative == "bundle":
            file_relative = "manifest.json"
        else:
            file_relative = relative
        path, error = self._local_file(data_dir / "artifacts" / run_id, file_relative)
        if error:
            result["verification"] = f"unverified: {error}"
            return result
        actual, stable = self._stable_sha256(path)
        if not stable:
            result["verification"] = "unverified: local file changed while its hash was being checked"
            return result
        if actual != row["sha256"]:
            result["verification"] = "unverified: local file SHA-256 does not match the recorded pin"
            return result
        if kind != "bundle" and path.stat().st_size != row["size_bytes"]:
            result["verification"] = "unverified: local file size does not match the recorded size"
            return result
        result["local_link"] = path.as_uri()
        result["verification"] = "local file hash verified; not copied into this report export"
        return result

    def _research_diff(self, data_dir: Path, request_id: str, relative: object, digest: object) -> dict:
        result = {"sha256": digest if isinstance(digest, str) else "unknown", "local_link": None}
        if not _REQUEST_ID.fullmatch(request_id):
            result["verification"] = "unverified: request ID is outside the generated path contract"
            return result
        if not isinstance(relative, str) or relative != f"{request_id}/proposed.diff":
            result["verification"] = "unverified: proposal path is not the request-owned proposed.diff path"
            return result
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            result["verification"] = "unverified: report SHA-256 is missing or invalid"
            return result
        request_root = data_dir / "research" / request_id
        path, error = self._local_file(request_root, "proposed.diff")
        if error:
            result["verification"] = f"unverified: {error}"
            return result
        actual, stable = self._stable_sha256(path)
        if not stable:
            result["verification"] = "unverified: proposed.diff changed while its hash was being checked"
            return result
        if actual != digest:
            result["verification"] = "unverified: proposed.diff SHA-256 does not match the saved report"
            return result
        result["local_link"] = path.as_uri()
        result["verification"] = "local proposal hash verified; not copied into this report export"
        return result

    @classmethod
    def _local_file(cls, root: Path, relative: object) -> tuple[Path | None, str | None]:
        if not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative:
            return None, "artifact path is not a safe relative POSIX path"
        parsed = urlsplit(relative)
        posix = PurePosixPath(relative)
        if parsed.scheme or parsed.netloc or posix.is_absolute() or any(part in {"", ".", ".."} for part in relative.split("/")):
            return None, "artifact path is absolute, external, or traverses directories"
        parts = posix.parts
        try:
            cls._reject_link_chain(root)
            resolved_root = root.resolve(strict=True)
            candidate = root.joinpath(*parts)
            current = root
            for part in parts:
                current = current / part
                cls._reject_link(current)
            info = candidate.stat()
            if not stat.S_ISREG(info.st_mode):
                return None, "artifact is not a regular file"
            resolved = candidate.resolve(strict=True)
            if resolved_root not in resolved.parents:
                return None, "artifact resolves outside its managed directory"
            return resolved, None
        except FileNotFoundError:
            return None, "local artifact is missing"
        except (OSError, ValueError) as exc:
            return None, f"local artifact path is unsafe or unreadable ({type(exc).__name__})"

    @staticmethod
    def _pick(value, allowed: set[str]) -> dict:
        if not isinstance(value, dict):
            return {}
        result = {}
        for key in sorted(allowed):
            if key not in value:
                continue
            item = value.get(key)
            if isinstance(item, (str, int, float, bool)) or item is None:
                result[key] = item
            elif isinstance(item, list) and all(isinstance(element, (str, int, float, bool)) for element in item):
                result[key] = item[:50]
        return result

    @staticmethod
    def _string_list(value) -> list[str]:
        if not isinstance(value, list):
            return []
        return [item[:500] for item in value[:50] if isinstance(item, str)]

    @staticmethod
    def _code_reference(value) -> str:
        if not isinstance(value, str) or not value:
            return "unknown"
        if ":" in value or "/" in value or "\\" in value:
            return "local or external code path omitted"
        return value[:500]

    @staticmethod
    def _object(value: str, label: str) -> dict:
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Stored {label} record is not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Stored {label} record is not a JSON object")
        return parsed

    @staticmethod
    @contextmanager
    def _readonly(path: Path, label: str):
        LocalMarkdownExporter._reject_link_chain(path)
        LocalMarkdownExporter._regular_file(path, f"{label} database")
        uri = path.resolve(strict=True).as_uri() + "?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            raise ValueError(f"Could not open {label} database read-only") from exc
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        try:
            yield connection
            connection.rollback()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _schema_version(connection: sqlite3.Connection, label: str) -> int:
        try:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.Error as exc:
            raise ValueError(f"Could not read {label} schema version") from exc

    @classmethod
    def _existing_directory(cls, path: Path, label: str) -> Path:
        raw = Path(path).expanduser().absolute()
        cls._reject_link_chain(raw)
        try:
            resolved = raw.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"{label} does not exist or is unreadable") from exc
        if not resolved.is_dir():
            raise ValueError(f"{label} must be a directory")
        return resolved

    @classmethod
    def _new_destination(cls, path: Path) -> Path:
        raw = Path(path).expanduser().absolute()
        if raw.exists() or raw.is_symlink():
            raise FileExistsError(f"Report destination must not already exist: {raw}")
        cls._reject_link_chain(raw.parent)
        try:
            parent = raw.parent.resolve(strict=True)
        except OSError as exc:
            raise ValueError("Report destination parent must be an existing directory") from exc
        if not parent.is_dir() or raw.name in {"", ".", ".."}:
            raise ValueError("Report destination must be a new directory under an existing parent")
        return parent / raw.name

    @staticmethod
    def _disjoint(source: Path, target: Path) -> None:
        if source == target or source in target.parents or target in source.parents:
            raise ValueError("Report destination must be outside the coordinator data directory")

    @staticmethod
    def _reject_link(path: Path) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        attrs = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ValueError(f"Path contains a symbolic link or reparse point: {path.name}")

    @classmethod
    def _reject_link_chain(cls, path: Path) -> None:
        absolute = path.absolute()
        for component in reversed((absolute, *absolute.parents)):
            cls._reject_link(component)

    @classmethod
    def _regular_file(cls, path: Path, label: str) -> None:
        cls._reject_link(path)
        try:
            info = path.stat()
        except OSError as exc:
            raise ValueError(f"{label} is missing or unreadable") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{label} must be a regular file")

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _stable_sha256(path: Path) -> tuple[str, bool]:
        before = path.stat()
        digest = LocalMarkdownExporter._sha256(path)
        after = path.stat()
        stable = (before.st_size, before.st_mtime_ns, getattr(before, "st_ino", None)) == (
            after.st_size, after.st_mtime_ns, getattr(after, "st_ino", None)
        )
        return digest, stable
