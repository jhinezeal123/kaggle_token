"""Phase 2c cases: the member-local request path, its permissions and its real startup recovery.

Every case drives the real application: `Platform` builds a real temporary catalog and real
temporary workspace databases, `create_app` serves the real router, `auth.actor` performs the real
local/Tailscale checks, and member stage jobs are claimed and completed through the real HTTP routes
with real leases. Fixture text only: no vendor, agent CLI, provider or network call is reached.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import MEMBER_PRESENCE_TTL_SECONDS, Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.ports.member_jobs import MEMBER_LOCAL_PROFILE, MEMBER_WORKER_HINT

LOCAL = "local-user"
TAILNET = "https://pc.tailnet.ts.net"
TS_OWNER, TS_MEMBER, TS_MEMBER2, TS_VIEWER = ("owner@example.com", "member@example.com",
                                              "member2@example.com", "viewer@example.com")
TS_OWNER_ID, TS_MEMBER_ID = tailscale_actor_id(TS_OWNER), tailscale_actor_id(TS_MEMBER)
TS_MEMBER2_ID, TS_VIEWER_ID = tailscale_actor_id(TS_MEMBER2), tailscale_actor_id(TS_VIEWER)
WORKLOAD = ("def preflight(context):\n    return {}\n\n\ndef run(context):\n"
            "    return {'measurements': {}}\n")
# One fully pinned member request: every admission input is present, so the only thing that can
# still be missing is the member worker itself.
PINNED = {"text": "fix the fixture workload", "task_kind": "TRAINING",
          "agent_profile": MEMBER_LOCAL_PROFILE, "budget": {"max_minutes": 2, "max_repair_attempts": 0},
          "autonomy": "propose_only", "baseline_id": "base-v1",
          "data_spec": {"dataset_id": "fixture", "sha256": "01" * 32},
          "evaluation": {"metric": "auc", "direction": "maximize", "scope": "fold-1"}}
JOB_STATES = "SELECT role,actor_id,state FROM member_stage_jobs ORDER BY rowid"
MEMBER_EVENTS = "SELECT event_type FROM events WHERE aggregate_type='member_stage_job' ORDER BY sequence"


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("a member-local request must never refresh accounts")


def _platform(tmp_path, monkeypatch, **overrides):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3", **overrides))
    platform.initialize()
    platform.scheduler.stop()
    return platform


def _client(platform, *, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)):
    return TestClient(create_app(platform=platform), base_url=base_url, client=client)


def _requests(workspace_id):
    return f"/v1/workspaces/{workspace_id}/requests"


def _claim(workspace_id):
    return f"/v1/workspaces/{workspace_id}/member-jobs/claim"


def _result(workspace_id, job_id):
    return f"/v1/workspaces/{workspace_id}/member-jobs/{job_id}/result"


def _payload(role):
    """One complete fixture stage result: planner/analyst text, the coder's file as base64 bytes."""
    if role == "planner":
        return {"role": role, "files": {}, "text": json.dumps(
            {"objective": "fixture objective", "scope": "fixture scope", "change_summary": "fixture plan"})}
    if role == "coder":
        return {"role": role, "text": "fixture code",
                "files": {"workload.py": base64.b64encode(WORKLOAD.encode()).decode()}}
    return {"role": role, "files": {}, "text": json.dumps(
        {"summary": "fixture summary", "recommendations": ["fixture recommendation"], "metrics": {}})}


def _rows(platform, workspace_id, sql, args=()):
    with sqlite3.connect(platform.catalog.workspace_path(workspace_id)) as connection:
        return [tuple(row) for row in connection.execute(sql, args)]


def _job_count(platform, workspace_id):
    return _rows(platform, workspace_id, "SELECT COUNT(*) FROM member_stage_jobs")[0][0]


def _record(platform, workspace_id, request_id):
    return platform.workspace(workspace_id).workbench.get_request(workspace_id, request_id)


def _queue(platform, workspace_id, actor_id, request_id, role, deadline):
    return platform.workspace(workspace_id).member_jobs.open_stage(
        workspace_id=workspace_id, request_id=request_id, role=role, assignee_actor_id=actor_id,
        prompt='{"role":"%s"}' % role, context_digest="ctx-1", deadline_at=deadline,
        now=datetime.now(timezone.utc))


def _run_worker(client, workspace_id, *, stop, seen, error):
    """The member side: real idle claim polls, then the real result route for whatever is claimed."""
    while not stop.is_set():
        response = client.post(_claim(workspace_id))
        if response.status_code != 200:
            error.append(f"claim {response.status_code}: {response.text}")
            return
        job = response.json()["job"]
        if job is None:
            time.sleep(0.01)
            continue
        done = client.post(_result(workspace_id, job["job_id"]), json={
            "outcome": "done", "nonce": job["lease_nonce"], "context_digest": job["context_digest"],
            "payload": _payload(job["role"])})
        if done.status_code != 200:
            error.append(f"result {done.status_code}: {done.text}")
            return
        seen.append(job["role"])


