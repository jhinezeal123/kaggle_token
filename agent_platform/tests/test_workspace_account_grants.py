"""Storage-level acceptance for workspace-to-account grants (CP1: no API, no auth).

Every test drives the real SQLite adapter against a temporary catalog file; no
in-memory substitute, no live policy file, no credential, no provider call.
"""
import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.grants import WorkspaceAccountGrantStore
from agent_platform.infrastructure.persistence.session import connect
from agent_platform.ports.errors import ConflictError, NotFoundError
from agent_platform.ports.grants import WorkspaceAccountGrants

ROOT = Path(__file__).resolve().parents[2]
WS = "ws_" + "a" * 32
OTHER_WS = "ws_" + "b" * 32
UNKNOWN_WS = "ws_" + "f" * 32
ACCOUNT = "alice.txt"
OTHER_ACCOUNT = "bob.txt"
STAMP = "2026-01-01T00:00:00.000000"


def _seed_v3_catalog(path: Path) -> None:
    """A real catalog at v3 with users, two workspaces, membership and account history."""
    with closing(connect(path)) as db:
        schema.migrate_catalog(db, target_version=3)
        db.execute("INSERT INTO users(id,display_name,created_at) VALUES('owner-a','Owner A',?)", (STAMP,))
        db.execute("INSERT INTO users(id,display_name,created_at) VALUES('member-b','Member B',?)", (STAMP,))
        for workspace_id, slug, name in ((WS, "alpha", "Alpha"), (OTHER_WS, "beta", "Beta")):
            db.execute(
                "INSERT INTO workspaces(id,slug,name,created_by,description,created_at,archived,metadata,"
                "database_name,provisioning_state,schema_version) VALUES(?,?,?,'owner-a','',?,0,'{}',?,'READY',9)",
                (workspace_id, slug, name, STAMP, f"{slug}.sqlite3"),
            )
        db.execute("INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,'owner-a','owner')", (WS,))
        db.execute("INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,'member-b','member')", (WS,))
        db.execute(
            "INSERT INTO account_snapshots(account_ref,provider,state,observed_at,payload,updated_at)"
            " VALUES(?,'kaggle','ready',?,'{\"username\":\"known-user\"}',?)",
            (ACCOUNT, STAMP, STAMP),
        )
        db.execute(
            "INSERT INTO account_refresh_jobs(id,account_ref,state,lease_token,created_at,updated_at,error)"
            " VALUES('job-1',?,'done',NULL,?,?,NULL)",
            (ACCOUNT, STAMP, STAMP),
        )


def _catalog_v4(path: Path) -> WorkspaceAccountGrantStore:
    _seed_v3_catalog(path)
    with closing(connect(path)) as db:
        schema.migrate_catalog(db)
    return WorkspaceAccountGrantStore(path)


def _raw(path: Path, sql: str, parameters: tuple = ()):
    with closing(connect(path)) as db:
        return db.execute(sql, parameters).fetchall()


