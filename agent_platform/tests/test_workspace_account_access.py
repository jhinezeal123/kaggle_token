"""Backend wiring: production composition, scoped account API and launch authorization.

Every test runs against a real temporary catalog plus real temporary workspace
SQLite files built by the local platform. No live credentials, provider calls,
background execution or coordinator process is involved.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.main import _can_create_workspace, _is_machine_owner, create_app
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.application.account_access_service import WorkspaceAccountAccessService
from agent_platform.application.workspace_account_access import LaunchAccessPolicy
from agent_platform.ports.errors import PermissionDeniedError

PUBLIC = "https://pc.tailnet.ts.net"
OWNER, MEMBER, VIEWER, OUTSIDER = ("owner@example.com", "member@example.com",
                                   "viewer@example.com", "outsider@example.com")
ALLOWED = (OWNER, MEMBER, VIEWER)
OWNER_ID, MEMBER_ID, VIEWER_ID = (tailscale_actor_id(login) for login in (OWNER, MEMBER, VIEWER))
ACCOUNT, OTHER_ACCOUNT = "owner-kaggle-1", "unrelated-kaggle-2"


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("An access read must never refresh accounts")


def _settings(tmp_path, *, auth_mode="tailscale"):
    return Settings(catalog_path=tmp_path / "catalog.sqlite3", auth_mode=auth_mode,
                    tailscale_allowed_logins=ALLOWED, tailscale_owner_login=OWNER, public_url=PUBLIC)


@pytest.fixture
def ts(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(_settings(tmp_path))
    platform.initialize()
    platform.scheduler.stop()
    try:
        yield platform
    finally:
        platform.close()


def _cached(platform, account_ref, *, verified=True, username="owner-kaggle", alias=None, quota=None):
    """Store the canonical cached shape the production AccountService writes."""
    platform.catalog.save_local_account_snapshot({
        "account_ref": account_ref, "provider": "kaggle", "state": "ready",
        "identity_verified": verified, "credential_present": True,
        "alias": account_ref if alias is None else alias, "username": username,
        "observed_at": "2026-10-03T00:00:00+00:00",
        "quota": {"gpu": {"used_h": 1.0, "remaining_h": 2.0, "total_h": 3.0}} if quota is None else quota,
        "sessions": [{"kernel_id": 11, "session_id": 22, "version": 1, "type": "BATCH",
                      "accelerator": "CPU", "observed_state": "LISTED_ACTIVE",
                      "notebook_id": "private-notebook-of-another-workspace"}],
        "session_count": 1, "sessions_stale": False, "quota_stale": False,
    })


@pytest.fixture
def shared(tmp_path, monkeypatch):
    """Owner workspace A with member, viewer and one granted account."""
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(_settings(tmp_path))
    platform.initialize()
    platform.scheduler.stop()
    a = platform.workspaces.create(name="Shared A", slug="shared-a", actor_id=OWNER_ID)
    platform.catalog.grant(a.id, OWNER_ID, MEMBER_ID, "member")
    platform.catalog.grant(a.id, OWNER_ID, VIEWER_ID, "viewer")
    _cached(platform, ACCOUNT)
    _cached(platform, OTHER_ACCOUNT, username="unrelated-kaggle")
    try:
        yield platform, a.id
    finally:
        platform.close()


def _client(platform):
    return TestClient(create_app(platform=platform), base_url=PUBLIC, client=("127.0.0.1", 50000))


def _login(platform, login):
    return {"tailscale-user-login": login}


def _grant_rows(platform):
    with sqlite3.connect(platform.settings.catalog_path) as connection:
        return connection.execute(
            "SELECT workspace_id, account_ref, state FROM workspace_account_grants ORDER BY account_ref"
        ).fetchall()


def _counts(platform, workspace_id, tables=("runs", "jobs", "events", "comments")):
    with sqlite3.connect(platform.catalog.workspace_path(workspace_id)) as connection:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {name: connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in tables if name in present}


# --- production composition ------------------------------------------------------------

def test_tailscale_composition_owns_the_policy_and_injects_every_workspace(shared):
    platform, workspace_id = shared
    assert isinstance(platform.launch_access, LaunchAccessPolicy)
    assert platform.coordinator_actor_id == OWNER_ID
    runtime = platform.workspace(workspace_id)
    assert runtime.runs._launch_access is platform.launch_access
    assert runtime.execution.launch_access is platform.launch_access


def test_local_mode_keeps_the_released_no_checker_seam(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3", auth_mode="local"))
    platform.initialize()
    platform.scheduler.stop()
    try:
        assert platform.launch_access is None
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=platform.settings.local_user)
        runtime = platform.workspace(workspace.id)
        assert runtime.runs._launch_access is None and runtime.execution.launch_access is None
    finally:
        platform.close()


# --- scoped read ----------------------------------------------------------------------

def test_scoped_read_returns_only_granted_accounts_and_server_capabilities(shared):
    platform, workspace_id = shared
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    with _client(platform) as client:
        response = client.get(f"/v1/workspaces/{workspace_id}/accounts", headers=_login(platform, MEMBER))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["role"] == "member" and body["workspace_id"] == workspace_id
        assert [row["account_ref"] for row in body["accounts"]] == [ACCOUNT]
        assert body["capabilities"]["can_admin_accounts"] is False
        # Authorization is true for a writer in a workspace that holds grants, even though the
        # per-account operational readiness below stays false: no local policy is configured here.
        assert body["capabilities"]["can_launch_kaggle"] is True
        assert body["capabilities"]["can_run_local"] is False
        assert body["capabilities"]["can_edit_workload"] is False
        assert body["capabilities"]["can_use_local_agent"] is False
        assert body["capabilities"]["can_cancel_own_run"] is True
        assert set(body["capabilities"]) >= {"can_admin_accounts", "can_run_local", "can_create_workspace",
                                            "can_launch_kaggle", "can_edit_workload"}
        row = body["accounts"][0]
        assert row["identity_verified"] is True and row["launch_ready"] is False
        assert row["unavailable_reason"] == "Local launch policy is not ready for this account"
        assert row["capabilities"] == []
        assert row["quota"] == {"gpu": {"used_h": 1.0, "remaining_h": 2.0, "total_h": 3.0}}
        assert "used" not in row["quota"]["gpu"]      # legacy unit-less counters are never emitted
        assert row["quota_stale"] is False and row["sessions_stale"] is False
        assert row["active_sessions"] == 1
        raw = response.text
        for forbidden in (OTHER_ACCOUNT, "credential_present", "discovery_error", "private-notebook",
                          "kgat_", "unrelated-kaggle", "credential_path"):
            assert forbidden not in raw
        viewer = client.get(f"/v1/workspaces/{workspace_id}/accounts", headers=_login(platform, VIEWER))
        assert viewer.status_code == 200 and viewer.json()["role"] == "viewer"
        outsider = client.get(f"/v1/workspaces/{workspace_id}/accounts", headers=_login(platform, OUTSIDER))
        assert outsider.status_code in {403, 404}


def test_unverified_cache_is_reported_unavailable_without_inventing_readiness(shared):
    platform, workspace_id = shared
    _cached(platform, ACCOUNT, verified=False)
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    row = platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)["accounts"][0]
    assert row["identity_verified"] is False and row["launch_ready"] is False
    assert row["state"] == "unavailable" and row["unavailable_reason"] and row["capabilities"] == []


# --- administration order and idempotency ---------------------------------------------

def test_administration_requires_both_owners_before_any_snapshot_lookup(shared, monkeypatch):
    platform, workspace_id = shared
    reads = []
    original = platform.catalog.account_snapshots
    monkeypatch.setattr(platform.catalog, "account_snapshots",
                        lambda: (reads.append("snapshot"), original())[1])
    with _client(platform) as client:
        member = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/grant",
                             headers=_login(platform, MEMBER))
        assert member.status_code == 403
        outsider = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/grant",
                               headers=_login(platform, OUTSIDER))
        assert outsider.status_code in {403, 404}
    assert reads == [] and _grant_rows(platform) == []
    with pytest.raises(PermissionDeniedError):
        platform.workspace_accounts.grant(workspace_id, MEMBER_ID, ACCOUNT)
    assert reads == []


def test_grant_and_revoke_are_idempotent_and_never_touch_runs_or_policy(shared, monkeypatch):
    platform, workspace_id = shared
    def _forbidden(account_ref):
        raise AssertionError("Grant and revoke must not read the provider launch policy")
    monkeypatch.setattr(platform.kaggle_gate, "status", _forbidden)
    before = _counts(platform, workspace_id)
    with _client(platform) as client:
        first = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/grant", headers=_login(platform, OWNER))
        assert first.status_code == 201, first.text
        second = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/grant", headers=_login(platform, OWNER))
        assert second.status_code == 201 and second.json()["state"] == "granted"
        assert first.json()["granted_at"] == second.json()["granted_at"]
        assert _grant_rows(platform) == [(workspace_id, ACCOUNT, "granted")]
        unknown = client.post(f"/v1/workspaces/{workspace_id}/accounts/unknown-account/grant",
                              headers=_login(platform, OWNER))
        assert unknown.status_code == 404, unknown.text
        assert _grant_rows(platform) == [(workspace_id, ACCOUNT, "granted")]
        revoked = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/revoke", headers=_login(platform, OWNER))
        assert revoked.status_code == 200 and revoked.json()["state"] == "revoked"
        again = client.post(f"/v1/workspaces/{workspace_id}/accounts/{ACCOUNT}/revoke", headers=_login(platform, OWNER))
        assert again.status_code == 200 and again.json()["state"] == "revoked"
        assert _grant_rows(platform) == [(workspace_id, ACCOUNT, "revoked")]
        assert client.get(f"/v1/workspaces/{workspace_id}/accounts", headers=_login(platform, MEMBER)).json()["accounts"] == []
    assert _counts(platform, workspace_id) == before


def test_global_admin_endpoints_stay_machine_owner_only(shared):
    platform, workspace_id = shared
    with _client(platform) as client:
        assert client.get("/v1/accounts", headers=_login(platform, MEMBER)).status_code == 403
        assert client.get("/v1/accounts", headers=_login(platform, OWNER)).status_code == 200


def test_service_rejects_a_missing_coordinator_or_store(tmp_path):
    with pytest.raises(ValueError):
        WorkspaceAccountAccessService(None, lambda *a: "owner", lambda: [], coordinator_actor_id="x")
    with pytest.raises(ValueError):
        WorkspaceAccountAccessService(object(), lambda *a: "owner", lambda: [], coordinator_actor_id="  ")


class _MemoryGrants:
    def __init__(self):
        self.rows = {}

    def grant(self, workspace_id, account_ref, actor_id):
        row = self.rows.setdefault((workspace_id, account_ref), {
            "account_ref": account_ref, "state": "granted", "granted_by": actor_id,
            "granted_at": "2026-10-03T00:00:00+00:00"})
        row["state"] = "granted"
        return row

    def revoke(self, workspace_id, account_ref, actor_id):
        row = self.rows[(workspace_id, account_ref)]
        row.update(state="revoked", revoked_by=actor_id, revoked_at="2026-10-03T00:00:01+00:00")
        return row

    def is_granted(self, workspace_id, account_ref):
        row = self.rows.get((workspace_id, account_ref))
        return bool(row and row["state"] == "granted")

    def list_grants(self, workspace_id):
        return [{**row, "account_ref": ref} for (workspace, ref), row in sorted(self.rows.items())
                if workspace == workspace_id and row["state"] == "granted"]


def test_launch_readiness_follows_the_injected_local_policy_without_extra_reads():
    grants = _MemoryGrants()
    reads = []
    service = WorkspaceAccountAccessService(
        grants, lambda workspace_id, actor_id: "owner",
        lambda: [{"account_ref": ACCOUNT, "provider": "kaggle", "identity_verified": True,
                  "username": "owner-kaggle"}],
        coordinator_actor_id="coordinator",
        launch_readiness=lambda account_ref: (reads.append(account_ref), True)[1])
    granted = service.grant("w1", "coordinator", ACCOUNT)
    assert reads == [] and granted["state"] == "granted" and granted["account"]["launch_ready"] is False
    body = service.workspace_accounts("w1", "coordinator")
    assert reads == [ACCOUNT]
    assert body["accounts"][0]["launch_ready"] is True
    assert body["accounts"][0]["capabilities"] == ["launch.kaggle"]
    assert body["capabilities"]["can_launch_kaggle"] is True and body["capabilities"]["can_admin_accounts"] is True
    assert service.revoke("w1", "coordinator", ACCOUNT)["state"] == "revoked"
    assert service.workspace_accounts("w1", "coordinator")["accounts"] == []


# --- HTTP launch authorization, replay and side effects --------------------------------

KAGGLE_PROBE_BODY = {"provider": "kaggle", "account_ref": ACCOUNT, "notes": ""}


def _owner_experiment(platform, workspace_id):
    """A reviewed coordinator-configured experiment any granted member may run.

    The workspace evaluation block and experiment config are exactly the reviewed
    built-in synthetic CPU runtime probe, so a first Kaggle launch stays the pinned
    20-step, seed-17 probe and dispatch stays stopped.
    """
    evaluation = {"schema": "synthetic_mse", "version": "1", "metric": "mse", "direction": "minimize",
                  "dataset": "synthetic", "split": "held-out", "scope": "one point", "seed": 17,
                  "synthetic_data_policy": "synthetic only"}
    with _client(platform) as client:
        configured = client.put(f"/v1/workspaces/{workspace_id}/config", headers=_login(platform, OWNER),
                                json={"baseline": {}, "data": {}, "evaluation": evaluation})
        assert configured.status_code == 200, configured.text
        response = client.post(f"/v1/workspaces/{workspace_id}/experiments", headers=_login(platform, OWNER),
                               json={"name": "Shared probe", "objective": "member runs the reviewed owner experiment",
                                     "code_ref": "built-in",
                                     "config": {"recipe": "training.linear_synthetic",
                                                "run_config": {"steps": 20, "seed": 17}, "preflight": True}})
        assert response.status_code == 201, response.text
        return response.json()["id"]


def _ready_gate(platform, monkeypatch):
    """Local launch policy fixture: a ready pinned runtime, never a provider call."""
    reads = []
    def _status(account_ref):
        reads.append(account_ref)
        return {"ready": True, "account_ref": account_ref, "target_python": "discover",
                "max_runtime_seconds": 1800, "reason": "local policy fixture"}
    monkeypatch.setattr(platform.kaggle_gate, "status", _status)
    return reads


def test_granted_member_launches_kaggle_and_replays_after_revocation(shared, monkeypatch):
    platform, workspace_id = shared
    experiment_id = _owner_experiment(platform, workspace_id)
    reads = _ready_gate(platform, monkeypatch)
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    url = f"/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs"
    headers = {**_login(platform, MEMBER), "idempotency-key": "replay-after-revoke-1"}
    with _client(platform) as client:
        first = client.post(url, headers=headers, json=KAGGLE_PROBE_BODY)
        assert first.status_code == 202, first.text
        run = first.json()
        assert run["provider"] == "kaggle" and run["account_ref"] == ACCOUNT
        assert run["status"] in {"QUEUED", "STARTING"} and run["requested_by"] == MEMBER_ID
        assert reads == [ACCOUNT], "one policy read for the real launch"
        counts = _counts(platform, workspace_id)
        assert counts["runs"] == 1 and counts["jobs"] == 1
        assert platform.scheduler.health_snapshot() is not None  # stopped scheduler: nothing was dispatched

        platform.workspace_accounts.revoke(workspace_id, OWNER_ID, ACCOUNT)
        reads.clear()
        replay = client.post(url, headers=headers, json=KAGGLE_PROBE_BODY)
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == run["id"]
        assert reads == [], "a replay must not read the provider launch policy"
        assert _counts(platform, workspace_id) == counts, "a replay must not add a run, job or event"

        mismatch = client.post(url, headers={**_login(platform, MEMBER), "idempotency-key": "replay-after-revoke-1"},
                               json={**KAGGLE_PROBE_BODY, "steps": 21})
        assert mismatch.status_code == 409, mismatch.text
        assert _counts(platform, workspace_id) == counts
        fresh = client.post(url, headers={**_login(platform, MEMBER), "idempotency-key": "fresh-key-after-revoke"},
                            json=KAGGLE_PROBE_BODY)
        assert fresh.status_code == 403, fresh.text
        assert _counts(platform, workspace_id) == counts


def test_denied_launch_reads_no_policy_or_snapshot_and_writes_nothing(shared, monkeypatch):
    platform, workspace_id = shared
    experiment_id = _owner_experiment(platform, workspace_id)
    def _forbidden(account_ref):
        raise AssertionError("A denied launch reached the provider launch policy")
    monkeypatch.setattr(platform.kaggle_gate, "status", _forbidden)
    snapshot_reads = []
    original = platform.catalog.account_snapshots
    monkeypatch.setattr(platform.catalog, "account_snapshots",
                        lambda: (snapshot_reads.append("read"), original())[1])
    url = f"/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs"
    with _client(platform) as client:
        before = _counts(platform, workspace_id)
        denied = client.post(url, headers=_login(platform, MEMBER), json=KAGGLE_PROBE_BODY)
        assert denied.status_code == 403, denied.text
        viewer = client.post(url, headers=_login(platform, VIEWER), json=KAGGLE_PROBE_BODY)
        assert viewer.status_code == 403, viewer.text
        outsider = client.post(url, headers=_login(platform, OUTSIDER), json=KAGGLE_PROBE_BODY)
        assert outsider.status_code in {403, 404}
        local_member = client.post(url, headers=_login(platform, MEMBER),
                                   json={"provider": "local", "notes": "member local"})
        assert local_member.status_code == 403, local_member.text
        unknown = client.post(url, headers=_login(platform, MEMBER),
                              json={"provider": "colab", "account_ref": ACCOUNT})
        assert unknown.status_code == 422, unknown.text
        assert client.get(f"/v1/workspaces/{workspace_id}/accounts", headers=_login(platform, MEMBER)).status_code == 200
    assert snapshot_reads == []
    assert _counts(platform, workspace_id) == before
    assert platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)["accounts"] == []


def test_cross_workspace_idempotency_key_never_leaks_the_other_workspace(shared, monkeypatch):
    platform, workspace_id = shared
    experiment_id = _owner_experiment(platform, workspace_id)
    _ready_gate(platform, monkeypatch)
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    other = platform.workspaces.create(name="Other A", slug="other-a", actor_id=OWNER_ID)
    url = f"/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs"
    headers = {**_login(platform, MEMBER), "idempotency-key": "shared-key-1"}
    with _client(platform) as client:
        first = client.post(url, headers=headers, json=KAGGLE_PROBE_BODY)
        assert first.status_code == 202
        cross = client.post(f"/v1/workspaces/{other.id}/experiments/{experiment_id}/runs",
                            headers={**_login(platform, MEMBER), "idempotency-key": "shared-key-1"},
                            json=KAGGLE_PROBE_BODY)
        assert cross.status_code in {403, 404}, cross.text
        assert first.json()["id"] not in cross.text


# --- the real CLI against a disposable API process and real temporary SQLite ----------

def test_actual_cli_scoped_account_flow_through_a_disposable_api(tmp_path):
    """The CLI process calls the workspace API; the API reads and writes real SQLite.

    Identity in local mode is derived by the API from the loopback request itself, so
    this test never forges a user identity header, session cookie or CSRF token.
    """
    import os
    import signal
    import socket
    import subprocess
    import sys
    import time

    import httpx

    from agent_platform.infrastructure.persistence.catalog import Catalog

    project = Path(__file__).resolve().parents[2]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    catalog_path = tmp_path / "catalog.sqlite3"
    env = {**os.environ, "AGENT_CATALOG_PATH": str(catalog_path), "AGENT_AUTH_MODE": "local",
           "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin}
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                                "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                               cwd=project, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "agent_platform.apps.cli", "--project", str(project),
                               "--api", origin, *args], cwd=project, env=env,
                              capture_output=True, text=True, timeout=120)

    try:
        deadline = time.monotonic() + 60
        healthy = False
        while time.monotonic() < deadline and not healthy:
            if process.poll() is not None:
                raise RuntimeError("API process exited during startup")
            try:
                healthy = httpx.get(origin + "/health", timeout=0.5).status_code == 200
            except httpx.HTTPError:
                time.sleep(0.05)
        assert healthy, "The disposable API process never became healthy"

        catalog = Catalog(catalog_path)
        catalog.save_local_account_snapshot({
            "account_ref": ACCOUNT, "provider": "kaggle", "state": "ready", "identity_verified": True,
            "credential_present": True, "alias": ACCOUNT, "username": "owner-kaggle"})

        created = cli("--json", "workspace", "create", "Disposable", "disposable")
        assert created.returncode == 0, created.stderr
        workspace_id = json.loads(created.stdout)["id"]

        empty = cli("--json", "--workspace", workspace_id, "accounts", "workspace")
        assert empty.returncode == 0, empty.stderr
        assert json.loads(empty.stdout)["accounts"] == []

        granted = cli("--json", "--workspace", workspace_id, "accounts", "grant", ACCOUNT)
        assert granted.returncode == 0, granted.stderr
        assert json.loads(granted.stdout)["state"] == "granted"
        with sqlite3.connect(catalog_path) as connection:
            assert connection.execute(
                "SELECT workspace_id, account_ref, state FROM workspace_account_grants").fetchall() == [
                    (workspace_id, ACCOUNT, "granted")]

        listed = cli("--json", "--workspace", workspace_id, "accounts", "workspace")
        assert listed.returncode == 0, listed.stderr
        body = json.loads(listed.stdout)
        assert [row["account_ref"] for row in body["accounts"]] == [ACCOUNT]
        assert body["capabilities"]["can_admin_accounts"] is True
        assert body["accounts"][0]["identity_verified"] is True

        revoked = cli("--json", "--workspace", workspace_id, "accounts", "revoke", ACCOUNT)
        assert revoked.returncode == 0, revoked.stderr
        assert json.loads(revoked.stdout)["state"] == "revoked"
        with sqlite3.connect(catalog_path) as connection:
            assert connection.execute("SELECT state FROM workspace_account_grants").fetchall() == [("revoked",)]
        after = cli("--json", "--workspace", workspace_id, "accounts", "workspace")
        assert json.loads(after.stdout)["accounts"] == []

        unreachable = cli("--json", "--workspace", workspace_id, "accounts", "grant", "unknown-account")
        assert unreachable.returncode != 0 and ACCOUNT not in unreachable.stdout
        global_list = cli("--json", "accounts", "list")
        assert global_list.returncode == 0 and ACCOUNT in global_list.stdout
    finally:
        if process.poll() is None:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


# --- server capabilities are authorization, readiness is per account -------------------

def _ready_gate_false(platform, monkeypatch):
    monkeypatch.setattr(platform.kaggle_gate, "status",
                        lambda account_ref: {"ready": False, "account_ref": account_ref,
                                             "reason": "fixture policy is not ready"})


def test_capabilities_are_authorization_and_match_the_real_api_guards(shared, monkeypatch):
    platform, workspace_id = shared
    experiment_id = _owner_experiment(platform, workspace_id)
    reads = _ready_gate(platform, monkeypatch)

    member_caps = platform.workspace_accounts.capabilities(workspace_id, MEMBER_ID)
    assert member_caps == {"can_admin_accounts": False, "can_admin_integrations": False,
                           "can_run_local": False, "can_use_local_agent": False,
                           "can_create_workspace": False, "can_launch_kaggle": False,
                           "can_edit_workload": False, "can_cancel_own_run": True}

    # The coordinator joining someone else's space as a member keeps machine powers, not admin.
    member_owned = platform.workspaces.create(name="Member owned", slug="member-owned", actor_id=MEMBER_ID)
    platform.catalog.grant(member_owned.id, MEMBER_ID, OWNER_ID, "member")
    coordinator_as_member = platform.workspace_accounts.capabilities(member_owned.id, OWNER_ID)
    assert coordinator_as_member["can_launch_kaggle"] is True
    assert coordinator_as_member["can_run_local"] is True and coordinator_as_member["can_use_local_agent"] is True
    assert coordinator_as_member["can_edit_workload"] is True
    assert coordinator_as_member["can_create_workspace"] is True
    assert coordinator_as_member["can_admin_accounts"] is False
    assert coordinator_as_member["can_admin_integrations"] is False

    # The coordinator joining as a viewer is read-only, but the global route stays open to them.
    viewer_space = platform.workspaces.create(name="Member viewer", slug="member-viewer", actor_id=MEMBER_ID)
    platform.catalog.grant(viewer_space.id, MEMBER_ID, OWNER_ID, "viewer")
    coordinator_as_viewer = platform.workspace_accounts.capabilities(viewer_space.id, OWNER_ID)
    assert coordinator_as_viewer["can_launch_kaggle"] is False
    assert coordinator_as_viewer["can_run_local"] is False and coordinator_as_viewer["can_edit_workload"] is False
    assert coordinator_as_viewer["can_cancel_own_run"] is False
    assert coordinator_as_viewer["can_admin_accounts"] is False
    assert coordinator_as_viewer["can_create_workspace"] is True

    # A workspace owner who is not the coordinator owns their space but has no machine powers.
    owner_not_coordinator = platform.workspace_accounts.capabilities(member_owned.id, MEMBER_ID)
    assert owner_not_coordinator == {"can_admin_accounts": False, "can_admin_integrations": False,
                                     "can_run_local": False, "can_use_local_agent": False,
                                     "can_create_workspace": False, "can_launch_kaggle": False,
                                     "can_edit_workload": False, "can_cancel_own_run": True}

    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    url = f"/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs"
    with _client(platform) as client:
        before = _counts(platform, workspace_id)
        member_launch = client.post(url, headers=_login(platform, MEMBER), json=KAGGLE_PROBE_BODY)
        assert member_launch.status_code == 202, member_launch.text
        after_member = _counts(platform, workspace_id)
        assert after_member["runs"] == before["runs"] + 1
        viewer_caps = client.get(f"/v1/workspaces/{workspace_id}/accounts",
                                 headers=_login(platform, VIEWER)).json()["capabilities"]
        assert viewer_caps["can_launch_kaggle"] is False and viewer_caps["can_cancel_own_run"] is False
        viewer_launch = client.post(url, headers=_login(platform, VIEWER), json=KAGGLE_PROBE_BODY)
        assert viewer_launch.status_code == 403, viewer_launch.text
        assert _counts(platform, workspace_id) == after_member
        member_cancel = client.post(f"/v1/workspaces/{workspace_id}/runs/{member_launch.json()['id']}/cancel",
                                    headers=_login(platform, VIEWER))
        assert member_cancel.status_code == 403, member_cancel.text
        assert _counts(platform, workspace_id) == after_member

    # Authorization stays true while per-account readiness turns false.
    _ready_gate_false(platform, monkeypatch)
    body = platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)
    assert body["capabilities"]["can_launch_kaggle"] is True
    assert body["accounts"][0]["launch_ready"] is False
    assert body["accounts"][0]["capabilities"] == []
    viewer_body = platform.workspace_accounts.workspace_accounts(workspace_id, VIEWER_ID)
    assert viewer_body["capabilities"]["can_launch_kaggle"] is False
    viewer_row = viewer_body["accounts"][0]
    assert viewer_row["state"] == "ready"                       # cached metadata stays readable
    assert viewer_row["launch_ready"] is False and viewer_row["capabilities"] == []
    assert viewer_row["unavailable_reason"] == "Viewer access is read-only"
    assert reads, "the real launch read the local policy at least once"


def test_projection_reports_only_canonical_hours_and_labels_unknown_units(shared):
    platform, workspace_id = shared
    _cached(platform, "quota-canonical-1",
            quota={"gpu": {"used_h": 1.5, "remaining_h": 2.5, "total_h": 4.0},
                   "tpu": {"used": 1, "remaining": 2, "total": 3}})
    _cached(platform, "quota-inconsistent-2",
            quota={"gpu": {"used_h": 1.0, "remaining_h": 9.0, "total_h": 2.0}})
    first = platform.workspace_accounts.grant(workspace_id, OWNER_ID, "quota-canonical-1")
    assert first["account"]["quota"] == {"gpu": {"used_h": 1.5, "remaining_h": 2.5, "total_h": 4.0},
                                         "tpu": {"available": False, "unit": "unknown"}}
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, "quota-inconsistent-2")
    rows = {row["account_ref"]: row
            for row in platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)["accounts"]}
    assert rows["quota-inconsistent-2"]["quota"] == {
        "gpu": {"available": False, "unit": "hours", "reason": "The cached quota snapshot is inconsistent"}}
    raw = json.dumps(rows, allow_nan=False)
    assert '"used"' not in raw and '"remaining"' not in raw and '"total"' not in raw
    assert "cpu" not in raw and "notebook_id" not in raw


def test_malformed_quota_numbers_are_dropped_without_guessing_units():
    snapshots = [{"account_ref": ACCOUNT, "provider": "kaggle", "identity_verified": True,
                  "username": "owner-kaggle",
                  "quota": {"gpu": {"used_h": float("nan"), "remaining_h": 1.0, "total_h": 1.0},
                            "tpu": {"used_h": float("inf"), "remaining_h": 0.0, "total_h": 1.0},
                            "cpu": {"used_h": True, "remaining_h": 1.0, "total_h": 2.0}}}]

    class _Grants:
        def grant(self, *args):
            return {}

        def revoke(self, *args):
            return {}

        def is_granted(self, *args):
            return True

        def list_grants(self, workspace_id):
            return [{"account_ref": ACCOUNT, "state": "granted", "granted_by": "coordinator"}]

    service = WorkspaceAccountAccessService(_Grants(), lambda workspace_id, actor_id: "member",
                                            lambda: snapshots, coordinator_actor_id="coordinator",
                                            launch_readiness=lambda account_ref: True)
    row = service.workspace_accounts("ws-1", "member-1")["accounts"][0]
    assert row["quota"] == {"gpu": {"available": False, "unit": "unknown"},
                            "tpu": {"available": False, "unit": "unknown"}}
    raw = json.dumps(row, allow_nan=False)
    assert "nan" not in raw.lower() and "cpu" not in raw
    assert row["launch_ready"] is True


def test_reads_are_bounded_and_ungranted_accounts_never_reach_the_policy():
    calls = {"grants": 0, "snapshots": 0, "policy": []}
    granted = [{"account_ref": f"granted-{index}", "state": "granted", "granted_by": "coordinator"}
               for index in range(3)]

    class _Grants:
        def grant(self, *args):
            return granted[0]

        def revoke(self, *args):
            return granted[0]

        def is_granted(self, workspace_id, account_ref):
            return any(row["account_ref"] == account_ref for row in granted)

        def list_grants(self, workspace_id):
            calls["grants"] += 1
            return [dict(row) for row in granted]

    snapshots = [{"account_ref": row["account_ref"], "provider": "kaggle", "identity_verified": True,
                  "username": f"user{index}"} for index, row in enumerate(granted)]
    snapshots += [{"account_ref": f"ungranted-{index}", "provider": "kaggle",
                   "identity_verified": True, "username": f"other{index}"} for index in range(2)]

    def _snapshots():
        calls["snapshots"] += 1
        return list(snapshots)

    service = WorkspaceAccountAccessService(
        _Grants(), lambda workspace_id, actor_id: "member", _snapshots,
        coordinator_actor_id="coordinator",
        launch_readiness=lambda account_ref: (calls["policy"].append(account_ref), True)[1])
    body = service.workspace_accounts("ws-1", "member-1")
    assert calls == {"grants": 1, "snapshots": 1, "policy": ["granted-0", "granted-1", "granted-2"]}
    assert {row["account_ref"] for row in body["accounts"]} == {f"granted-{index}" for index in range(3)}
    assert all(row["launch_ready"] is True for row in body["accounts"])
    caps = service.capabilities("ws-1", "member-1")
    assert caps["can_launch_kaggle"] is True
    assert calls["grants"] == 2 and calls["snapshots"] == 1
    assert calls["policy"] == ["granted-0", "granted-1", "granted-2"]


def test_projection_rejects_raw_control_text_and_malformed_identity(shared, monkeypatch):
    platform, workspace_id = shared
    _ready_gate(platform, monkeypatch)
    _cached(platform, "malformed-identity-1", username="bad name!", alias="ok-alias\x00hidden")
    row = platform.workspace_accounts.grant(workspace_id, OWNER_ID, "malformed-identity-1")["account"]
    assert row["username"] is None and row["alias"] is None
    body = platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)
    assert body["accounts"][0]["launch_ready"] is False
    assert body["accounts"][0]["capabilities"] == []
    assert body["accounts"][0]["unavailable_reason"] == "The cached account identity has no canonical username"
    _ready_gate_false(platform, monkeypatch)
    body = platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)
    assert body["accounts"][0]["launch_ready"] is False


def test_me_exposes_server_derived_global_capabilities_for_every_mode(shared):
    platform, workspace_id = shared
    with _client(platform) as client:
        me = client.get("/v1/me", headers=_login(platform, MEMBER)).json()
        # Shared mode: an allowlisted member is neither the global account admin nor a provisioner,
        # even though they may own a workspace that the coordinator granted them.
        assert me["capabilities"] == {"can_admin_accounts": False, "can_create_workspace": False}
        owner_me = client.get("/v1/me", headers=_login(platform, OWNER)).json()
        assert owner_me["capabilities"] == {"can_admin_accounts": True, "can_create_workspace": True}


def test_me_global_capabilities_follow_the_configured_identity_in_every_mode():
    cases = [
        ({"auth_mode": "local", "local_user": "local-owner"},
         {"local-owner": (True, True), "someone-else": (False, True)}),
        ({"auth_mode": "tailscale", "tailscale_owner_login": "owner@example.com"},
         {"tailscale:owner@example.com": (True, True),
          "tailscale:member@example.com": (False, False)}),
        ({"auth_mode": "github", "local_user": "local-owner"},
         {"github:12345": (False, True)}),
    ]
    for raw, expected in cases:
        settings = SimpleNamespace(auth_mode=raw["auth_mode"],
                                   local_user=raw.get("local_user"),
                                   tailscale_owner_login=raw.get("tailscale_owner_login"))
        for actor_id, caps in expected.items():
            assert (_is_machine_owner(settings, actor_id),
                    _can_create_workspace(settings, actor_id)) == caps, (raw["auth_mode"], actor_id)


def test_projection_drops_credential_shaped_metadata_before_it_reaches_a_member(shared):
    platform, workspace_id = shared
    _cached(platform, "credential-shaped-1", username="Bearer kgat_secret_value",
            alias="token=kgat_0123456789abcdef")
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, "credential-shaped-1")
    body = platform.workspace_accounts.workspace_accounts(workspace_id, MEMBER_ID)
    row = body["accounts"][0]
    assert row["alias"] is None and row["username"] is None
    raw = json.dumps(body, allow_nan=False)
    assert "KGAT_" not in raw.upper() and "Bearer" not in raw and "token=" not in raw and "cookie=" not in raw
    assert row["launch_ready"] is False
    assert row["unavailable_reason"] == "The cached account identity has no canonical username"


def test_readiness_fails_closed_without_an_injected_policy():
    class _Grants:
        def __init__(self):
            self.rows = {"ws-1": [{"account_ref": ACCOUNT, "state": "granted", "granted_by": "coordinator"}]}

        def grant(self, *args):
            return self.rows["ws-1"][0]

        def revoke(self, *args):
            return self.rows["ws-1"][0]

        def is_granted(self, workspace_id, account_ref):
            return True

        def list_grants(self, workspace_id):
            return [dict(row) for row in self.rows["ws-1"]]

    service = WorkspaceAccountAccessService(
        _Grants(), lambda workspace_id, actor_id: "owner",
        lambda: [{"account_ref": ACCOUNT, "provider": "kaggle", "identity_verified": True,
                  "username": "owner-kaggle"}],
        coordinator_actor_id="coordinator")
    row = service.workspace_accounts("ws-1", "coordinator")["accounts"][0]
    assert row["state"] == "ready" and row["launch_ready"] is False and row["capabilities"] == []
    assert row["unavailable_reason"] == "Local launch readiness is not configured for this account"


def test_replay_survives_an_appended_note_and_null_overrides(shared, monkeypatch):
    platform, workspace_id = shared
    experiment_id = _owner_experiment(platform, workspace_id)
    reads = _ready_gate(platform, monkeypatch)
    platform.workspace_accounts.grant(workspace_id, OWNER_ID, ACCOUNT)
    url = f"/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs"
    headers = {**_login(platform, MEMBER), "idempotency-key": "note-replay-1"}
    with _client(platform) as client:
        first = client.post(url, headers=headers, json=KAGGLE_PROBE_BODY)
        assert first.status_code == 202, first.text
        run = first.json()
        note = client.post(f"/v1/workspaces/{workspace_id}/runs/{run['id']}/notes",
                           headers=_login(platform, MEMBER), json={"body": "member appended a note"})
        assert note.status_code == 204, note.text
        counts = _counts(platform, workspace_id)
        reads.clear()
        replay = client.post(url, headers=headers, json=KAGGLE_PROBE_BODY)
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == run["id"] and reads == []
        assert _counts(platform, workspace_id) == counts
        nullable = client.post(url, headers=headers,
                               json={**KAGGLE_PROBE_BODY, "steps": None, "seed": None, "task_subtype": None})
        assert nullable.status_code == 202, nullable.text
        assert nullable.json()["id"] == run["id"] and reads == []
        assert _counts(platform, workspace_id) == counts
        changed = client.post(url, headers=headers, json={**KAGGLE_PROBE_BODY, "notes": "different intent"})
        assert changed.status_code == 409, changed.text
        assert _counts(platform, workspace_id) == counts