def test_member_request_runs_every_role_through_its_own_worker_and_stops_at_a_proposal(tmp_path, monkeypatch):
    """The member's own worker drives every agent role; the coordinator spends no runtime."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        runtime = platform.workspace(workspace.id)
        # The coordinator has no authorized runtime of its own at all, and the member service is the
        # only one that carries this profile, so no coordinator CLI could have served the request.
        assert platform.agent_runtime_descriptor()["configured"] is False
        assert runtime.research.runtime is None and runtime.research.authorized_profile != MEMBER_LOCAL_PROFILE
        assert runtime.member_research.runtime is not None
        assert runtime.member_research.authorized_profile == MEMBER_LOCAL_PROFILE

        seen, error, stop = [], [], threading.Event()
        with _client(platform) as poster, _client(platform) as worker:
            assert worker.post(_claim(workspace.id)).json() == {"job": None}   # real idle presence
            thread = threading.Thread(target=_run_worker, args=(worker, workspace.id),
                                      kwargs={"stop": stop, "seen": seen, "error": error})
            thread.start()
            try:
                posted = poster.post(_requests(workspace.id), json=PINNED,
                                     headers={"Idempotency-Key": "member-flow-1"})
            finally:
                stop.set()
                thread.join(timeout=30)
        assert error == [] and not thread.is_alive()
        assert posted.status_code == 202, posted.text
        assert seen == ["planner", "coder", "analyst"]

        record = _record(platform, workspace.id, posted.json()["id"])
        assert record["agent_profile"] == MEMBER_LOCAL_PROFILE and record["status"] == "SUCCEEDED"
        # planner/coder/analyst are agent calls on the member's machine; check_code is the existing
        # coordinator-side compile and contract check, which is not an agent call in any profile.
        states = {row["stage"]: row["state"] for row in record["stages"]}
        assert set(states) == {"validate_request", "pin_context", "resolve_agent", "plan", "planner",
                              "prepare_code", "coder", "check_code", "analysis", "analyst"}
        assert set(states.values()) == {"SUCCEEDED"}
        assert _rows(platform, workspace.id, JOB_STATES) == [
            ("planner", LOCAL, "done"), ("coder", LOCAL, "done"), ("analyst", LOCAL, "done")]
        # A finished member row is a stage receipt, not an accepted proposal: the request ends as an
        # unverified proposed diff with no run, no measured evidence and no acceptance anywhere.
        report = record["report"]
        assert report["comparability"] == "UNVERIFIED" and report["measured_run_id"] is None
        assert report["evidence"] == {"code_check": "passed",
                                      "source_validation": "static_syntax_and_ast_only",
                                      "source_executed": False, "runtime_verified": False,
                                      "measured_run_id": None, "metrics_available": False}
        assert runtime.jobs.counts_by_state() == {"pending": 0, "running": 0, "done": 0, "failed": 0}
        assert _rows(platform, workspace.id, "SELECT COUNT(*) FROM runs") == [(0,)]
        diff = (platform.catalog.data_dir / "research" / posted.json()["id"] / "proposed.diff").read_text()
        assert diff.startswith("FILE workload.py") and "def run(context)" in diff

        # A second workspace on the same coordinator is a separate database and a separate member
        # service: nothing of this request exists there.
        other = platform.workspaces.create(name="Other", slug="other", actor_id=LOCAL)
        assert platform.workspace(other.id).member_jobs is not runtime.member_jobs
        assert platform.workspace(other.id).session.path != runtime.session.path
        assert _job_count(platform, other.id) == 0

        # The same request replayed with its idempotency key is the same request: no second run, no
        # extra stage job and no new worker pass.
        with _client(platform) as client:
            replay = client.post(_requests(workspace.id), json=PINNED,
                                 headers={"Idempotency-Key": "member-flow-1"})
            assert replay.status_code == 202 and replay.json()["id"] == posted.json()["id"]
        assert _job_count(platform, workspace.id) == 3 and seen == ["planner", "coder", "analyst"]
        assert _record(platform, workspace.id, posted.json()["id"])["status"] == "SUCCEEDED"
    finally:
        platform.close()


def test_member_routing_keeps_coordinator_runtimes_owner_only_and_refuses_readers(tmp_path, monkeypatch):
    """One real shared workspace: a member may spend its own machine, never the coordinator's."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="tailscale",
                         tailscale_allowed_logins=(TS_OWNER, TS_MEMBER, TS_MEMBER2, TS_VIEWER),
                         tailscale_owner_login=TS_OWNER, public_url=TAILNET, agent_cli_enabled=True,
                         agent_cli_executable=sys.executable, agent_cli_profile="team-cli")
    try:
        workspace = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        for actor, role in ((TS_MEMBER_ID, "member"), (TS_MEMBER2_ID, "member"), (TS_VIEWER_ID, "viewer")):
            platform.catalog.grant(workspace.id, TS_OWNER_ID, actor, role)
        member = {"tailscale-user-login": TS_MEMBER}
        owner = {"tailscale-user-login": TS_OWNER}
        viewer = {"tailscale-user-login": TS_VIEWER}
        outsider = {"tailscale-user-login": "outsider@example.com"}
        runtime = platform.workspace(workspace.id)
        before = runtime.jobs.counts_by_state()
        with _client(platform, base_url=TAILNET) as client:
            # The writer's own member runtime: accepted, and parked with the one member action
            # because no connector is polling -- no stage job is created for a missing worker.
            allowed = client.post(_requests(workspace.id), headers=member, json=PINNED)
            assert allowed.status_code == 202, allowed.text
            body = allowed.json()
            assert body["status"] == "WAITING_USER" and body["runtime_kind"] == "cli"
            parked = _record(platform, workspace.id, body["id"])
            assert parked["required_action"] == MEMBER_WORKER_HINT
            assert [row["detail"] for row in parked["stages"] if row["stage"] == "resolve_agent"] == [
                "Complete G2 selections: member_worker_connected"]
            assert _job_count(platform, workspace.id) == 0

            # ... the same writer cannot spend the coordinator's authorized runtime; its owner can.
            assert client.post(f"/v1/workspaces/{workspace.id}/commands", headers=member, json={
                "text": "coordinator work", "agent_profile": "team-cli"}).status_code == 403
            assert client.post(f"/v1/workspaces/{workspace.id}/commands", headers=owner, json={
                "text": "coordinator work", "agent_profile": "team-cli"}).status_code == 202

            # A reader, a forged identity and a body that tries to name its own actor or executable
            # are all refused before any job, event or row exists.
            assert client.post(_requests(workspace.id), headers=viewer, json=PINNED).status_code == 403
            assert client.post(_requests(workspace.id), headers=outsider, json=PINNED).status_code == 403
            assert client.post(_requests(workspace.id), headers=member, json={
                **PINNED, "actor_id": TS_OWNER_ID}).status_code == 422
            assert client.post(_requests(workspace.id), headers=member, json={
                **PINNED, "executable": "C:/windows/system32/cmd.exe"}).status_code == 422
        assert runtime.jobs.counts_by_state() == before
        assert _job_count(platform, workspace.id) == 0
        assert _rows(platform, workspace.id, MEMBER_EVENTS) == []
    finally:
        platform.close()


