from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

import pytest

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.enums import RunStatus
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