def test_catalog_v3_to_v4_adds_an_empty_grant_table_and_preserves_seeded_rows(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    _seed_v3_catalog(path)
    assert _raw(path, "PRAGMA user_version")[0][0] == 3
    assert _raw(path, "SELECT name FROM sqlite_master WHERE type='table' AND name='workspace_account_grants'") == []
    with closing(connect(path)) as db:
        schema.migrate_catalog(db)
    assert _raw(path, "PRAGMA user_version")[0][0] == schema.CATALOG_VERSION == 4
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0
    # Every seeded row survives the additive step unchanged.
    assert _raw(path, "SELECT count(*) FROM users")[0][0] == 2
    assert [row[0] for row in _raw(path, "SELECT id FROM workspaces ORDER BY id")] == sorted([WS, OTHER_WS])
    assert _raw(path, "SELECT count(*) FROM workspace_members")[0][0] == 2
    assert _raw(path, "SELECT state FROM account_snapshots WHERE account_ref=?", (ACCOUNT,))[0][0] == "ready"
    assert json.loads(_raw(path, "SELECT payload FROM account_snapshots WHERE account_ref=?", (ACCOUNT,))[0][0]) == {
        "username": "known-user"}
    assert _raw(path, "SELECT state FROM account_refresh_jobs WHERE id='job-1'")[0][0] == "done"
    assert _raw(path, "PRAGMA integrity_check")[0][0] == "ok"


def test_migration_and_new_workspaces_grant_nothing_by_default(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    assert store.list_grants(WS) == [] and store.list_grants(OTHER_WS) == []
    assert store.is_granted(WS, ACCOUNT) is False
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0
    # A workspace created after the migration inherits nothing, even though its
    # owner is already a member and the account snapshot exists.
    fresh = "ws_" + "c" * 32
    with closing(connect(path)) as db:
        db.execute(
            "INSERT INTO workspaces(id,slug,name,created_by,description,created_at,archived,metadata,"
            "database_name,provisioning_state,schema_version) VALUES(?,'gamma','Gamma','owner-a','',?,0,'{}','gamma.sqlite3','READY',9)",
            (fresh, STAMP),
        )
        db.execute("INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,'owner-a','owner')", (fresh,))
    assert store.list_grants(fresh) == []
    assert store.is_granted(fresh, ACCOUNT) is False
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0


@pytest.mark.parametrize("bad", ["", "   ", "*", "alice*", "alice?.txt", "*.txt", "../outside.txt", "a/b.txt",
                                 "a\\b.txt", "/absolute/alice.txt", "C:\\keys\\alice.txt", ".hidden", "..",
                                 "alice.txt ", "alice.txt\n", "x" * 129, None, 17, b"alice.txt"])
def test_non_canonical_references_are_rejected_without_writing_a_row(tmp_path, bad):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    for call in (lambda: store.grant(WS, bad, "owner-a"),
                 lambda: store.revoke(WS, bad, "owner-a"),
                 lambda: store.is_granted(WS, bad)):
        with pytest.raises(ValueError) as rejected:
            call()
        # The rejected reference itself is never echoed back into the message.
        assert not isinstance(bad, str) or not bad.strip() or bad not in str(rejected.value)
    assert store.list_grants(WS) == []
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0


def test_empty_or_control_character_actors_are_rejected_without_a_row(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    for bad in ("", "   ", "owner\na", "owner\ra", "owner\ta", "\x00", "owner\x00a", "owner\x7fa",
                "owner\x1ba", "owner\x0ba", "\x0cowner", "owner\x7f", "x" * 513, None, 5, b"owner"):
        with pytest.raises(ValueError) as rejected:
            store.grant(WS, ACCOUNT, bad)
        # Rejected identities never come back in the message, not even a prefix.
        assert not isinstance(bad, str) or not bad.strip() or bad.strip() not in str(rejected.value)
    assert store.list_grants(WS) == []
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0


def test_long_valid_canonical_actor_is_stored_with_its_metadata(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    # Whole-actor service identities are longer than a bare login; the storage
    # bound must accept them and keep the identity verbatim.
    actor = "ts-contract-" + "g" * 400
    assert len(actor) > 200
    granted = store.grant(WS, ACCOUNT, actor)
    assert granted["granted_by"] == actor and granted["state"] == "granted"
    assert _raw(path, "SELECT granted_by FROM workspace_account_grants")[0][0] == actor
    revoked = store.revoke(WS, ACCOUNT, actor)
    assert revoked["revoked_by"] == actor
    assert store.is_granted(WS, ACCOUNT) is False


def test_missing_catalog_is_refused_without_creating_file_or_parent_directories(tmp_path):
    missing = tmp_path / "not-yet-created" / "catalog.sqlite3"
    store = WorkspaceAccountGrantStore(missing)
    for call in (lambda: store.is_granted(WS, ACCOUNT), lambda: store.list_grants(WS),
                 lambda: store.grant(WS, ACCOUNT, "owner-a"), lambda: store.revoke(WS, ACCOUNT, "owner-a")):
        with pytest.raises(ConflictError) as refused:
            call()
        assert "initialize" in str(refused.value)
    # The store is not a creator: neither the file nor its parent directory appears.
    assert missing.exists() is False
    assert (tmp_path / "not-yet-created").exists() is False
    assert list(tmp_path.iterdir()) == []


def test_non_file_catalog_path_is_refused_untouched(tmp_path):
    directory = tmp_path / "catalog.sqlite3"
    directory.mkdir()
    (directory / "sentinel").write_text("untouched", encoding="utf-8")
    store = WorkspaceAccountGrantStore(directory)
    with pytest.raises(ConflictError):
        store.is_granted(WS, ACCOUNT)
    with pytest.raises(ConflictError):
        store.grant(WS, ACCOUNT, "owner-a")
    assert (directory / "sentinel").read_text(encoding="utf-8") == "untouched"
    assert sorted(item.name for item in directory.iterdir()) == ["sentinel"]


def test_grant_list_and_is_granted_carry_no_role_input(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    # Reads take only the workspace and the canonical reference: membership is
    # checked by the API before the store is consulted, never inside it.
    assert tuple(inspect.signature(WorkspaceAccountGrantStore.is_granted).parameters) == (
        "self", "workspace_id", "account_ref")
    assert tuple(inspect.signature(WorkspaceAccountGrantStore.list_grants).parameters) == (
        "self", "workspace_id")
    for name in ("authorize", "role", "permission", "can"):
        assert not hasattr(store, name)
    store.grant(WS, ACCOUNT, "owner-a")
    # The stored permission does not depend on which actor asks for it.
    assert store.is_granted(WS, ACCOUNT) is True
    assert [row["granted_by"] for row in store.list_grants(WS)] == ["owner-a"]
    store.grant(OTHER_WS, OTHER_ACCOUNT, "member-b")
    assert store.is_granted(WS, ACCOUNT) is True and store.is_granted(OTHER_WS, OTHER_ACCOUNT) is True


def test_duplicate_grant_keeps_one_row_and_stable_grant_metadata(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    first = store.grant(WS, ACCOUNT, "owner-a")
    replay = store.grant(WS, ACCOUNT, "owner-b")
    assert replay == first
    rows = _raw(path, "SELECT workspace_id,account_ref,state,granted_by,granted_at,revoked_by,revoked_at,"
                      "count(*) OVER () FROM workspace_account_grants")
    assert len(rows) == 1 and rows[0][7] == 1
    assert rows[0][3] == "owner-a" and rows[0][4] == first["granted_at"] and rows[0][5] is None and rows[0][6] is None
    assert first["state"] == "granted" and first["workspace_id"] == WS and first["account_ref"] == ACCOUNT


def test_revoke_is_idempotent_and_keeps_its_first_actor_and_time(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    granted = store.grant(WS, ACCOUNT, "owner-a")
    revoked = store.revoke(WS, ACCOUNT, "owner-a")
    replay = store.revoke(WS, ACCOUNT, "member-b")
    assert replay == revoked
    assert revoked["state"] == "revoked" and revoked["revoked_by"] == "owner-a"
    # Revocation keeps the granting metadata and never deletes the row.
    assert revoked["granted_by"] == granted["granted_by"] == "owner-a"
    assert revoked["granted_at"] == granted["granted_at"]
    assert store.is_granted(WS, ACCOUNT) is False and store.list_grants(WS) == []
    assert len(_raw(path, "SELECT 1 FROM workspace_account_grants")) == 1
    # A revocation needs an existing permission record; nothing is invented.
    with pytest.raises(NotFoundError) as missing:
        store.revoke(OTHER_WS, ACCOUNT, "owner-a")
    assert "sqlite" not in str(missing.value).lower() and "workspace_account_grants" not in str(missing.value)


def test_regrant_after_revocation_is_a_meaningful_state_change(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    first = store.grant(WS, ACCOUNT, "owner-a")
    store.revoke(WS, ACCOUNT, "owner-a")
    again = store.grant(WS, ACCOUNT, "member-b")
    # The latest permission state is retained, with its own actor and time; this
    # is deliberately not an append-only history claim.
    assert again["state"] == "granted" and again["granted_by"] == "member-b"
    assert again["granted_at"] > first["granted_at"]
    assert again["revoked_by"] is None and again["revoked_at"] is None
    assert store.is_granted(WS, ACCOUNT) is True
    assert len(_raw(path, "SELECT 1 FROM workspace_account_grants")) == 1


def test_grants_are_isolated_per_workspace(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    store.grant(WS, ACCOUNT, "owner-a")
    assert store.is_granted(OTHER_WS, ACCOUNT) is False and store.list_grants(OTHER_WS) == []
    store.grant(OTHER_WS, OTHER_ACCOUNT, "owner-a")
    store.revoke(WS, ACCOUNT, "owner-a")
    assert store.is_granted(WS, ACCOUNT) is False
    assert store.is_granted(OTHER_WS, OTHER_ACCOUNT) is True
    assert [row["account_ref"] for row in store.list_grants(OTHER_WS)] == [OTHER_ACCOUNT]
    assert len(_raw(path, "SELECT 1 FROM workspace_account_grants")) == 2


def test_unknown_workspace_reports_a_sanitized_error_and_writes_nothing(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    with pytest.raises(NotFoundError) as refused:
        store.grant(UNKNOWN_WS, ACCOUNT, "owner-a")
    message = str(refused.value)
    assert "FOREIGN KEY" not in message and "sqlite" not in message.lower()
    assert "workspace_account_grants" not in message and UNKNOWN_WS not in message
    assert _raw(path, "SELECT count(*) FROM workspace_account_grants")[0][0] == 0
    # Reads stay fail-closed for a workspace identity that does not exist.
    assert store.is_granted(UNKNOWN_WS, ACCOUNT) is False and store.list_grants(UNKNOWN_WS) == []
    # The storage backstop is a real foreign key, not only the pre-check.
    with closing(connect(path)) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO workspace_account_grants(workspace_id,account_ref,state,granted_by,granted_at)"
                   " VALUES(?,?,'granted','owner-a',?)", (UNKNOWN_WS, ACCOUNT, STAMP))


def test_state_survives_a_new_connection_and_a_new_process(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    store.grant(WS, ACCOUNT, "owner-a")
    assert WorkspaceAccountGrantStore(path).is_granted(WS, ACCOUNT) is True
    script = (
        "from agent_platform.infrastructure.persistence.grants import WorkspaceAccountGrantStore as S;"
        f"print(S({str(path)!r}).is_granted({WS!r}, {ACCOUNT!r}))"
    )
    first = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=180,
                           env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip().splitlines()[-1] == "True"
    store.revoke(WS, ACCOUNT, "owner-a")
    second = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=180,
                            env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip().splitlines()[-1] == "False"


def test_newer_catalog_schema_is_refused(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    store.grant(WS, ACCOUNT, "owner-a")
    with closing(connect(path)) as db:
        db.execute(f"PRAGMA user_version = {schema.CATALOG_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer than this app supports"):
        with closing(connect(path)) as db:
            schema.migrate_catalog(db)
    # The refusal changes nothing: no downgrade, no dropped state.
    assert _raw(path, "PRAGMA user_version")[0][0] == schema.CATALOG_VERSION + 1
    assert store.is_granted(WS, ACCOUNT) is True


def test_failed_write_rolls_back_without_a_partial_grant(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    store.grant(WS, ACCOUNT, "owner-a")
    revoked = store.revoke(WS, ACCOUNT, "owner-a")
    with closing(connect(path)) as db:
        db.execute("CREATE TRIGGER deny_regrant BEFORE UPDATE ON workspace_account_grants"
                   " BEGIN SELECT RAISE(ABORT,'denied for this test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.grant(WS, ACCOUNT, "member-b")
    rows = _raw(path, "SELECT state,granted_by,granted_at,revoked_by,revoked_at FROM workspace_account_grants")
    assert len(rows) == 1
    assert tuple(rows[0]) == (revoked["state"], revoked["granted_by"], revoked["granted_at"],
                              revoked["revoked_by"], revoked["revoked_at"])
    assert store.is_granted(WS, ACCOUNT) is False


def test_store_inherits_connection_pragmas_and_bounded_lock_wait(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    with closing(store._connect()) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert db.execute("PRAGMA user_version").fetchone()[0] == schema.CATALOG_VERSION
    assert store.busy_timeout_ms == 5000
    bounded = WorkspaceAccountGrantStore(path, busy_timeout_ms=150)
    with closing(connect(path)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            bounded.grant(WS, ACCOUNT, "owner-a")
        elapsed = time.monotonic() - start
        holder.rollback()
    assert 0.12 <= elapsed < 1.5
    assert store.is_granted(WS, ACCOUNT) is False


def test_grant_and_revoke_never_read_credentials_policy_or_provider_clients(tmp_path, monkeypatch):
    import agent_platform.infrastructure.kaggle_gate as gate_module
    import agent_platform.infrastructure.kaggle_sdk_client as sdk_module

    path = tmp_path / "catalog.sqlite3"
    store = _catalog_v4(path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    # Fixture only: the live runtime policy is never opened by this test.
    policy = runtime / "kaggle-smoke-policy.json"
    policy.write_text(json.dumps({"version": 1, "enabled": False, "account_ref": ACCOUNT}), encoding="utf-8")
    before = hashlib.sha256(policy.read_bytes()).hexdigest()

    def refuse(*args, **kwargs):
        raise AssertionError("grant storage must not read credentials or the launch policy")

    monkeypatch.setattr(gate_module.KaggleLaunchGate, "credential", refuse)
    monkeypatch.setattr(gate_module.KaggleLaunchGate, "status", refuse)
    monkeypatch.setattr(sdk_module.KaggleSdkAccountClient, "__init__", refuse)
    store.grant(WS, ACCOUNT, "owner-a")
    store.list_grants(WS)
    store.is_granted(WS, ACCOUNT)
    store.revoke(WS, ACCOUNT, "owner-a")
    assert hashlib.sha256(policy.read_bytes()).hexdigest() == before


def test_adapter_satisfies_the_narrow_port(tmp_path):
    store = _catalog_v4(tmp_path / "catalog.sqlite3")
    assert isinstance(store, WorkspaceAccountGrants)
    for method in ("grant", "revoke", "is_granted", "list_grants"):
        assert callable(getattr(store, method))