def test_another_member_cannot_claim_or_finish_someone_elses_stage(tmp_path, monkeypatch):
    """Stage jobs belong to their own assignee: another member gets no read, lease or receipt."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="tailscale",
                         tailscale_allowed_logins=(TS_OWNER, TS_MEMBER, TS_MEMBER2),
                         tailscale_owner_login=TS_OWNER, public_url=TAILNET)
    try:
        workspace = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER2_ID, "member")
        first = _queue(platform, workspace.id, TS_MEMBER_ID, "req-1", "planner",
                       (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
        one = {"tailscale-user-login": TS_MEMBER}
        two = {"tailscale-user-login": TS_MEMBER2}
        with _client(platform, base_url=TAILNET) as client:
            assert client.post(_claim(workspace.id), headers=two).json() == {"job": None}
            claimed = client.post(_claim(workspace.id), headers=one).json()["job"]
            assert claimed["job_id"] == first.id
            assert client.get(f"/v1/workspaces/{workspace.id}/member-jobs/{first.id}",
                              headers=two).status_code == 409
            assert client.post(f"/v1/workspaces/{workspace.id}/member-jobs/{first.id}/heartbeat",
                               headers=two, json={"nonce": claimed["lease_nonce"]}).status_code == 409
            assert client.post(_result(workspace.id, first.id), headers=two, json={
                "outcome": "done", "nonce": claimed["lease_nonce"], "context_digest": "ctx-1",
                "payload": _payload("planner")}).status_code == 409
        assert _rows(platform, workspace.id, JOB_STATES) == [("planner", TS_MEMBER_ID, "claimed")]
        # A claim takes no receipt of its own: the lease is the only record a claim exists.
        assert _rows(platform, workspace.id, MEMBER_EVENTS) == [("member_stage_job.queued",)]
    finally:
        platform.close()


def test_workspace_health_reports_only_the_callers_own_member_state(tmp_path, monkeypatch):
    """Health is a pure read of the caller's own mark, and never another actor's."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="tailscale",
                         tailscale_allowed_logins=(TS_OWNER, TS_MEMBER), tailscale_owner_login=TS_OWNER,
                         public_url=TAILNET)
    try:
        workspace = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        member = {"tailscale-user-login": TS_MEMBER}
        owner = {"tailscale-user-login": TS_OWNER}
        deadline = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        _queue(platform, workspace.id, TS_MEMBER_ID, "req-1", "planner", deadline)
        _queue(platform, workspace.id, TS_OWNER_ID, "req-1", "planner", deadline)
        route = f"/v1/workspaces/{workspace.id}/health"
        with _client(platform, base_url=TAILNET) as client:
            assert client.post(_claim(workspace.id), headers=member).json()["job"] is not None
            assert client.post(_claim(workspace.id), headers=owner).json()["job"] is not None
            member_seen = platform.member_presence[(workspace.id, TS_MEMBER_ID)]
            owner_seen = platform.member_presence[(workspace.id, TS_OWNER_ID)]
            before = (_rows(platform, workspace.id, "SELECT * FROM member_stage_jobs"),
                      _rows(platform, workspace.id, "SELECT * FROM events"), dict(platform.member_presence))
            first = client.get(route, headers=owner)
            assert first.status_code == 200
            described = first.json()["member_cli"]
            # The owner's own live mark, and no trace of the other member's identity or stamp.
            assert described["enabled"] is True and described["profile"] == MEMBER_LOCAL_PROFILE
            assert described["last_seen"] == owner_seen and described["connected"] is True
            assert (described["max_minutes"], described["max_repairs"]) == (5, 0)
            assert MEMBER_WORKER_HINT in described["hint"]
            assert TS_MEMBER_ID not in first.text and member_seen not in first.text
            # A repeated read answers the same thing, writes nothing and resolves no runtime again.
            def refuse(settings):
                raise AssertionError("workspace health re-resolved the coordinator runtime")
            monkeypatch.setattr("agent_platform.apps.bootstrap._codex_profile", refuse)
            monkeypatch.setattr("agent_platform.apps.bootstrap._headless_profile", refuse)
            assert client.get(route, headers=owner).json()["member_cli"] == described
        assert (_rows(platform, workspace.id, "SELECT * FROM member_stage_jobs"),
                _rows(platform, workspace.id, "SELECT * FROM events"),
                dict(platform.member_presence)) == before
        # The mark expires on its own clock; an actor who never polled has none at all.
        moment = datetime.fromisoformat(owner_seen)
        assert platform.member_status(workspace.id, TS_OWNER_ID, now=moment)["connected"] is True
        assert platform.member_status(
            workspace.id, TS_OWNER_ID,
            now=moment + timedelta(seconds=MEMBER_PRESENCE_TTL_SECONDS + 1))["connected"] is False
        assert platform.member_status(workspace.id, "tailscale:never.polled@example.com")["last_seen"] is None
    finally:
        platform.close()


