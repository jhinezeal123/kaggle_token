from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import uuid

import pytest

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate, custom_policy_is_valid
from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
from agent_platform.infrastructure.persistence import backup as backup_module
from agent_platform.infrastructure.persistence.backup import LocalBackup
from agent_platform.infrastructure.persistence.coordinator_lock import CoordinatorLock
from agent_platform.infrastructure.persistence.grants import WorkspaceAccountGrantStore


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_source(tmp_path: Path):
    data_dir = tmp_path / "source-data"
    data_dir.mkdir()
    platform = Platform(Settings(catalog_path=data_dir / "catalog.sqlite3"))
    platform.catalog.initialize()
    workspace = platform.workspaces.create(
        name="Backup primary",
        slug="backup-primary-" + uuid.uuid4().hex[:8],
        actor_id="backup-owner",
    )
    runtime = platform.workspace(workspace.id)
    runtime.workbench.save_config({"data": {"dataset_id": "local-fixture", "version": "v1"}})
    experiment = runtime.experiments.create(
        workspace_id=workspace.id,
        name="Pinned fixture",
        objective="Keep local backup evidence",
        actor_id="backup-owner",
    )
    runtime.experiments.attach_code(
        experiment.id, code_ref="fixture-source", notebook_path="fixture.ipynb", actor_id="backup-owner"
    )
    run = runtime.runs.launch(
        experiment.id, provider="local", actor_id="backup-owner", request_key="backup-uncertain"
    )
    assert runtime.runs.mark_submission_uncertain(
        run.id, reason="Fixture preserves an ambiguous launch for restore validation"
    )

    run_root = data_dir / "artifacts" / run.id
    run_root.mkdir(parents=True)
    workload = b"def run():\n    return 'preserved'\n"
    (run_root / "workload.py").write_bytes(workload)
    bundle_manifest = json.dumps({"run_id": run.id, "schema_version": 1}, sort_keys=True).encode()
    (run_root / "manifest.json").write_bytes(bundle_manifest)
    runtime.workbench.add_artifact(
        run.id, "source", "workload.py", _sha(workload), len(workload), {"pinned_before_launch": True}
    )
    runtime.workbench.save_execution(
        run.id,
        "SUBMISSION_UNCERTAIN",
        "",
        manifest_sha256=_sha(bundle_manifest),
        bundle_ref=str(run_root.resolve()),
    )
    workspace_db = data_dir / "workspaces" / f"{workspace.id}.sqlite3"
    with closing(sqlite3.connect(workspace_db)) as db:
        current = json.loads(db.execute(
            "SELECT handle FROM run_execution WHERE run_id=?", (run.id,)
        ).fetchone()[0])
        current.update({
            "external_kernel_ref": "fixture-kernel-identity",
            "code_sha256": "a" * 64,
            "data_sha256": "b" * 64,
            "evaluation_sha256": "c" * 64,
            "remote_bundle_ref": "s3://fixture-bucket/artifacts/" + run.id,
        })
        db.execute(
            "UPDATE run_execution SET handle=? WHERE run_id=?",
            (json.dumps(current, sort_keys=True), run.id),
        )
        db.commit()

    request_text = "Review a bounded local transformation"
    request = runtime.workbench.create_request(
        workspace.id,
        "backup-owner",
        request_text,
        "Processing",
        "codex-local",
        [("resolve_agent", "WAITING_USER", "No agent call is authorized in this fixture")],
        details={
            "runtime_kind": "cli",
            "report": {
                "summary": "A saved proposal is waiting for owner review.",
                "comparability": "UNVERIFIED",
                "code_diff": "",
                "diff_sha256": "",
            },
        },
    )
    request_root = data_dir / "research" / request["id"]
    source_root = request_root / "source"
    source_root.mkdir(parents=True)
    proposed = b"def transform(rows):\n    return rows\n"
    (source_root / "transform.py").write_bytes(proposed)
    diff = b"FILE transform.py\ndef transform(rows):\n    return rows\n"
    (request_root / "proposed.diff").write_bytes(diff)
    scratch = request_root / "scratch"
    scratch.mkdir()
    (scratch / "transient.log").write_text("transient fixture only", encoding="utf-8")
    report = {
        "summary": "A saved proposal is waiting for owner review.",
        "comparability": "UNVERIFIED",
        "code_diff": f"{request['id']}/proposed.diff",
        "diff_sha256": _sha(diff),
    }
    runtime.workbench.update_request_progress(
        workspace.id,
        request["id"],
        status="WAITING_USER",
        stage="review",
        state="WAITING_USER",
        detail="Saved request-owned diff",
        fields={"report": report},
    )

    second = platform.workspaces.create(
        name="Backup second",
        slug="backup-second-" + uuid.uuid4().hex[:8],
        actor_id="backup-owner",
    )
    second_runtime = platform.workspace(second.id)
    second_runtime.workbench.save_config({"evaluation": {"metric": "accuracy", "scope": "fixture"}})

    platform.catalog.save_local_account_snapshot({
        "account_ref": "fixture-account",
        "provider": "kaggle",
        "state": "CREDENTIAL_MISSING",
        "identity_verified": False,
        "credential_present": False,
        "alias": "Fixture",
        "required_action": "Restore the registered Kaggle API token through the existing account setup flow",
    })
    session_marker = "synthetic-session-hash-sentinel"
    csrf_marker = "synthetic-csrf-secret-sentinel"
    verifier_marker = "synthetic-oauth-verifier-sentinel"
    with closing(sqlite3.connect(platform.catalog.path)) as catalog:
        catalog.execute(
            "INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES(?,?,?,?)",
            (session_marker, "backup-owner", csrf_marker, "2099-01-01T00:00:00+00:00"),
        )
        catalog.execute(
            "INSERT INTO oauth_flows(state_hash,verifier,expires_at) VALUES(?,?,?)",
            ("synthetic-oauth-state-sentinel", verifier_marker, "2099-01-01T00:00:00+00:00"),
        )
        catalog.commit()

    # These look like incidental files; the backup contract intentionally excludes them.
    (data_dir / ".env").write_text("TEST_ONLY_SECRET=do-not-copy\n", encoding="utf-8")
    (data_dir / "cookies.json").write_text('{"cookie":"do-not-copy"}\n', encoding="utf-8")
    (data_dir / "unrelated.txt").write_text("do not include\n", encoding="utf-8")
    return {
        "platform": platform,
        "data_dir": data_dir,
        "workspace": workspace,
        "runtime": runtime,
        "second": second,
        "second_runtime": second_runtime,
        "run": run,
        "request": request,
        "session_marker": session_marker,
        "csrf_marker": csrf_marker,
        "verifier_marker": verifier_marker,
        "diff": diff,
        "workload": workload,
    }


