"""Released v9 workspaces stay readable, verifiable and restorable.

These tests build the *released* shapes by running the application's own
migrations up to their old targets in a throw-away fixture, then prove that the
backup, verify, restore and export paths accept them, archive them at their real
declared version, and advance only the staged restore copy.
"""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from agent_platform.infrastructure.persistence import backup as backup_module
from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.backup import LocalBackup
from agent_platform.infrastructure.persistence.markdown_export import LocalMarkdownExporter


WS = "ws_" + "1" * 32
EXP = "exp_" + "3" * 32
RUN = "run_" + "2" * 32
NOW = "2026-01-02T03:04:05.000000+00:00"
PAGE = "4ed281b5-5ea0-8196-b28e-f480fc93c926"
DS = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
RUN_MARKER = f"ailab:run:{WS}:{RUN}"
TOGGLE = "6ed281b5-5ea0-8196-b28e-f480fc93c926"
TOGGLE_MARKER = f"ailab:logs:{WS}:{RUN}:v1"
BATCH_MARKER = f"{TOGGLE_MARKER}:1-2:deadbeef"
PENDING_PAYLOAD = {
    "marker": BATCH_MARKER, "first_sequence": 1, "last_sequence": 2, "generation": "gen-1", "gap": None,
    "parts": [{"part_index": 0, "part_count": 1, "language": "plain text", "text": "[1] INFO line one"}],
}
RUN_PAYLOAD = {
    "id": RUN, "workspace_id": WS, "experiment_id": EXP, "status": "SUCCEEDED", "provider": "local",
    "requested_by": "compat-owner", "created_at": NOW,
}
EXPERIMENT_PAYLOAD = {
    "id": EXP, "name": "Compat fixture", "objective": "Keep a released shape readable",
    "created_by": "compat-owner", "status": "READY", "created_at": NOW, "config": {},
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree_digest(root: Path, ignore=("coordinator.lock",)) -> str:
    """Content digest of a tree; the coordinator's own lock file is not content.

    `backup` takes the coordinator lock in the live data directory as released
    behaviour, so that one zero-byte file is excluded from the read-only proof.
    """
    digest = hashlib.sha256()
    for path in sorted(item for item in Path(root).rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        if relative in ignore:
            continue
        digest.update(relative.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    """Fixture-only connection: the application's own sessions stay untouched."""
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA synchronous = OFF")
    return connection


def _make_source(tmp_path: Path, *, workspace_version=9, catalog_version=4, log_sync=None,
                 notes=False, name="released-data"):
    data_dir = tmp_path / name
    (data_dir / "workspaces").mkdir(parents=True)
    workspace_path = data_dir / "workspaces" / f"{WS}.sqlite3"

    with closing(_connect(data_dir / "catalog.sqlite3")) as catalog:
        schema.migrate_catalog(catalog, target_version=catalog_version)
        catalog.execute(
            "INSERT INTO workspaces(id,slug,name,created_by,created_at,database_name,provisioning_state,"
            "schema_version) VALUES(?,?,?,?,?,?,?,?)",
            (WS, "compat-fixture", "Compat fixture", "compat-owner", NOW, f"workspaces/{WS}.sqlite3",
             "READY", workspace_version),
        )
        catalog.execute(
            "INSERT INTO account_snapshots(account_ref,provider,state,observed_at,payload,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            ("compat-account", "kaggle", "CREDENTIAL_MISSING", NOW,
             json.dumps({"account_ref": "compat-account", "provider": "kaggle", "state": "CREDENTIAL_MISSING",
                         "credential_present": False}), NOW),
        )
        catalog.commit()

    with closing(_connect(workspace_path)) as db:
        schema.migrate_workspace(db, target_version=workspace_version)
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload)"
                   " VALUES(?,?,?,?,?,?)", (EXP, WS, "READY", NOW, 1, json.dumps(EXPERIMENT_PAYLOAD)))
        db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)"
                   " VALUES(?,?,?,?,?,?,?,?)", (RUN, WS, EXP, "SUCCEEDED", NOW, 1, None, json.dumps(RUN_PAYLOAD)))
        db.execute("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                   (RUN, 1, NOW, "INFO", "line one"))
        db.execute("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                   (RUN, 2, NOW, "WARNING", "line two"))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                   "data_source_id,database_url) VALUES(1,1,1,?, 'READY',?,?)",
                   ("3ed281b5-5ea0-8196-b28e-f480fc93c926", DS, "https://www.notion.so/fixture"))
        db.execute("INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                   "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                   "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,'ACK',1,?,?,1,?,'SYNCED',?)",
                   (RUN, PAGE, RUN_MARKER, "a" * 64, json.dumps({"spec_snapshot": {}, "logs": "included"}),
                    "a" * 64, NOW))
        if log_sync is not None:
            db.execute(
                "INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,toggle_block_id,"
                "toggle_marker,toggle_phase,acknowledged_through,pending_first_sequence,pending_last_sequence,"
                "pending_sha256,pending_marker,pending_payload,pending_phase,job_id,recovery_reason,state,"
                "error_category,required_action,updated_at) VALUES(1,?,?,?,?,'READY',?,?,?,?,?,?,'UNCERTAIN',NULL,"
                "NULL,'WAITING_USER','NOTION_LOG_BATCH_UNRESOLVED',?,?)",
                (RUN, PAGE, log_sync["toggle_block_id"], TOGGLE_MARKER, log_sync["acknowledged_through"],
                 log_sync.get("pending_first_sequence"), log_sync.get("pending_last_sequence"),
                 log_sync.get("pending_sha256"), log_sync.get("pending_marker"),
                 json.dumps(log_sync.get("pending_payload"), sort_keys=True), log_sync["required_action"], NOW),
            )
        if notes:
            # A released v11 workspace carries observed team-notes state: an
            # accepted revision, a second accepted revision and one labelled
            # bounded diagnostic observation, plus a recorded conflict.
            db.execute(
                "INSERT INTO notion_run_notes(binding_version,local_run_id,remote_page_id,state,current_revision,"
                "current_digest,current_complete,current_truncated,partial_revision,baseline_revision,"
                "baseline_platform_revision,conflict,conflict_refs,observed_at,page_last_edited_time,page_editor_id,"
                "job_id,error_category,required_action,updated_at) VALUES(1,?,?,'STALE',2,?,1,0,3,2,?,1,?,?,?,?,"
                "NULL,'NOTION_NOTES_OVERSIZED',?,?)",
                (RUN, PAGE, "c" * 64, "b" * 64,
                 json.dumps({"kind": "edited_in_both_places", "remote_before": 1, "remote_after": 2,
                             "platform_before": "a" * 64, "platform_after": "b" * 64, "observed_at": NOW}),
                 NOW, NOW, "user-page-editor", "The Notes value is longer than the platform bound", NOW),
            )
            for revision, source, complete, truncated, text, reason in (
                (1, "text", 1, 0, "human edit one", None),
                (2, "text", 1, 0, "human edit two", None),
                (3, "diagnostic", 0, 1, "x" * 40, "NOTION_NOTES_OVERSIZED"),
            ):
                db.execute(
                    "INSERT INTO notion_run_note_revisions(binding_version,local_run_id,revision,digest,source,"
                    "complete,truncated,text,text_chars,mentions,partial_reason,observed_at,page_last_edited_time,"
                    "page_editor_id,platform_revision,created_at) VALUES(1,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?)",
                    (RUN, revision, hashlib.sha256(f"{revision}:{text}".encode()).hexdigest(), source, complete,
                     truncated, text, len(text), reason, NOW, NOW, "user-page-editor", "a" * 64, NOW),
                )
        db.commit()

    artifact_root = data_dir / "artifacts" / RUN
    artifact_root.mkdir(parents=True)
    (artifact_root / "workload.py").write_bytes(b"def run():\n    return 'released'\n")
    return {"data_dir": data_dir, "workspace_path": workspace_path, "artifact_root": artifact_root}