def test_enabled_member_mode_without_a_worker_parks_before_any_stage_job(tmp_path, monkeypatch):
    """Enabled, no connector polling: an accurate WAITING_USER and zero execution of any kind."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        with _client(platform) as client:
            response = client.post(_requests(workspace.id), json=PINNED)
            body = response.json()
            assert response.status_code == 202 and body["status"] == "WAITING_USER"
            assert body["runtime_kind"] == "cli" and body["agent_profile"] == MEMBER_LOCAL_PROFILE
            record = _record(platform, workspace.id, body["id"])
            assert record["required_action"] == MEMBER_WORKER_HINT
            assert [row["detail"] for row in record["stages"] if row["stage"] == "resolve_agent"] == [
                "Complete G2 selections: member_worker_connected"]
            assert {row["stage"]: row["state"] for row in record["stages"]} == {
                "validate_request": "SUCCEEDED", "pin_context": "SUCCEEDED",
                "resolve_agent": "WAITING_USER"}
            assert client.get("/v1/me").json()["member_cli_enabled"] is True
        assert _job_count(platform, workspace.id) == 0
        assert platform.workspace(workspace.id).jobs.counts_by_state() == {
            "pending": 0, "running": 0, "done": 0, "failed": 0}
        assert not (platform.catalog.data_dir / "research" / body["id"]).exists()
    finally:
        platform.close()


def test_disabled_member_mode_parks_with_the_owner_enable_action(tmp_path, monkeypatch):
    """Default off: the profile is parked with the owner's enable action, never run by a fallback."""
    platform = _platform(tmp_path, monkeypatch)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        runtime = platform.workspace(workspace.id)
        assert runtime.member_research.runtime is None
        assert runtime.member_research.authorized_profile == MEMBER_LOCAL_PROFILE
        with _client(platform) as client:
            body = client.post(_requests(workspace.id), json=PINNED).json()
            assert body["status"] == "WAITING_USER"
            action = _record(platform, workspace.id, body["id"])["required_action"]
            assert "MEMBER_CLI_ENABLED=true" in action and "submits this request again" in action
            assert client.get("/v1/me").json()["member_cli_enabled"] is False
        assert _job_count(platform, workspace.id) == 0
    finally:
        platform.close()


def test_worker_that_never_claims_parks_the_request_and_quarantines_its_stage(tmp_path, monkeypatch):
    """A bounded wait, then the request is handed back with its one outstanding stage quarantined."""
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        runtime = platform.workspace(workspace.id)
        # Injected bounded wait: the runtime is the composed one, only its clock knobs change.
        runtime.member_research.runtime._claim_wait_seconds, runtime.member_research.runtime._poll_seconds = 0.05, 0.01
        with _client(platform) as client:
            assert client.post(_claim(workspace.id)).json() == {"job": None}    # real idle presence
            body = client.post(_requests(workspace.id), json=PINNED).json()
            assert body["status"] == "PENDING"          # admitted; the wait happens in this response
        record = _record(platform, workspace.id, body["id"])
        assert record["status"] == "WAITING_USER"
        assert record["waiting_reason"] == MEMBER_WORKER_HINT
        assert [row["detail"] for row in record["stages"] if row["stage"] == "member_worker"] == [
            MEMBER_WORKER_HINT]
        assert record["required_action"] == MEMBER_WORKER_HINT
        assert _rows(platform, workspace.id, JOB_STATES) == [("planner", LOCAL, "quarantined")]
        assert runtime.member_jobs.claim(workspace_id=workspace.id, actor_id=LOCAL,
                                         now=datetime.now(timezone.utc)) is None
        assert _rows(platform, workspace.id, MEMBER_EVENTS) == [
            ("member_stage_job.queued",), ("member_stage_job.quarantined",)]
        assert runtime.jobs.counts_by_state() == {"pending": 0, "running": 0, "done": 0, "failed": 0}
        assert (platform.catalog.data_dir / "research" / body["id"] / "proposed.diff").exists() is False
    finally:
        platform.close()