def test_real_sqlite_backup_restore_preserves_scoped_state_and_quarantines_auth(tmp_path):
    source = _make_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "backup-1"
    backup_dir.parent.mkdir()
    original_catalog_bytes = (source["data_dir"] / "catalog.sqlite3").read_bytes()
    created = adapter.backup(source["data_dir"], backup_dir)

    assert created["workspace_count"] == 2
    assert created["request_count"] == 1
    assert (source["data_dir"] / "catalog.sqlite3").read_bytes() == original_catalog_bytes
    with closing(sqlite3.connect(source["data_dir"] / "catalog.sqlite3")) as catalog:
        assert catalog.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
        assert catalog.execute("SELECT COUNT(*) FROM oauth_flows").fetchone()[0] == 1
    backed_catalog_bytes = (backup_dir / "catalog.sqlite3").read_bytes()
    for marker in (source["session_marker"], source["csrf_marker"], source["verifier_marker"]):
        assert marker.encode() not in backed_catalog_bytes
    assert not (backup_dir / ".env").exists()
    assert not (backup_dir / "cookies.json").exists()
    assert not (backup_dir / "unrelated.txt").exists()
    assert not (backup_dir / "research" / source["request"]["id"] / "scratch").exists()

    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format_version"] == 1
    assert {entry["kind"] for entry in manifest["files"]} >= {
        "catalog", "workspace_database", "run_artifact", "research_artifact"
    }
    for entry in manifest["files"]:
        saved = backup_dir.joinpath(*Path(entry["path"]).parts)
        assert saved.stat().st_size == entry["size_bytes"]
        assert _sha(saved.read_bytes()) == entry["sha256"]

    restored_dir = tmp_path / "restored-data"
    restored = adapter.restore(backup_dir, restored_dir)
    assert restored["scheduler_started"] is False
    assert restored["workspace_count"] == 2
    assert (restored_dir / "artifacts" / source["run"].id / "workload.py").read_bytes() == source["workload"]
    assert (restored_dir / "research" / source["request"]["id"] / "proposed.diff").read_bytes() == source["diff"]
    with closing(sqlite3.connect(restored_dir / "catalog.sqlite3")) as catalog:
        assert catalog.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert catalog.execute("SELECT COUNT(*) FROM oauth_flows").fetchone()[0] == 0
        snapshot = json.loads(catalog.execute(
            "SELECT payload FROM account_snapshots WHERE account_ref='fixture-account'"
        ).fetchone()[0])
        assert snapshot["account_ref"] == "fixture-account"
        assert snapshot["credential_present"] is False
    with closing(sqlite3.connect(restored_dir / "workspaces" / f"{source['workspace'].id}.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 1
        assert db.execute("SELECT status FROM runs WHERE id=?", (source["run"].id,)).fetchone()[0] == "SUBMISSION_UNCERTAIN"
        job = db.execute("SELECT state,last_error FROM jobs WHERE kind='run.submit'").fetchone()
        assert job[0] == "failed" and "ambiguous" in job[1].lower()
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] >= 4
        record = json.loads(db.execute("SELECT handle FROM run_execution WHERE run_id=?", (source["run"].id,)).fetchone()[0])
        assert Path(record["bundle_ref"]) == (restored_dir / "artifacts" / source["run"].id).resolve()
        assert (Path(record["bundle_ref"]) / "manifest.json").is_file()
        assert record["external_kernel_ref"] == "fixture-kernel-identity"
        assert record["code_sha256"] == "a" * 64
        assert record["data_sha256"] == "b" * 64
        assert record["evaluation_sha256"] == "c" * 64
        assert record["remote_bundle_ref"] == "s3://fixture-bucket/artifacts/" + source["run"].id
        report = json.loads(db.execute("SELECT payload FROM requests WHERE id=?", (source["request"]["id"],)).fetchone()[0])["report"]
        assert report["code_diff"] == f"{source['request']['id']}/proposed.diff"
        restored_diff = restored_dir / "research" / report["code_diff"]
        assert restored_diff.is_file()
        assert _sha(restored_diff.read_bytes()) == report["diff_sha256"]
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    with closing(sqlite3.connect(restored_dir / "workspaces" / f"{source['second'].id}.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert json.loads(db.execute("SELECT value FROM workspace_config WHERE key='evaluation'").fetchone()[0])["metric"] == "accuracy"

    class NoLaunch:
        def __init__(self):
            self.prepare_calls = 0
            self.inspect_calls = 0

        def prepare(self, *args, **kwargs):
            self.prepare_calls += 1
            raise AssertionError("restored state must not submit a run")

        def inspect(self, *args, **kwargs):
            self.inspect_calls += 1
            raise AssertionError("no provider inspection is needed for a no-handle ambiguous fixture")

    restarted = Platform(Settings(catalog_path=restored_dir / "catalog.sqlite3"))
    restarted.accounts.discover_local = lambda: []
    no_launch = NoLaunch()
    restarted.notebook_env = no_launch
    try:
        restarted.initialize()
        time.sleep(0.05)
        run = restarted.workspace(source["workspace"].id).runs.require(source["run"].id)
        assert run.status == RunStatus.SUBMISSION_UNCERTAIN
        assert no_launch.prepare_calls == 0
        assert no_launch.inspect_calls == 0
    finally:
        restarted.close()


def test_backup_refuses_live_coordinator_and_lists_pending_work_without_mutating_it(tmp_path):
    source = _make_source(tmp_path)
    adapter = LocalBackup()
    (tmp_path / "snapshots").mkdir()
    lock = CoordinatorLock(source["data_dir"] / "coordinator.lock")
    lock.acquire()
    try:
        with pytest.raises(RuntimeError, match="Another coordinator"):
            adapter.backup(source["data_dir"], tmp_path / "snapshots" / "locked")
    finally:
        lock.release()

    runtime = source["runtime"]
    active_run = runtime.runs.launch(
        source["run"].experiment_id,
        provider="local",
        actor_id="backup-owner",
        request_key="backup-active-run",
    )
    pending_job = runtime.jobs.enqueue("run.cancel", {"run_id": "test-pending-run"})
    pending_request = runtime.workbench.create_request(
        source["workspace"].id,
        "backup-owner",
        "A pending request must remain pending when backup is refused",
        "Processing",
        "",
        [("resolve_agent", "PENDING", "pending fixture")],
    )
    runtime.workbench.update_request_progress(
        source["workspace"].id,
        pending_request["id"],
        status="PENDING",
        stage="plan",
        state="PENDING",
        detail="Pending fixture",
    )
    destination = tmp_path / "snapshots" / "active"
    with pytest.raises(RuntimeError) as error:
        adapter.backup(source["data_dir"], destination)
    message = str(error.value)
    assert pending_job.id in message
    assert active_run.id in message
    assert pending_request["id"] in message
    assert not destination.exists()
    with closing(sqlite3.connect(source["data_dir"] / "workspaces" / f"{source['workspace'].id}.sqlite3")) as db:
        assert db.execute("SELECT state FROM jobs WHERE id=?", (pending_job.id,)).fetchone()[0] == "pending"
        assert db.execute("SELECT status FROM runs WHERE id=?", (active_run.id,)).fetchone()[0] == "QUEUED"
        pending_payload = json.loads(db.execute(
            "SELECT payload FROM requests WHERE id=?", (pending_request["id"],)
        ).fetchone()[0])
        assert pending_payload["status"] == "PENDING"


def test_restore_rejects_nonempty_destination_hash_tampering_and_path_traversal(tmp_path):
    source = _make_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "valid"
    backup_dir.parent.mkdir()
    adapter.backup(source["data_dir"], backup_dir)

    occupied = tmp_path / "occupied"
    occupied.mkdir()
    marker = occupied / "keep.txt"
    marker.write_text("preserve", encoding="utf-8")
    with pytest.raises(FileExistsError, match="must not already exist"):
        adapter.restore(backup_dir, occupied)
    assert marker.read_text(encoding="utf-8") == "preserve"

    tampered = tmp_path / "tampered"
    shutil.copytree(backup_dir, tampered)
    artifact = next(entry for entry in json.loads((tampered / "manifest.json").read_text())["files"] if entry["kind"] == "run_artifact")
    (tampered / artifact["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash or size check failed"):
        adapter.restore(tampered, tmp_path / "tampered-restore")

    missing = tmp_path / "missing-artifact"
    shutil.copytree(backup_dir, missing)
    missing_record = next(
        entry for entry in json.loads((missing / "manifest.json").read_text())["files"]
        if entry["kind"] == "run_artifact"
    )
    (missing / missing_record["path"]).unlink()
    with pytest.raises(ValueError, match="missing or unreadable"):
        adapter.restore(missing, tmp_path / "missing-restore")

    extra = tmp_path / "unmanifested"
    shutil.copytree(backup_dir, extra)
    (extra / "unexpected.txt").write_text("not in manifest", encoding="utf-8")
    with pytest.raises(ValueError, match="missing or unmanifested"):
        adapter.restore(extra, tmp_path / "unmanifested-restore")

    traversal = tmp_path / "traversal"
    shutil.copytree(backup_dir, traversal)
    manifest_path = traversal / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = "../outside.sqlite3"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="safe relative POSIX path|escapes"):
        adapter.restore(traversal, tmp_path / "traversal-restore")
    assert not (tmp_path / "outside.sqlite3").exists()


def test_backup_and_restore_reject_symlinked_managed_artifact_paths(tmp_path):
    source = _make_source(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = source["data_dir"] / "artifacts" / "linked.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable on this Windows host: {exc}")
    with pytest.raises(ValueError, match="symbolic link or reparse point"):
        LocalBackup().backup(source["data_dir"], tmp_path / "symlink-backup")


def _make_v3_source(tmp_path: Path):
    """A real pre-grant data directory: catalog v3 (no grant table), workspaces unchanged."""
    source = _make_source(tmp_path)
    catalog_path = source["data_dir"] / "catalog.sqlite3"
    with closing(sqlite3.connect(catalog_path)) as catalog:
        tables = {row[0] for row in catalog.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "workspace_account_grants" in tables
        # The released catalog had no grant table; the v4 step is purely additive,
        # so removing it reproduces the archived-version shape faithfully.
        catalog.execute("DROP TABLE workspace_account_grants")
        catalog.execute("PRAGMA user_version=3")
        catalog.commit()
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == 3
    source["catalog_path"] = catalog_path
    return source


def _archive_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        digest.update(path.relative_to(directory).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def test_backup_and_verify_accept_a_real_v3_catalog_without_rewriting_it(tmp_path):
    source = _make_v3_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "v3-backup"
    backup_dir.parent.mkdir()
    catalog_path = source["catalog_path"]
    source_bytes = catalog_path.read_bytes()

    created = adapter.backup(source["data_dir"], backup_dir)
    assert created["workspace_count"] == 2

    # The manifest records the version that was actually archived.
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["catalog_schema_version"] == 3
    assert manifest["workspace_schema_version"] == backup_module.WORKSPACE_VERSION
    with closing(sqlite3.connect(backup_dir / "catalog.sqlite3")) as archived:
        assert archived.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {row[0] for row in archived.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "workspace_account_grants" not in tables

    # Archiving and re-verifying never rewrite the source or the archive.
    assert catalog_path.read_bytes() == source_bytes
    before = _archive_digest(backup_dir)
    verified = adapter._verify_bundle(backup_dir)
    assert verified["catalog_schema_version"] == 3
    assert _archive_digest(backup_dir) == before


def test_restoring_a_v3_archive_migrates_only_the_staged_copy(tmp_path):
    source = _make_v3_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "v3-backup"
    backup_dir.parent.mkdir()
    adapter.backup(source["data_dir"], backup_dir)
    archive_before = _archive_digest(backup_dir)
    source_bytes = source["catalog_path"].read_bytes()
    destination = tmp_path / "restored"

    restored = adapter.restore(backup_dir, destination)
    assert restored["scheduler_started"] is False
    assert restored["workspace_count"] == 2 and restored["request_count"] == 1

    with closing(sqlite3.connect(destination / "catalog.sqlite3")) as catalog:
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == 4
        # The migrated restore carries the released history and no new permissions.
        assert catalog.execute("SELECT COUNT(*) FROM workspace_account_grants").fetchone()[0] == 0
        assert catalog.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert catalog.execute("SELECT COUNT(*) FROM oauth_flows").fetchone()[0] == 0
        assert catalog.execute("SELECT display_name FROM users WHERE id='backup-owner'").fetchone()[0]
        workspace_rows = catalog.execute("SELECT id,database_name FROM workspaces ORDER BY id").fetchall()
        assert len(workspace_rows) == 2
        assert [row[0] for row in workspace_rows] == sorted(item["id"] for item in json.loads(
            (backup_dir / "manifest.json").read_text(encoding="utf-8"))["workspaces"])
        for workspace_id, database_name in workspace_rows:
            assert database_name == f"workspaces/{workspace_id}.sqlite3"

    restored_db = destination / "workspaces" / f"{source['workspace'].id}.sqlite3"
    with closing(sqlite3.connect(restored_db)) as workspace_db:
        assert workspace_db.execute(
            "SELECT status FROM runs WHERE id=?", (source["run"].id,)).fetchone()[0] == "SUBMISSION_UNCERTAIN"
        assert workspace_db.execute(
            "SELECT COUNT(*) FROM experiments WHERE id IS NOT NULL").fetchone()[0] >= 1

    # Neither the archive nor the source data directory was touched by the restore.
    assert _archive_digest(backup_dir) == archive_before
    assert source["catalog_path"].read_bytes() == source_bytes


def test_unknown_mismatched_or_boolean_catalog_versions_are_refused(tmp_path):
    source = _make_v3_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "v3-backup"
    backup_dir.parent.mkdir()
    adapter.backup(source["data_dir"], backup_dir)
    manifest_path = backup_dir / "manifest.json"
    original_manifest = manifest_path.read_text(encoding="utf-8")

    def restore_with(catalog_version):
        manifest = json.loads(original_manifest)
        manifest["catalog_schema_version"] = catalog_version
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        destination = tmp_path / f"restore-{catalog_version}"
        with pytest.raises(ValueError, match="incompatible with this application"):
            adapter.restore(backup_dir, destination)
        assert destination.exists() is False
        assert [item for item in tmp_path.iterdir() if item.name.startswith(f".restore-{catalog_version}")] == []

    for unknown in (2, 5, 0, -1, "3", 3.0, True, False, None):
        restore_with(unknown)
    manifest_path.write_text(original_manifest, encoding="utf-8")

    def republish_catalog_hash():
        """Keep file integrity honest so the version contract is what gets tested."""
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest["files"]:
            if item["path"] == "catalog.sqlite3":
                item["sha256"] = hashlib.sha256((backup_dir / "catalog.sqlite3").read_bytes()).hexdigest()
                item["size_bytes"] = (backup_dir / "catalog.sqlite3").stat().st_size
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # A manifest that disagrees with the archived database is refused, in both directions.
    with closing(sqlite3.connect(backup_dir / "catalog.sqlite3")) as archived:
        archived.execute("PRAGMA user_version=4")
        archived.commit()
    republish_catalog_hash()
    with pytest.raises(ValueError, match="incompatible"):
        adapter.restore(backup_dir, tmp_path / "restore-mismatch")
    assert (tmp_path / "restore-mismatch").exists() is False

    with closing(sqlite3.connect(backup_dir / "catalog.sqlite3")) as archived:
        archived.execute("PRAGMA user_version=5")
        archived.commit()
    republish_catalog_hash()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["catalog_schema_version"] = 5
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="incompatible"):
        adapter.restore(backup_dir, tmp_path / "restore-newer")
    assert (tmp_path / "restore-newer").exists() is False


def test_tampered_v3_archive_and_failed_staged_migration_leave_no_destination(tmp_path, monkeypatch):
    source = _make_v3_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "v3-backup"
    backup_dir.parent.mkdir()
    adapter.backup(source["data_dir"], backup_dir)
    archive_before = _archive_digest(backup_dir)

    tampered_dir = tmp_path / "tampered"
    shutil.copytree(backup_dir, tampered_dir)
    archived_workspace = tampered_dir / "workspaces" / f"{source['workspace'].id}.sqlite3"
    archived_workspace.write_bytes(archived_workspace.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="hash or size check failed"):
        adapter.restore(tampered_dir, tmp_path / "tampered-restore")
    assert (tmp_path / "tampered-restore").exists() is False
    assert _archive_digest(backup_dir) == archive_before

    def refuse_migration(connection, *args, **kwargs):
        raise RuntimeError("staged migration refused for this test")

    monkeypatch.setattr(backup_module, "migrate_catalog", refuse_migration)
    destination = tmp_path / "migration-failed"
    with pytest.raises(RuntimeError, match="staged migration refused"):
        adapter.restore(backup_dir, destination)
    assert destination.exists() is False
    assert [item for item in tmp_path.iterdir() if item.name.startswith(f".{destination.name}.restore-")] == []
    # A failed restore leaves the source archive byte-identical and still restorable.
    assert _archive_digest(backup_dir) == archive_before
    monkeypatch.undo()
    assert adapter.restore(backup_dir, destination)["scheduler_started"] is False
    with closing(sqlite3.connect(destination / "catalog.sqlite3")) as catalog:
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == 4


def test_restoring_a_v4_archive_preserves_recorded_grants(tmp_path):
    source = _make_source(tmp_path)
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / "v4-backup"
    backup_dir.parent.mkdir()
    grants = WorkspaceAccountGrantStore(source["data_dir"] / "catalog.sqlite3")
    granted = grants.grant(source["workspace"].id, "fixture-account", "backup-owner")
    adapter.backup(source["data_dir"], backup_dir)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["catalog_schema_version"] == 4

    destination = tmp_path / "restored-v4"
    adapter.restore(backup_dir, destination)
    restored = WorkspaceAccountGrantStore(destination / "catalog.sqlite3")
    assert restored.list_grants(source["workspace"].id) == [granted]


@pytest.fixture
def short_root():
    """Windows keeps a 260-character path ceiling and the Kaggle journal names are long."""
    root = Path(tempfile.mkdtemp(prefix="kb-"))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _kaggle_digest(value: dict) -> str:
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _add_kaggle_state(source, *, max_runs=1, enabled=True):
    """Attach genuine-shape local Kaggle state: policy, one reservation and one package journal."""
    data_dir = source["data_dir"]
    run_id = source["run"].id
    account_ref = "25520221_access_token.txt"
    username = "cnghunhtrung"
    attempt_id = "389b482a0edc4f47b0cfb1588db451f2"
    bundle_root = data_dir / "artifacts" / run_id
    manifest_sha = _sha((bundle_root / "manifest.json").read_bytes())
    slug = f"{username}/ailab-{run_id[4:]}"
    policy = {
        "version": 1, "enabled": enabled, "launch_authorized": enabled, "account_ref": account_ref,
        "username": username, "private": True, "target_python": "3.13.15", "accelerator": "CPU",
        "data_scope": "synthetic-only", "max_runs": max_runs, "max_runtime_seconds": 900,
        "max_package_bytes": 1_000_000, "allowed_competitions": [], "allowed_datasets": [],
    }
    (data_dir / "kaggle-smoke-policy.json").write_text(
        json.dumps(policy, sort_keys=True, indent=2), encoding="utf-8")
    (data_dir / "kaggle-verified-identity.json").write_text(json.dumps(
        {"account_ref": account_ref, "credential_sha256": "d" * 64, "username": username,
         "verified_at": "2026-10-04T04:20:06.825164+00:00"}, sort_keys=True), encoding="utf-8")
    (data_dir / "kaggle-runtime-profile.json").write_text(json.dumps(
        {"account_ref": account_ref, "run_id": run_id, "manifest_sha256": manifest_sha,
         "username": username, "version": 1, "python": "3.13.15"}, sort_keys=True), encoding="utf-8")
    reservations = data_dir / "kaggle-smoke-reservations"
    reservations.mkdir()
    reservation_path = reservations / f"{hashlib.sha256(account_ref.encode()).hexdigest()}.json.{run_id}.json"
    reservation_path.write_text(json.dumps(
        {"account_ref": account_ref, "username": username, "run_id": run_id, "policy_version": 1,
         "kind": "smoke", "manifest_sha256": manifest_sha, "source_sha256": "e" * 64,
         "kernel_slug": slug}, sort_keys=True), encoding="utf-8")
    attempt_root = data_dir / "kaggle-packages" / attempt_id
    attempt_root.mkdir(parents=True)
    kernel = b'{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}\n'
    package_path = attempt_root / "kernel.ipynb"
    package_path.write_bytes(kernel)
    handle = {
        "adapter": "kaggle-v1", "attempt_id": attempt_id, "run_id": run_id, "account_ref": account_ref,
        "username": username, "slug": slug, "new_title": f"ailab-{run_id[4:]}",
        "bundle_ref": str(bundle_root.resolve()), "manifest_sha256": manifest_sha,
        "archive_sha256": "f" * 64, "package_path": str(package_path.resolve()),
        "package_sha256": _sha(kernel), "private": True,
        "checkpoint_capability": "POST_TERMINAL_ONLY", "logs_capability": "PAGINATED_REPLAY",
        "actual_ref": None, "kernel_id": None, "session_id": None, "version": None,
    }
    intent = dict(handle)
    intent["intent_sha256"] = _kaggle_digest(intent)
    (attempt_root / "intent.json").write_text(
        json.dumps(intent, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    receipt = {"version": 1, "script_version_id": 216340773, "kernel_id": 136982660,
               "session_id": 355058895, "actual_ref": slug, "receipt_source_sha256": "a" * 64,
               "intent_sha256": intent["intent_sha256"], "verified_at": "2026-10-04T05:19:36.434005+00:00"}
    receipt["receipt_sha256"] = _kaggle_digest(receipt)
    (attempt_root / "receipt.json").write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    workspace_db = data_dir / "workspaces" / f"{source['workspace'].id}.sqlite3"
    with closing(sqlite3.connect(workspace_db)) as db:
        db.execute(
            "UPDATE run_execution SET handle=? WHERE run_id=?",
            (json.dumps({"handle": json.dumps(handle, sort_keys=True), "manifest_sha256": manifest_sha,
                         "bundle_ref": str(bundle_root.resolve())}, sort_keys=True), run_id),
        )
        db.commit()
    return {"account_ref": account_ref, "username": username, "attempt_id": attempt_id, "run_id": run_id,
            "handle": handle, "receipt": receipt, "reservation_path": reservation_path,
            "attempt_root": attempt_root, "manifest_sha256": manifest_sha}


def _add_custom_kaggle_state(source, *, max_runs=1, enabled=True):
    """Attach a genuine-shape custom allowance: its own policy document and one spent run."""
    data_dir = source["data_dir"]
    run_id = source["run"].id
    account_ref = "25520221_access_token.txt"
    username = "cnghunhtrung"
    policy = {
        "version": 1, "enabled": enabled, "launch_authorized": enabled, "account_ref": account_ref,
        "username": username, "private": True, "target_python": "3.13.15", "accelerator": "CPU",
        "data_scope": "embedded-pinned-file", "max_runs": max_runs, "max_runtime_seconds": 1800,
        "max_package_bytes": 1_000_000, "max_input_bytes": 1_000_000, "max_output_bytes": 1_000_000,
        "allowed_recipes": ["project.owner_linear_fit"], "allowed_competitions": [],
        "allowed_datasets": [],
    }
    assert custom_policy_is_valid(policy)
    (data_dir / "kaggle-custom-policy.json").write_text(
        json.dumps(policy, sort_keys=True, indent=2), encoding="utf-8")
    reservations = data_dir / "kaggle-custom-reservations"
    reservations.mkdir()
    path = reservations / f"{hashlib.sha256(account_ref.encode()).hexdigest()}.json.{run_id}.json"
    path.write_text(json.dumps(
        {"account_ref": account_ref, "username": username, "run_id": run_id, "policy_version": 1,
         "kind": "custom", "policy_sha256": "b" * 64, "recipe": "project.owner_linear_fit",
         "manifest_sha256": "c" * 64, "source_sha256": "e" * 64, "data_sha256": "f" * 64,
         "kernel_slug": f"{username}/ailab-{run_id[4:]}"}, sort_keys=True), encoding="utf-8")
    return path


def test_restore_keeps_the_spent_custom_allowance_and_disables_it(short_root):
    """The custom allowance is archived state: its exact spend survives and both flags go off."""
    source = _make_source(short_root)
    _add_kaggle_state(source)
    custom_reservation = _add_custom_kaggle_state(source)
    original_bytes = custom_reservation.read_bytes()
    adapter = LocalBackup()
    backup_dir = short_root / "b-custom"
    adapter.backup(source["data_dir"], backup_dir)
    destination = short_root / "r-custom"
    restored = adapter.restore(backup_dir, destination)["kaggle_state"]
    assert restored["custom_policy_present"] is True
    assert restored["custom_policy_enabled"] is False
    assert restored["custom_policy_changed_fields"] == ["enabled", "launch_authorized"]
    assert restored["custom_reservations_preserved"] == 1
    assert restored["custom_retained_limits"]["allowed_recipes"] == ["project.owner_linear_fit"]
    # The smoke allowance keeps its own recorded spend and flag behaviour.
    assert restored["policy_enabled"] is False and restored["reservations_preserved"] == 1
    document = json.loads((destination / "kaggle-custom-policy.json").read_text(encoding="utf-8"))
    assert document["enabled"] is False and document["launch_authorized"] is False
    assert document["max_runs"] == 1 and document["target_python"] == "3.13.15"
    copied = destination / "kaggle-custom-reservations" / custom_reservation.name
    assert copied.read_bytes() == original_bytes
    # The restored directory holds both allowance documents and both spend counters.
    assert sorted(p.name for p in destination.glob("kaggle-*policy.json")) == [
        "kaggle-custom-policy.json", "kaggle-smoke-policy.json"]


@pytest.mark.parametrize("damage", ["invalid_document", "secret_shaped", "unknown_kind", "symlinked"])
def test_a_damaged_custom_allowance_is_refused_before_publication(short_root, damage):
    source = _make_source(short_root)
    _add_kaggle_state(source)
    custom_reservation = _add_custom_kaggle_state(source)
    policy_path = source["data_dir"] / "kaggle-custom-policy.json"
    if damage == "invalid_document":
        policy_path.write_text(json.dumps({"version": 1, "enabled": True}, sort_keys=True), encoding="utf-8")
    elif damage == "secret_shaped":
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        policy["api_token"] = "KGAT_fixture-not-a-real-secret"
        policy_path.write_text(json.dumps(policy, sort_keys=True), encoding="utf-8")
    elif damage == "unknown_kind":
        record = json.loads(custom_reservation.read_text(encoding="utf-8"))
        record["kind"] = "smoke"
        custom_reservation.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    else:
        outside = short_root / "outside-custom-reservation.json"
        outside.write_text("{}", encoding="utf-8")
        try:
            os.symlink(outside, custom_reservation.with_name("linked.json" + custom_reservation.name[5:]))
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"Symlink creation is unavailable on this Windows host: {exc}")
    adapter = LocalBackup()
    destination = short_root / f"r-{damage}"
    with pytest.raises(ValueError):
        adapter.backup(source["data_dir"], short_root / f"b-{damage}")
        adapter.restore(short_root / f"b-{damage}", destination)
    assert not destination.exists()
    assert [item for item in destination.parent.iterdir()
            if item.name.startswith(f".{destination.name}.")] == []


def _handle_from(workspace_db: Path, run_id: str):
    with closing(sqlite3.connect(workspace_db)) as db:
        raw = db.execute("SELECT handle FROM run_execution WHERE run_id=?", (run_id,)).fetchone()[0]
    outer = json.loads(raw)
    return outer, json.loads(outer["handle"])


def test_restore_keeps_the_spent_kaggle_allowance_and_disables_the_launch_policy(short_root):
    source = _make_source(short_root)
    state = _add_kaggle_state(source, max_runs=1)
    adapter = LocalBackup()
    backup_dir = short_root / "b1"
    adapter.backup(source["data_dir"], backup_dir)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    kinds = {item["kind"] for item in manifest["files"]}
    assert {"kaggle_policy", "kaggle_identity", "kaggle_runtime_profile", "kaggle_reservation",
            "kaggle_package_intent", "kaggle_package_receipt", "kaggle_package_kernel"} <= kinds
    assert not {item["path"] for item in manifest["files"]} & {".env", "cookies.json", "unrelated.txt"}

    destination = short_root / "r1"
    restored = adapter.restore(backup_dir, destination)
    kaggle = restored["kaggle_state"]
    assert kaggle["policy_present"] is True and kaggle["policy_enabled"] is False
    assert kaggle["policy_changed_fields"] == ["enabled", "launch_authorized"]
    assert kaggle["retained_limits"]["max_runs"] == 1
    assert kaggle["retained_limits"]["max_runtime_seconds"] == 900
    assert kaggle["reservations_preserved"] == 1 and kaggle["packages_preserved"] == 1

    policy = json.loads((destination / "kaggle-smoke-policy.json").read_text(encoding="utf-8"))
    assert policy["enabled"] is False and policy["launch_authorized"] is False
    assert policy["max_runs"] == 1 and policy["max_package_bytes"] == 1_000_000
    assert policy["account_ref"] == state["account_ref"] and policy["private"] is True
    restored_reservation = destination / "kaggle-smoke-reservations" / state["reservation_path"].name
    assert restored_reservation.read_bytes() == state["reservation_path"].read_bytes()

    gate = KaggleLaunchGate(destination, short_root)
    assert gate.status(state["account_ref"])["enabled"] is False
    # The one-use reservation travels with the archive, so the restored allowance is
    # already spent and an explicit owner re-enable cannot recover or duplicate it.
    assert gate._used(state["account_ref"]) == 1 == policy["max_runs"]
    gate.path.write_text(json.dumps({**policy, "enabled": True, "launch_authorized": True},
                                    sort_keys=True, indent=2), encoding="utf-8")
    assert gate._used(state["account_ref"]) == 1
    assert restored_reservation.read_bytes() == state["reservation_path"].read_bytes()


def test_restored_kaggle_handle_resolves_inside_the_new_root_with_unchanged_identity(short_root):
    source = _make_source(short_root)
    state = _add_kaggle_state(source)
    adapter = LocalBackup()
    backup_dir = short_root / "b2"
    adapter.backup(source["data_dir"], backup_dir)
    destination = short_root / "r2"
    adapter.restore(backup_dir, destination)

    workspace_db = destination / "workspaces" / f"{source['workspace'].id}.sqlite3"
    outer, inner = _handle_from(workspace_db, state["run_id"])
    for key in ("bundle_ref", "package_path"):
        assert Path(inner[key]).is_relative_to(destination) and Path(inner[key]).exists()
        assert not Path(inner[key]).is_relative_to(source["data_dir"])
    assert outer["bundle_ref"] == inner["bundle_ref"]
    identity = ("adapter", "attempt_id", "run_id", "account_ref", "username", "slug", "new_title",
                "manifest_sha256", "archive_sha256", "package_sha256", "private", "version",
                "session_id", "kernel_id", "actual_ref")
    assert {key: inner[key] for key in identity} == {key: state["handle"][key] for key in identity}

    journal = destination / "kaggle-packages" / state["attempt_id"]
    intent = json.loads((journal / "intent.json").read_text(encoding="utf-8"))
    receipt = json.loads((journal / "receipt.json").read_text(encoding="utf-8"))
    assert Path(intent["package_path"]).is_relative_to(destination)
    assert receipt["intent_sha256"] == intent["intent_sha256"]
    assert receipt["version"] == state["receipt"]["version"]
    assert receipt["session_id"] == state["receipt"]["session_id"]

    env = KaggleNotebookEnv(destination / "kaggle-packages", lambda ref: None,
                            lambda *args: {"api_token": "unused-in-this-check"})
    accepted = env._handle(outer["handle"])
    assert accepted["package_path"] == intent["package_path"] == inner["package_path"]
    assert accepted["manifest_sha256"] == state["manifest_sha256"]
    assert accepted["actual_ref"] == state["receipt"]["actual_ref"]


def test_kaggle_state_that_is_tampered_escaped_or_credential_shaped_is_refused(short_root):
    source = _make_source(short_root)
    state = _add_kaggle_state(source)
    adapter = LocalBackup()
    backup_dir = short_root / "b3"
    adapter.backup(source["data_dir"], backup_dir)

    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    relative = next(item["path"] for item in manifest["files"] if item["kind"] == "kaggle_reservation")
    reservation = backup_dir / relative
    changed = json.loads(reservation.read_text(encoding="utf-8"))
    changed["run_id"] = "run_" + "0" * 32
    reservation.write_text(json.dumps(changed, sort_keys=True), encoding="utf-8")
    for item in manifest["files"]:
        if item["path"] == relative:
            item["sha256"] = _sha(reservation.read_bytes())
            item["size_bytes"] = reservation.stat().st_size
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="reservation"):
        adapter.restore(backup_dir, short_root / "r3a")
    assert not (short_root / "r3a").exists()

    clean = short_root / "c3"
    adapter.backup(source["data_dir"], clean)
    (clean / "kaggle-smoke-reservations" / "token.txt").write_text(
        "KGAT_not-a-real-token", encoding="utf-8")
    with pytest.raises(ValueError, match="unmanifested"):
        adapter.restore(clean, short_root / "r3b")
    assert not (short_root / "r3b").exists()

    journal = source["data_dir"] / "kaggle-packages" / state["attempt_id"] / "intent.json"
    escaped = json.loads(journal.read_text(encoding="utf-8"))
    escaped.pop("intent_sha256", None)
    escaped["package_path"] = str((short_root / "outside" / state["attempt_id"] / "kernel.ipynb").resolve())
    escaped["intent_sha256"] = _kaggle_digest(escaped)
    journal.write_text(json.dumps(escaped, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    destination = short_root / "e3"
    with pytest.raises(ValueError, match="outside its private attempt directory"):
        adapter.backup(source["data_dir"], destination)
    assert not destination.exists()
    assert [item for item in destination.parent.iterdir()
            if item.name.startswith(f".{destination.name}.")] == []


def test_kaggle_state_rejects_a_symlinked_reservation(short_root):
    source = _make_source(short_root)
    _add_kaggle_state(source)
    outside = short_root / "outside-reservation.json"
    outside.write_text("{}", encoding="utf-8")
    link = source["data_dir"] / "kaggle-smoke-reservations" / (
        hashlib.sha256(b"linked-account").hexdigest() + ".json.run_" + "1" * 32 + ".json")
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation is unavailable on this Windows host: {exc}")
    with pytest.raises(ValueError, match="symbolic link or reparse point"):
        LocalBackup().backup(source["data_dir"], short_root / "b5")
    assert not (short_root / "b5").exists()


def test_an_archive_without_optional_kaggle_state_still_restores_disabled(short_root):
    source = _make_source(short_root)
    state = _add_kaggle_state(source)
    data_dir = source["data_dir"]
    shutil.rmtree(data_dir / "kaggle-packages")
    shutil.rmtree(data_dir / "kaggle-smoke-reservations")
    (data_dir / "kaggle-smoke-policy.json").unlink()
    adapter = LocalBackup()
    backup_dir = short_root / "b4"
    adapter.backup(data_dir, backup_dir)
    destination = short_root / "r4"
    restored = adapter.restore(backup_dir, destination)
    assert restored["kaggle_state"] == {
        "policy_present": False, "policy_enabled": False, "policy_changed_fields": [],
        "retained_limits": None, "reservations_preserved": 0, "packages_preserved": 0,
        "custom_policy_present": False, "custom_policy_enabled": False,
        "custom_policy_changed_fields": [], "custom_retained_limits": None,
        "custom_reservations_preserved": 0,
        "journals_rebased": [],
    }
    assert KaggleLaunchGate(destination, short_root).status()["enabled"] is False
    # The untouched handle keeps its recorded local path, so it is simply not usable here.
    _, inner = _handle_from(destination / "workspaces" / f"{source['workspace'].id}.sqlite3",
                            state["run_id"])
    assert Path(inner["package_path"]).is_relative_to(data_dir)