def _manifest(backup_dir: Path) -> dict:
    return json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))


def _publish_manifest(backup_dir: Path) -> None:
    """Re-hash the archived files so a tamper test exercises the version contract."""
    manifest = _manifest(backup_dir)
    for item in manifest["files"]:
        saved = backup_dir.joinpath(*Path(item["path"]).parts)
        item["size_bytes"] = saved.stat().st_size
        item["sha256"] = _sha(saved.read_bytes())
    (backup_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _snapshot(tmp_path: Path, source, name="released-v9"):
    adapter = LocalBackup()
    backup_dir = tmp_path / "snapshots" / name
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    adapter.backup(source["data_dir"], backup_dir)
    return adapter, backup_dir


def test_a_released_v9_source_is_archived_at_its_declared_versions(tmp_path):
    source = _make_source(tmp_path, catalog_version=3, workspace_version=9)
    source_digest = _tree_digest(source["data_dir"])
    adapter, backup_dir = _snapshot(tmp_path, source)

    manifest = _manifest(backup_dir)
    assert manifest["catalog_schema_version"] == 3
    assert manifest["workspace_schema_version"] == 9
    assert [item["schema_version"] for item in manifest["workspaces"]] == [9]
    assert {item["kind"] for item in manifest["files"]} == {"catalog", "workspace_database", "run_artifact"}

    with closing(_connect(backup_dir / "catalog.sqlite3")) as catalog:
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == 3
    with closing(_connect(backup_dir / "workspaces" / f"{WS}.sqlite3")) as archived:
        assert archived.execute("PRAGMA user_version").fetchone()[0] == 9
        assert archived.execute(
            "SELECT name FROM sqlite_master WHERE name='notion_log_syncs'").fetchone() is None
        assert archived.execute("SELECT COUNT(*) FROM run_logs WHERE run_id=?", (RUN,)).fetchone()[0] == 2
    verified = adapter._verify_bundle(backup_dir)
    assert verified["workspace_schema_version"] == 9
    # Archiving reads the released source and leaves every original byte in place.
    assert _tree_digest(source["data_dir"]) == source_digest


def test_a_released_v9_source_exports_without_mutating_the_original(tmp_path):
    source = _make_source(tmp_path, catalog_version=3, workspace_version=9)
    before = _tree_digest(source["data_dir"])
    exporter = LocalMarkdownExporter()
    report = exporter.read_workspace(source["data_dir"], WS, include_logs=True)
    assert report["workspace"]["id"] == WS
    assert [item["id"] for item in report["experiments"]] == [EXP]
    assert [item["id"] for item in report["runs"]] == [RUN]
    assert _tree_digest(source["data_dir"]) == before
    assert schema.WORKSPACE_VERSION == 11, "the released source stays readable at 9 while the app is at 11"


def test_a_released_v9_archive_restores_into_a_fresh_v11_destination(tmp_path):
    source = _make_source(tmp_path, catalog_version=3, workspace_version=9)
    source_digest = _tree_digest(source["data_dir"])
    adapter, backup_dir = _snapshot(tmp_path, source)
    archive_digest = _tree_digest(backup_dir)

    destination = tmp_path / "restored-data"
    restored = adapter.restore(backup_dir, destination)
    assert restored["workspace_count"] == 1

    with closing(_connect(destination / "catalog.sqlite3")) as catalog:
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == schema.CATALOG_VERSION
        row = catalog.execute("SELECT provisioning_state,schema_version,database_name FROM workspaces").fetchone()
        assert tuple(row) == ("READY", 11, f"workspaces/{WS}.sqlite3")
        assert catalog.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert catalog.execute("SELECT COUNT(*) FROM oauth_flows").fetchone()[0] == 0
    with closing(_connect(destination / "workspaces" / f"{WS}.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_note_revisions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM run_logs WHERE run_id=?", (RUN,)).fetchone()[0] == 2
        assert json.loads(db.execute("SELECT payload FROM runs WHERE id=?", (RUN,)).fetchone()[0]) == RUN_PAYLOAD
        mirror = db.execute("SELECT data_source_id,collection_state FROM notion_mirror").fetchone()
        assert tuple(mirror) == (DS, "READY")
        pinned = db.execute("SELECT remote_page_id,create_state,state FROM notion_run_mirrors").fetchone()
        assert tuple(pinned) == (PAGE, "ACK", "SYNCED")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (destination / "artifacts" / RUN / "workload.py").read_bytes() == b"def run():\n    return 'released'\n"
    # Neither the archive nor the released source is migrated or rewritten.
    assert _tree_digest(backup_dir) == archive_digest
    assert _tree_digest(source["data_dir"]) == source_digest
    with closing(_connect(backup_dir / "workspaces" / f"{WS}.sqlite3")) as archived:
        assert archived.execute("PRAGMA user_version").fetchone()[0] == 9


def test_a_v10_archive_restore_preserves_durable_log_sync_state(tmp_path):
    digest = _sha(json.dumps(PENDING_PAYLOAD, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sync = {
        "toggle_block_id": TOGGLE, "acknowledged_through": 2, "pending_first_sequence": 3,
        "pending_last_sequence": 4, "pending_sha256": digest, "pending_marker": BATCH_MARKER,
        "pending_payload": PENDING_PAYLOAD, "required_action": "Inspect the logs toggle for the recorded marker",
    }
    source = _make_source(tmp_path, catalog_version=4, workspace_version=10, log_sync=sync)
    adapter, backup_dir = _snapshot(tmp_path, source, name="released-v10")
    archive_digest = _tree_digest(backup_dir)
    assert _manifest(backup_dir)["workspace_schema_version"] == 10

    destination = tmp_path / "restored-v10"
    adapter.restore(backup_dir, destination)
    with closing(_connect(destination / "workspaces" / f"{WS}.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        row = db.execute(
            "SELECT toggle_block_id,toggle_marker,toggle_phase,acknowledged_through,pending_first_sequence,"
            "pending_last_sequence,pending_sha256,pending_marker,pending_payload,pending_phase,state,"
            "error_category,required_action FROM notion_log_syncs").fetchone()
        assert row[0] == TOGGLE and row[1] == TOGGLE_MARKER and row[2] == "READY"
        assert row[3] == 2 and row[4] == 3 and row[5] == 4 and row[6] == digest and row[7] == BATCH_MARKER
        assert json.loads(row[8]) == PENDING_PAYLOAD
        assert row[9] == "UNCERTAIN" and row[10] == "WAITING_USER"
        assert row[11] == "NOTION_LOG_BATCH_UNRESOLVED" and row[12] == sync["required_action"]
        assert db.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 1
    assert _tree_digest(backup_dir) == archive_digest


@pytest.mark.parametrize("value", [8, 12, 0, -1, True, False, 9.0, "9", "9 ", None, [9]])
def test_unknown_or_future_workspace_versions_are_refused(tmp_path, value):
    source = _make_source(tmp_path, workspace_version=9)
    adapter, backup_dir = _snapshot(tmp_path, source)
    manifest = _manifest(backup_dir)
    manifest["workspace_schema_version"] = value
    (backup_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    destination = tmp_path / "refused"
    with pytest.raises(ValueError, match="incompatible with this application"):
        adapter.restore(backup_dir, destination)
    assert destination.exists() is False
    assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".refused.restore-")] == []


def test_a_manifest_that_disagrees_with_an_archived_workspace_is_refused(tmp_path):
    source = _make_source(tmp_path, workspace_version=9)
    adapter, backup_dir = _snapshot(tmp_path, source)

    manifest = _manifest(backup_dir)
    manifest["workspaces"][0]["schema_version"] = 10
    (backup_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="workspace index is malformed"):
        adapter.restore(backup_dir, tmp_path / "mismatched-index")
    assert (tmp_path / "mismatched-index").exists() is False

    manifest["workspaces"][0]["schema_version"] = 9
    (backup_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    archived = backup_dir / "workspaces" / f"{WS}.sqlite3"
    with closing(_connect(archived)) as db:
        db.execute("PRAGMA user_version=8")  # an older database under a v9 manifest
        db.commit()
    _publish_manifest(backup_dir)
    with pytest.raises(ValueError, match="incompatible; expected 9"):
        adapter.restore(backup_dir, tmp_path / "mismatched-header")
    assert (tmp_path / "mismatched-header").exists() is False


def test_a_failed_staged_workspace_migration_leaves_no_destination_or_stage(tmp_path, monkeypatch):
    source = _make_source(tmp_path, workspace_version=9)
    adapter, backup_dir = _snapshot(tmp_path, source)
    archive_digest = _tree_digest(backup_dir)
    source_digest = _tree_digest(source["data_dir"])

    def refuse(connection, *args, **kwargs):
        raise RuntimeError("staged workspace migration refused for this test")

    monkeypatch.setattr(backup_module, "migrate_workspace", refuse)
    destination = tmp_path / "migration-failed"
    with pytest.raises(RuntimeError, match="staged workspace migration refused"):
        adapter.restore(backup_dir, destination)
    assert destination.exists() is False
    assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".migration-failed.restore-")] == []
    assert _tree_digest(backup_dir) == archive_digest
    assert _tree_digest(source["data_dir"]) == source_digest


def test_version_constants_keep_catalog_parity_and_add_only_the_workspace_step():
    assert schema.CATALOG_VERSION == 4
    assert schema.SUPPORTED_CATALOG_VERSIONS == (3, 4)
    assert schema.WORKSPACE_VERSION == 11
    assert schema.SUPPORTED_WORKSPACE_VERSIONS == (9, 10, 11)
    assert isinstance(schema.SUPPORTED_WORKSPACE_VERSIONS, tuple)
    assert all(type(item) is int for item in schema.SUPPORTED_WORKSPACE_VERSIONS)
    assert schema.known_workspace_version(9) == 9 and schema.known_workspace_version(10) == 10
    assert schema.known_workspace_version(11) == 11
    for refused in (8, 12, 0, -1, True, False, 9.0, "9", None, [9], {"9": 9}):
        with pytest.raises(ValueError):
            schema.known_workspace_version(refused)
    # Every released step is additive: 9 -> 10 adds the empty log-sync table, and
    # 10 -> 11 adds only the two empty imported-notes tables.
    with closing(_connect(Path(":memory:"))) as memory:
        memory.execute("PRAGMA foreign_keys=ON")
        schema.migrate_workspace(memory, target_version=9)
        before = {row[0] for row in memory.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        schema.migrate_workspace(memory, target_version=10)
        after = {row[0] for row in memory.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert after - before == {"notion_log_syncs"}
        assert memory.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 0
        schema.migrate_workspace(memory, target_version=11)
        final = {row[0] for row in memory.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert final - after == {"notion_run_notes", "notion_run_note_revisions"}
        assert memory.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert memory.execute("SELECT COUNT(*) FROM notion_run_note_revisions").fetchone()[0] == 0


def test_a_v11_archive_restore_preserves_the_imported_notes_history(tmp_path):
    """The observed human-notes history survives backup and restore unchanged."""
    source = _make_source(tmp_path, workspace_version=11, notes=True)
    adapter, backup_dir = _snapshot(tmp_path, source, name="released-v11")
    archive_digest = _tree_digest(backup_dir)
    assert _manifest(backup_dir)["workspace_schema_version"] == 11

    destination = tmp_path / "restored-v11"
    adapter.restore(backup_dir, destination)
    with closing(_connect(destination / "workspaces" / f"{WS}.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        state = db.execute(
            "SELECT binding_version,remote_page_id,state,current_revision,current_complete,current_truncated,"
            "partial_revision,baseline_revision,baseline_platform_revision,conflict,conflict_refs,observed_at,"
            "page_editor_id,error_category,required_action FROM notion_run_notes").fetchone()
        assert tuple(state[0:6]) == (1, PAGE, "STALE", 2, 1, 0)
        assert state[6] == 3 and state[7] == 2 and state[8] == "b" * 64
        assert state[9] == 1 and json.loads(state[10])["kind"] == "edited_in_both_places"
        assert state[11] == NOW and state[12] == "user-page-editor"
        assert state[13] == "NOTION_NOTES_OVERSIZED" and state[14]
        revisions = db.execute(
            "SELECT revision,source,complete,truncated,text,text_chars,mentions,partial_reason,platform_revision "
            "FROM notion_run_note_revisions ORDER BY revision").fetchall()
        assert [(row[0], row[1], row[2]) for row in revisions] == [
            (1, "text", 1), (2, "text", 1), (3, "diagnostic", 0)]
        assert [row[4] for row in revisions] == ["human edit one", "human edit two", "x" * 40]
        assert revisions[2][3] == 1 and revisions[2][7] == "NOTION_NOTES_OVERSIZED"
        assert all(row[8] in ("a" * 64, "b" * 64) for row in revisions)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert _tree_digest(backup_dir) == archive_digest


def test_a_staged_v9_copy_is_migrated_without_touching_the_archive(tmp_path):
    source = _make_source(tmp_path, workspace_version=9)
    adapter, backup_dir = _snapshot(tmp_path, source)
    archived = backup_dir / "workspaces" / f"{WS}.sqlite3"
    archive_bytes = archived.read_bytes()

    staged = tmp_path / "staged-copy.sqlite3"
    shutil.copyfile(archived, staged)
    adapter._migrate_staged_workspace(staged, 9)
    with closing(_connect(staged)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_note_revisions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM run_logs WHERE run_id=?", (RUN,)).fetchone()[0] == 2
    assert archived.read_bytes() == archive_bytes