def test_an_owner_approval_is_refused_once_the_coordinator_is_no_longer_an_owner():
    """Launching accepts a granted member; an owner approval re-reads both ownership facts."""
    from agent_platform.application.run_execution_service import RunExecutionService
    from agent_platform.application.workspace_account_access import LaunchAccessPolicy
    from agent_platform.ports.errors import PermissionDeniedError

    class _NoGrants:
        def is_granted(self, workspace_id, account_ref):
            return False

    roles = {("ws_owner", TS_OWNER_ID): "owner", ("ws_owner", TS_MEMBER_ID): "member"}
    policy = LaunchAccessPolicy(_NoGrants(),
                                lambda workspace_id, actor_id: roles.get((workspace_id, actor_id)),
                                coordinator_actor_id=TS_OWNER_ID)
    run = SimpleNamespace(workspace_id="ws_owner", requested_by=TS_OWNER_ID, provider="local", account_ref=None)
    spec = {"research_proposal": {"approved_by": TS_OWNER_ID, "approval_scope": "owner"}}
    service = SimpleNamespace(launch_access=policy)
    # The coordinator owner may execute their own approval, and the launch policy still answers too.
    assert RunExecutionService._require_approval_access(service, run, spec) is None

    # The owner is demoted: launching would still accept a granted member, the approval must not.
    roles[("ws_owner", TS_OWNER_ID)] = "member"
    with pytest.raises(PermissionDeniedError) as demoted:
        RunExecutionService._require_approval_access(service, run, spec)
    assert "current ownership" in str(demoted.value)
    # A plain launchable member cannot ride an owner's recorded approval at all.
    riding = SimpleNamespace(workspace_id="ws_owner", requested_by=TS_MEMBER_ID, provider="local", account_ref=None)
    with pytest.raises(PermissionDeniedError) as belongs:
        RunExecutionService._require_approval_access(service, riding, spec)
    assert "does not belong to the launching actor" in str(belongs.value)
    # An author approval never reaches this guard, and an uncomposed policy fails closed.
    assert RunExecutionService._require_approval_access(
        service, run, {"research_proposal": {"approved_by": TS_OWNER_ID, "approval_scope": "author"}}) is None
    with pytest.raises(PermissionDeniedError):
        RunExecutionService._require_approval_access(SimpleNamespace(launch_access=None), run, spec)


def test_an_approved_remote_activation_maps_its_device_and_pins_its_policy():
    """The runner's device comes from the declared accelerator, and the policy digest is frozen."""
    from agent_platform.application.research_service import ResearchService, _remote_target

    digest = "a" * 64
    base = {"account_ref": "fixture-account", "account_username": "fixture-user", "provider": "kaggle",
            "python": "3.11.9", "policy_sha256": digest, "timeout_seconds": 3600,
            "max_output_bytes": 4096, "accelerator": "CPU"}
    assert _remote_target(base)["device"] == "cpu"
    assert _remote_target({**base, "accelerator": "GPU"})["device"] == "cuda"
    # A stored target keeps its derived device; a mismatched or unknown one is refused, never guessed.
    assert _remote_target({**base, "accelerator": "GPU", "device": "cuda"})["device"] == "cuda"
    for broken in ({**base, "accelerator": "GPU", "device": "cpu"}, {**base, "accelerator": "TPU"},
                   {**base, "policy_sha256": "not-a-digest"}, {**base, "policy_sha256": digest, "extra": 1},
                   {**base, "timeout_seconds": 0}):
        with pytest.raises(ValueError):
            _remote_target(broken)
    # The pinned spec carries the digest and the mapped device next to the untouched frozen pins.
    spec = {"timeout_seconds": 60, "max_output_bytes": 262_144, "device": "cpu",
            "research_proposal": {"approved_by": TS_OWNER_ID, "approval_scope": "owner"}}
    pinned = ResearchService.apply_remote_target(spec, {**base, "accelerator": "GPU",
                                                       "timeout_seconds": 7200, "max_output_bytes": 8192})
    assert pinned["device"] == "cuda" and pinned["timeout_seconds"] == 60 and pinned["max_output_bytes"] == 8192
    assert pinned["target_runtime"] == {"provider": "kaggle", "python": "3.11.9"}
    # The bundling helper reads this exact top-level name, and the proposal pin keeps its own copy.
    assert pinned["custom_policy_sha256"] == digest and "policy_sha256" not in pinned
    assert pinned["research_proposal"]["remote_target"]["policy_sha256"] == digest
    assert pinned["research_proposal"]["approved_by"] == TS_OWNER_ID


def test_only_the_machine_owner_reads_or_writes_the_custom_kaggle_allowance(tmp_path, monkeypatch):
    """The custom allowance is an owner action through the adapter, with no ceiling restated here."""
    settings = dict(auth_mode="tailscale", tailscale_allowed_logins=(TS_OWNER, TS_MEMBER),
                    tailscale_owner_login=TS_OWNER, public_url=TAILNET)
    platform = _platform(tmp_path, monkeypatch, **settings)
    try:
        with _client(platform, base_url=TAILNET) as client:
            owner, member = {"tailscale-user-login": TS_OWNER}, {"tailscale-user-login": TS_MEMBER}
            body = {"account_ref": "fixture-account", "username": "fixture-user",
                    "allowed_recipes": ["project.fixture"], "enable": False, "launch_authorized": False}
            assert client.get("/v1/kaggle/custom", headers=member).status_code == 403
            assert client.post("/v1/kaggle/custom", headers=member, json=body).status_code == 403

            status = client.get("/v1/kaggle/custom", headers=owner)
            assert status.status_code == 200, status.text
            assert {"configured", "enabled", "ready", "reason"} <= set(status.json())

            # The adapter owns every refusal, so a bad recipe and an unproved runtime both come back
            # as the adapter's own message: the route restates no bound and passes no extra keyword.
            bad_recipe = client.post("/v1/kaggle/custom", headers=owner,
                                     json={**body, "allowed_recipes": ["definitely-not-a-recipe"]})
            assert bad_recipe.status_code == 422 and "recipe" in bad_recipe.json()["detail"]
            unproved = client.post("/v1/kaggle/custom", headers=owner, json=body)
            assert unproved.status_code == 422
            assert "diagnostic" in unproved.json()["detail"] or "disabled" in unproved.json()["detail"]
            # Nothing was written by a refused owner action.
            assert client.get("/v1/kaggle/custom", headers=owner).json()["configured"] is False
    finally:
        platform.close()


def test_a_member_reads_only_its_own_member_status_and_gains_nothing_else(tmp_path, monkeypatch):
    """Workspace health is owner-only, so the caller's own connector state has its own pure read."""
    settings = dict(member_cli_enabled=True, auth_mode="tailscale",
                    tailscale_allowed_logins=(TS_OWNER, TS_MEMBER, TS_VIEWER, TS_MEMBER2),
                    tailscale_owner_login=TS_OWNER, public_url=TAILNET)
    platform = _platform(tmp_path, monkeypatch, **settings)
    try:
        workspace = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_VIEWER_ID, "viewer")
        member = {"tailscale-user-login": TS_MEMBER}
        status_url = f"/v1/workspaces/{workspace.id}/member-status"
        with _client(platform, base_url=TAILNET) as client:
            idle = client.get(status_url, headers=member)
            assert idle.status_code == 200, idle.text
            body = idle.json()
            assert (body["enabled"], body["profile"], body["connected"]) == (True, MEMBER_LOCAL_PROFILE, False)
            assert body["command"] == (
                "python -m agent_platform.apps.cli --project <PROJECT_DIR> --api <API_URL> "
                f"--workspace {workspace.id} member work --profile <LOCAL_PROFILE>")
            assert "AGENT_PLATFORM_SESSION" not in body["command"] and "CSRF" not in body["command"]

            # The member's own poll marks exactly its own pair; the owner and the viewer stay apart.
            assert client.post(_claim(workspace.id), headers=member).json() == {"job": None}
            assert client.get(status_url, headers=member).json()["connected"] is True
            owner = client.get(status_url, headers={"tailscale-user-login": TS_OWNER})
            assert owner.status_code == 200 and owner.json()["connected"] is False

            # The owner-only health block keeps its diagnostics; a viewer reads only its own empty
            # state (no cross-actor leak), and someone outside this workspace reads nothing at all.
            assert client.get(f"/v1/workspaces/{workspace.id}/health", headers=member).status_code == 403
            viewer = client.get(status_url, headers={"tailscale-user-login": TS_VIEWER})
            assert viewer.status_code == 200
            assert (viewer.json()["connected"], viewer.json()["last_seen"]) == (False, None)
            outsider = client.get(status_url, headers={"tailscale-user-login": TS_MEMBER2})
            assert outsider.status_code == 404
            # Reading the status grants nothing: claiming still needs the existing member guard.
            assert client.post(_claim(workspace.id), headers={"tailscale-user-login": TS_VIEWER}).status_code in (403, 404)
            assert client.post(_claim(workspace.id),
                               headers={"tailscale-user-login": TS_MEMBER2}).status_code in (403, 404)
    finally:
        platform.close()


def test_real_restart_parks_the_request_and_quarantines_every_outstanding_job(tmp_path, monkeypatch):
    """Coordinator startup: the active member request is parked and no old stage stays claimable."""
    settings = dict(member_cli_enabled=True, auth_mode="tailscale",
                    tailscale_allowed_logins=(TS_OWNER, TS_MEMBER), tailscale_owner_login=TS_OWNER,
                    public_url=TAILNET)
    platform = _platform(tmp_path, monkeypatch, **settings)
    deadline = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    try:
        workspace = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        runtime = platform.workspace(workspace.id)
        member = {"tailscale-user-login": TS_MEMBER}
        with _client(platform, base_url=TAILNET) as client:
            assert client.post(_claim(workspace.id), headers=member).json() == {"job": None}
            admitted = runtime.member_research.submit(
                TS_MEMBER_ID, PINNED["text"], "TRAINING", MEMBER_LOCAL_PROFILE, runtime_kind="cli",
                budget=PINNED["budget"], autonomy=PINNED["autonomy"], baseline_id=PINNED["baseline_id"],
                data_spec=PINNED["data_spec"], evaluation=PINNED["evaluation"],
                member_worker_connected=True)
        assert admitted["status"] == "PENDING"
        service = runtime.member_jobs
        # Claim before queueing the next stage: `claim_oldest` always takes the oldest queued row.
        coder = _queue(platform, workspace.id, TS_MEMBER_ID, admitted["id"], "coder", deadline)
        checker = _queue(platform, workspace.id, TS_MEMBER_ID, admitted["id"], "checker", deadline)
        assert service.claim(workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                             now=datetime.now(timezone.utc)).id == coder.id
        assert service.claim(workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                             now=datetime.now(timezone.utc)).id == checker.id
        service.request_cancel(job_id=checker.id, workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                               now=datetime.now(timezone.utc))
        analyst = _queue(platform, workspace.id, TS_MEMBER_ID, admitted["id"], "analyst", deadline)
        claim = service.claim(workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                              now=datetime.now(timezone.utc))
        assert claim.id == analyst.id
        service.submit_result(job_id=analyst.id, workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                              nonce=claim.lease_nonce, context_digest="ctx-1",
                              payload={"role": "analyst", "text": "ok", "files": {}},
                              now=datetime.now(timezone.utc))
        unclaimed = _queue(platform, workspace.id, TS_MEMBER_ID, "req-other", "coder", deadline)
        service.request_cancel(job_id=unclaimed.id, workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
                               now=datetime.now(timezone.utc))
        _queue(platform, workspace.id, TS_MEMBER_ID, admitted["id"], "planner", deadline)   # queued
        terminal = _rows(platform, workspace.id,
                         "SELECT id,state,result_digest,result_payload,last_error FROM member_stage_jobs "
                         "WHERE state IN ('done','cancelled') ORDER BY id")
        events = _rows(platform, workspace.id, MEMBER_EVENTS)
        assert len(terminal) == 2, terminal
    finally:
        platform.close()

    resumed = _platform(tmp_path, monkeypatch, **settings)
    try:
        parked = _record(resumed, workspace.id, admitted["id"])
        assert parked["status"] == "WAITING_USER"
        assert [row["stage"] for row in parked["stages"] if row["state"] == "WAITING_USER"] == ["recovery"]
        assert "submit it again" in parked["required_action"]
        # Every outstanding job is quarantined, terminal receipts are untouched and nothing is
        # claimable after the restart.
        assert _rows(resumed, workspace.id, JOB_STATES) == [
            ("coder", TS_MEMBER_ID, "quarantined"), ("checker", TS_MEMBER_ID, "quarantined"),
            ("analyst", TS_MEMBER_ID, "done"), ("coder", TS_MEMBER_ID, "cancelled"),
            ("planner", TS_MEMBER_ID, "quarantined")]
        assert _rows(resumed, workspace.id, MEMBER_EVENTS) == events + [
            ("member_stage_job.quarantined",), ("member_stage_job.quarantined",),
            ("member_stage_job.quarantined",)]
        assert resumed.workspace(workspace.id).member_jobs.claim(
            workspace_id=workspace.id, actor_id=TS_MEMBER_ID,
            now=datetime.now(timezone.utc)) is None
        assert _rows(resumed, workspace.id,
                     "SELECT id,state,result_digest,result_payload,last_error FROM member_stage_jobs "
                     "WHERE state IN ('done','cancelled') ORDER BY id") == terminal
        # No resubmit: one request and the same five stage jobs, plus the restart's own marks.
        assert _job_count(resumed, workspace.id) == 5
        assert _rows(resumed, workspace.id, "SELECT COUNT(*) FROM requests") == [(1,)]
        assert resumed.member_status(workspace.id, TS_MEMBER_ID)["last_seen"] is None
    finally:
        resumed.close()


PROCESSING_CSV = b"value\n1\n2\n3\n"
PROCESSING_WORKLOAD = """import csv, json
from pathlib import Path


def preflight(context):
    item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
    with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
        rows = [int(row["value"]) for row in csv.DictReader(stream)]
    return {"passed": rows == [1, 2, 3], "rows": len(rows)}


def run(context):
    item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
    with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
        values = [int(row["value"]) for row in csv.DictReader(stream)]
    output = Path(context["output_dir"])
    output.mkdir(parents=True, exist_ok=True)
    column = context["config"].get("output_column", "cumulative_processed_value")
    total = 0
    with (output / "processed.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["value", column])
        for value in values:
            total += value * 2
            writer.writerow([value, total])
    (output / "summary.json").write_text(json.dumps({"rows": len(values), "synthetic": False}), encoding="utf-8")
    (output / "report.json").write_text(json.dumps({"task_subtype": "Processing"}), encoding="utf-8")
    return {"measurements": {}, "payload": {"rows": len(values), "synthetic": False},
            "artifacts": [{"kind": "dataset", "path": "processed.csv"},
                          {"kind": "summary", "path": "summary.json"},
                          {"kind": "report", "path": "report.json"}]}
"""


def test_an_owner_approves_another_members_processing_module_and_it_runs_locally(tmp_path, monkeypatch):
    """Two real actors over one real workspace database: the member authors, the owner approves.

    The member connector's own claim/result loop is already serving this workspace before the request
    is posted, because the submission route drives the member pipeline inside background tasks that
    the client waits for: a loop started afterwards would find every stage past its deadline and the
    request parked in WAITING_USER. The module is the real Processing one, so the approved attempt
    executes the pinned three-row CSV through four local cells instead of a synthetic placeholder.
    """
    monkeypatch.setattr(sys.modules[__name__], "WORKLOAD", PROCESSING_WORKLOAD)
    settings = dict(member_cli_enabled=True, auth_mode="tailscale",
                    tailscale_allowed_logins=(TS_OWNER, TS_MEMBER), tailscale_owner_login=TS_OWNER,
                    public_url=TAILNET)
    platform = _platform(tmp_path, monkeypatch, **settings)
    try:
        workspace = platform.workspaces.create(name="Shared processing", slug="shared-processing",
                                               actor_id=TS_OWNER_ID)
        platform.catalog.grant(workspace.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        runtime = platform.workspace(workspace.id)
        digest = hashlib.sha256(PROCESSING_CSV).hexdigest()
        dataset = platform.catalog.data_dir / "datasets" / "proposal-fixture.csv"
        dataset.parent.mkdir(parents=True, exist_ok=True)
        dataset.write_bytes(PROCESSING_CSV)
        runtime.workbench.save_config({"baseline": {}, "evaluation": {},
                                       "data": {"path": "agent_platform/data/proposal-fixture.csv",
                                                "version": "sha256:" + digest, "split": "fixed-three-row"}})
        experiment = runtime.experiments.create(workspace_id=workspace.id, name="Pinned CSV processing",
                                                objective="Process the pinned three-row CSV locally",
                                                actor_id=TS_OWNER_ID,
                                                config={"recipe": "etc.processing_csv",
                                                        "run_config": {"output_column": "cumulative_processed_value"}})
        experiment = runtime.experiments.attach_code(experiment.id, code_ref="baseline:verified",
                                                     notebook_path="baseline.ipynb", actor_id=TS_OWNER_ID)
        body = {"text": "produce one processing module for the pinned CSV", "task_kind": "Processing",
                "agent_profile": MEMBER_LOCAL_PROFILE, "runtime_kind": "cli",
                "budget": {"max_minutes": 2, "max_repair_attempts": 0}, "autonomy": "propose_only",
                "baseline_id": experiment.id,
                "data_spec": {"dataset_id": "sha256:" + digest, "sha256": digest, "name": dataset.name,
                              "version": "sha256:" + digest, "notebook_type": "ETC", "official_score": False,
                              "expected_outputs": ["output/processed.csv", "output/report.json"]}}
        owner, member = {"tailscale-user-login": TS_OWNER}, {"tailscale-user-login": TS_MEMBER}
        stop, seen, error = threading.Event(), [], []
        with _client(platform, base_url=TAILNET) as worker:
            # The member's connector registers, then keeps serving while the blocking POST runs. The
            # login is a standing header because the claim loop posts without per-request headers.
            worker.headers.update(member)
            assert worker.post(_claim(workspace.id), headers=member).json() == {"job": None}
            loop = threading.Thread(target=_run_worker, args=(worker, workspace.id),
                                    kwargs={"stop": stop, "seen": seen, "error": error}, daemon=True)
            loop.start()
            try:
                posted = worker.post(_requests(workspace.id),
                                     headers={**member, "Idempotency-Key": "member-processing-1"}, json=body)
                assert posted.status_code == 202, posted.text
                request_id = posted.json()["id"]
                record, bound = None, time.monotonic() + 90
                while time.monotonic() < bound:
                    record = _record(platform, workspace.id, request_id)
                    if record["status"] in {"SUCCEEDED", "FAILED", "WAITING_USER"}:
                        break
                    time.sleep(0.05)
                assert error == [], error
                assert record["status"] == "SUCCEEDED", {
                    "status": record["status"], "waiting_reason": record.get("waiting_reason"),
                    "missing_items": record.get("missing_items"), "seen": seen}
                assert seen == ["planner", "coder", "analyst"], seen
                assert record["created_by"] == TS_MEMBER_ID
                approval = f"/v1/workspaces/{workspace.id}/requests/{request_id}/run"
                # A member cannot approve anything, not even the proposal it authored.
                denied = worker.post(approval, headers={**member, "Idempotency-Key": "member-self-approval"},
                                     json={"confirm": True})
                assert denied.status_code == 403, denied.text
                approved = worker.post(approval, headers={**owner, "Idempotency-Key": "owner-approval-1"},
                                       json={"confirm": True})
                assert approved.status_code == 202, approved.text
                run_id = approved.json()["id"]
                replayed = worker.post(approval, headers={**owner, "Idempotency-Key": "owner-approval-1"},
                                       json={"confirm": True})
                assert replayed.status_code == 202 and replayed.json()["id"] == run_id, replayed.text
                job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
                assert job is not None and job.payload["run_id"] == run_id
                assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None, "a replay queued work"
                platform._process_submission(runtime, job)
            finally:
                stop.set()
                loop.join(timeout=30)
        run = runtime.runs.require(run_id)
        assert str(getattr(run.status, "value", run.status)) == "SUCCEEDED", (run.status, run.error)
        assert run.requested_by == TS_OWNER_ID
        bundles = list((platform.catalog.data_dir / "artifacts").rglob("notebook.ipynb"))
        assert len(bundles) == 1, bundles
        bundle = bundles[0].parent
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["research_proposal"]["request_id"] == request_id
        assert manifest["recipe"] == "etc.processing_csv"
        # Author and approver stay separate in the persisted execution facts: the member wrote the
        # proposal and the owner is the actor who approved and launched it.
        with _client(platform, base_url=TAILNET) as owner_client:
            owner_client.headers.update(owner)
            executions = owner_client.get(
                f"/v1/workspaces/{workspace.id}/requests/{request_id}/executions").json()
        entries = executions if isinstance(executions, list) else next(
            (value for value in executions.values() if isinstance(value, list)), [])
        attempt = next(item for item in entries if item.get("run_id") == run_id)
        assert attempt["approved_by"] == attempt["launched_by"] == TS_OWNER_ID, attempt
        assert _record(platform, workspace.id, request_id)["created_by"] == TS_MEMBER_ID
        notebook = json.loads(bundles[0].read_text(encoding="utf-8"))
        assert [cell["metadata"]["tags"][1] for cell in notebook["cells"]] == ["config", "install", "run", "result"]
        output = bundle / "output"
        result = json.loads((output / "result.json").read_text(encoding="utf-8"))
        assert result["measurements"] == {} and result["payload"] == {"rows": 3, "synthetic": False}
        assert result["execution_evidence"]["metrics_available"] is False
        assert (output / "processed.csv").exists() and (output / "report.json").exists()
    finally:
        platform.close()
