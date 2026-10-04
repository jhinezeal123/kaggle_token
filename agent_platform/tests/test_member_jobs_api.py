"""Production-composition API cases for the member-local stage job routes (phase 2b final).

Every case drives the real application: the existing `Platform` builds a real temporary catalog and
real temporary workspace databases, `create_app` serves the real router, and `auth.actor` performs
the real local/GitHub-session/Tailscale-Serve checks. No fake `SimpleNamespace` platform surface and
no `actor` dependency override is used for any authorization claim, and no vendor or agent CLI is
reached.
"""
from __future__ import annotations

import base64
import json
import socket
import sqlite3
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.auth import SESSION_COOKIE, actor
from agent_platform.apps.api.main import create_app
from agent_platform.apps.api.member_jobs import NOT_ENABLED, presence_snapshot
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.application.member_job_service import FAILURE_HINTS, MemberJobService, failure_text

LOCAL = "local-user"
TAILNET = "https://pc.tailnet.ts.net"
TS_OWNER, TS_MEMBER = "owner@example.com", "member@example.com"
TS_OWNER_ID, TS_MEMBER_ID = tailscale_actor_id(TS_OWNER), tailscale_actor_id(TS_MEMBER)
MEMBER_PATHS = ("/v1/workspaces/{workspace_id}/member-jobs/claim",
                "/v1/workspaces/{workspace_id}/member-jobs/{job_id}",
                "/v1/workspaces/{workspace_id}/member-jobs/{job_id}/heartbeat",
                "/v1/workspaces/{workspace_id}/member-jobs/{job_id}/result")
JOB_COLUMNS = ("id,state,lease_nonce,leased_until,result_digest,result_payload,last_error,"
               "cancel_requested,updated_at")


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("a member job route must never refresh accounts")


def _platform(tmp_path, monkeypatch, **overrides):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3", **overrides))
    platform.initialize()
    platform.scheduler.stop()
    return platform


def _client(platform, *, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)):
    return TestClient(create_app(platform=platform), base_url=base_url, client=client)


def _flatten(app) -> list:
    """Every leaf route of a served application, including deferred included routers."""
    pending, found = list(app.routes), []
    while pending:
        route = pending.pop()
        children = getattr(getattr(route, "original_router", None), "routes", None)
        if children:
            pending.extend(children)
        else:
            found.append(route)
    return found


def _claim(workspace_id):
    return f"/v1/workspaces/{workspace_id}/member-jobs/claim"


def _job_route(workspace_id, job_id, leaf=""):
    return f"/v1/workspaces/{workspace_id}/member-jobs/{job_id}" + (f"/{leaf}" if leaf else "")


def _queued(platform, workspace_id, actor_id, *, context="ctx-1", minutes=10, request_id="req-1"):
    return platform.workspace(workspace_id).member_jobs.open_stage(
        workspace_id=workspace_id, request_id=request_id, role="coder", assignee_actor_id=actor_id,
        prompt='{"role":"coder"}', context_digest=context,
        deadline_at=(datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(),
        now=datetime.now(timezone.utc))


def _snapshot(platform, workspace_id):
    """Real rows: the job columns (lease, digest, payload, error) and the member timeline events."""
    with sqlite3.connect(platform.catalog.workspace_path(workspace_id)) as connection:
        jobs = connection.execute(
            f"SELECT {JOB_COLUMNS} FROM member_stage_jobs ORDER BY id").fetchall()
        events = connection.execute(
            "SELECT event_type,aggregate_id,payload FROM events WHERE aggregate_type='member_stage_job' "
            "ORDER BY sequence").fetchall()
    return jobs, events


def _row(platform, workspace_id):
    return _snapshot(platform, workspace_id)[0][0]


def _events(platform, workspace_id):
    return [row[0] for row in _snapshot(platform, workspace_id)[1]]


def _event_rows(platform, workspace_id):
    return _snapshot(platform, workspace_id)[1]


def _mutate(platform, workspace_id, sql, args):
    with sqlite3.connect(platform.catalog.workspace_path(workspace_id)) as connection:
        connection.execute(sql, args)
        connection.commit()


def _done_body(nonce, text="the diff", context="ctx-1"):
    return {"outcome": "done", "nonce": nonce, "context_digest": context,
            "payload": {"role": "coder", "text": text, "files": {}}}


def _failed_body(nonce, message="boom", context="ctx-1", code="cli_exit"):
    return {"outcome": "failed", "nonce": nonce, "context_digest": context,
            "error": {"code": code, "message": message}}


# --- setting and real service composition ---------------------------------------------

def test_member_cli_defaults_off_and_refuses_before_any_write(platform):
    """The conftest `Platform` is the real local coordinator: default off, then on."""
    platform.scheduler.stop()
    assert Settings(catalog_path=platform.settings.catalog_path).member_cli_enabled is False
    assert platform.settings.member_cli_enabled is False
    workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
    job = _queued(platform, workspace.id, LOCAL)
    before = _snapshot(platform, workspace.id)
    with _client(platform) as client:
        refused = client.post(_claim(workspace.id))
        assert refused.status_code == 403 and refused.json()["detail"] == NOT_ENABLED
        assert _snapshot(platform, workspace.id) == before and presence_snapshot(platform) == {}
        platform.settings = replace(platform.settings, member_cli_enabled=True)
        allowed = client.post(_claim(workspace.id), json={})
        assert allowed.status_code == 200 and allowed.json()["job"]["job_id"] == job.id
    assert _row(platform, workspace.id)[1] == "claimed"
    assert list(presence_snapshot(platform)) == [(workspace.id, LOCAL)]


def test_two_real_workspaces_get_separate_member_services(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        a = platform.workspaces.create(name="A", slug="a", actor_id=LOCAL)
        b = platform.workspaces.create(name="B", slug="b", actor_id=LOCAL)
        runtime_a, runtime_b = platform.workspace(a.id), platform.workspace(b.id)
        assert runtime_a.member_jobs is not runtime_b.member_jobs
        assert runtime_a.session.path == platform.catalog.workspace_path(a.id)
        assert runtime_b.session.path == platform.catalog.workspace_path(b.id)
        assert runtime_a.session.path != runtime_b.session.path
        job_a = _queued(platform, a.id, LOCAL, context="ctx-a")
        job_b = _queued(platform, b.id, LOCAL, context="ctx-b", request_id="req-2")
        with _client(platform) as client:
            first = client.post(_claim(a.id))
            assert first.status_code == 200 and first.json()["job"]["job_id"] == job_a.id
            second = client.post(_claim(b.id))
            assert second.status_code == 200 and second.json()["job"]["job_id"] == job_b.id
            assert client.get(_job_route(b.id, job_a.id)).status_code == 409
            assert client.get(_job_route(a.id, job_b.id)).status_code == 409
        assert {row[0] for row in _snapshot(platform, a.id)[0]} == {job_a.id}
        assert {row[0] for row in _snapshot(platform, b.id)[0]} == {job_b.id}
        assert set(presence_snapshot(platform)) == {(a.id, LOCAL), (b.id, LOCAL)}
    finally:
        platform.close()


# --- real authentication surfaces ------------------------------------------------------

def test_github_session_needs_the_real_session_and_csrf_token(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="github",
                         github_client_id="fixture-id", github_client_secret="fixture-secret",
                         github_allowed_logins=("alice",), public_url="https://team.example")
    try:
        platform.catalog.ensure_user("github:1", "alice")
        workspace = platform.workspaces.create(name="Team", slug="team", actor_id="github:1")
        job = _queued(platform, workspace.id, "github:1")
        token = platform.catalog.create_session("github:1")
        before = _snapshot(platform, workspace.id)
        with _client(platform, base_url="https://team.example") as client:
            route = _claim(workspace.id)
            assert client.post(route).status_code == 401
            client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
            csrf = client.get("/v1/me").json()["csrf_token"]
            assert client.post(route).status_code == 403
            assert client.post(route, headers={"X-AI-Lab-CSRF": "forged"}).status_code == 403
            assert client.post(route, headers={"X-AI-Lab-CSRF": csrf,
                                               "Origin": "https://attacker.example"}).status_code == 403
            assert _snapshot(platform, workspace.id) == before and presence_snapshot(platform) == {}
            allowed = client.post(route, headers={"X-AI-Lab-CSRF": csrf})
            assert allowed.status_code == 200 and allowed.json()["job"]["job_id"] == job.id
        assert list(presence_snapshot(platform)) == [(workspace.id, "github:1")]
    finally:
        platform.close()


def test_forged_tailscale_identity_is_refused_by_the_real_transport_gate(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="tailscale",
                         tailscale_allowed_logins=(TS_OWNER, TS_MEMBER), tailscale_owner_login=TS_OWNER,
                         public_url=TAILNET)
    try:
        owned = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(owned.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        job = _queued(platform, owned.id, TS_MEMBER_ID)
        route = _claim(owned.id)
        forged = {"tailscale-user-login": TS_MEMBER}
        before = _snapshot(platform, owned.id)
        with _client(platform, base_url=TAILNET, client=("192.0.2.1", 50000)) as remote:
            assert remote.post(route, headers=forged).status_code == 403
        with _client(platform, base_url=TAILNET) as client:
            assert client.post(route, headers={**forged, "Host": "127.0.0.1:8780"}).status_code == 400
            assert client.post(route, headers={"tailscale-user-login": "outsider@example.com"}).status_code == 403
            assert _snapshot(platform, owned.id) == before and presence_snapshot(platform) == {}
            allowed = client.post(route, headers=forged)
            assert allowed.status_code == 200 and allowed.json()["job"]["job_id"] == job.id
    finally:
        platform.close()


def test_writer_revoked_between_claim_and_result_is_refused(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True, auth_mode="tailscale",
                         tailscale_allowed_logins=(TS_OWNER, TS_MEMBER), tailscale_owner_login=TS_OWNER,
                         public_url=TAILNET)
    try:
        owned = platform.workspaces.create(name="Shared", slug="shared", actor_id=TS_OWNER_ID)
        platform.catalog.grant(owned.id, TS_OWNER_ID, TS_MEMBER_ID, "member")
        job = _queued(platform, owned.id, TS_MEMBER_ID)
        login = {"tailscale-user-login": TS_MEMBER}
        with _client(platform, base_url=TAILNET) as client:
            claimed = client.post(_claim(owned.id), headers=login)
            assert claimed.status_code == 200 and claimed.json()["job"]["job_id"] == job.id
            nonce = claimed.json()["job"]["lease_nonce"]
            after_claim = _snapshot(platform, owned.id)
            with sqlite3.connect(platform.settings.catalog_path) as connection:
                connection.execute("DELETE FROM workspace_members WHERE workspace_id=? AND user_id=?",
                                   (owned.id, TS_MEMBER_ID))
                connection.commit()
            assert client.post(_job_route(owned.id, job.id, "result"), headers=login,
                               json=_done_body(nonce)).status_code == 404
            assert client.post(_claim(owned.id), headers=login).status_code == 404
        assert _snapshot(platform, owned.id) == after_claim
        assert _row(platform, owned.id)[1] == "claimed"
    finally:
        platform.close()


# --- body allowlists -------------------------------------------------------------------

def test_unknown_and_unsafe_body_fields_are_refused_before_any_service_call(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        calls = []

        def _counted(name, original):
            def wrapper(*args, **kwargs):
                calls.append(name)
                return original(*args, **kwargs)
            return wrapper

        for name in ("claim", "heartbeat", "submit_result", "submit_failure", "confirm_cancel"):
            monkeypatch.setattr(MemberJobService, name, _counted(name, getattr(MemberJobService, name)))
        before = _snapshot(platform, workspace.id)
        with _client(platform) as client:
            rejected = [
                client.post(_claim(workspace.id), json={"actor_id": LOCAL}),
                client.post(_claim(workspace.id), json={"workspace_id": workspace.id}),
                client.post(_claim(workspace.id), json={"executable": "C:/cli.exe"}),
                client.post(_claim(workspace.id), content=json.dumps(["not", "an", "object"])),
                client.post(_job_route(workspace.id, job.id, "heartbeat"),
                            json={"nonce": "n", "executable": "C:/cli.exe"}),
                client.post(_job_route(workspace.id, job.id, "result"), json={**_done_body("n"), "cmd": "run"}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_done_body("n"), "workspace_id": workspace.id}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_done_body("n"), "outcome": "exploded"}),
                client.post(_job_route(workspace.id, job.id, "result"), json={"nonce": "n"}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_failed_body("n"), "error": {"code": "cli_exit", "cmd": "run"}}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_failed_body("n"), "error": ["not", "an", "object"]}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_failed_body("n"), "error": {"code": "CLI EXIT"}}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={**_failed_body("n"), "error": {"message": "no code"}}),
                client.post(_job_route(workspace.id, job.id, "result"),
                            json={"outcome": "cancelled", "nonce": "n", "payload": {}}),
            ]
        assert [response.status_code for response in rejected] == [400] * len(rejected)
        assert calls == []
        assert _snapshot(platform, workspace.id) == before and presence_snapshot(platform) == {}
    finally:
        platform.close()


def test_oversize_raw_and_chunked_bodies_are_refused_before_the_service_call(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        calls = []
        original = MemberJobService.submit_result

        def counted(*args, **kwargs):
            calls.append("submit_result")
            return original(*args, **kwargs)

        monkeypatch.setattr(MemberJobService, "submit_result", counted)
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            before = _snapshot(platform, workspace.id)
            big = json.dumps(_done_body(nonce, text="x" * (300 * 1024)))
            assert len(big.encode("utf-8")) > 256 * 1024
            assert client.post(_job_route(workspace.id, job.id, "result"), content=big).status_code == 413

            def chunks():
                for index in range(0, len(big), 8192):
                    yield big[index:index + 8192].encode("utf-8")

            assert client.post(_job_route(workspace.id, job.id, "result"), content=chunks()).status_code == 413
        assert calls == []
        assert _snapshot(platform, workspace.id) == before
    finally:
        platform.close()


# --- worker receipts -------------------------------------------------------------------

def test_claim_heartbeat_done_receipt_and_pure_reads(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        with _client(platform) as client:
            claimed = client.post(_claim(workspace.id), json={})
            assert claimed.status_code == 200
            nonce = claimed.json()["job"]["lease_nonce"]
            assert claimed.json()["job"]["context_digest"] == "ctx-1"
            after_claim = _snapshot(platform, workspace.id)
            assert client.post(_claim(workspace.id)).json() == {"job": None}
            presence = dict(presence_snapshot(platform))
            assert list(presence) == [(workspace.id, LOCAL)]
            status = client.get(_job_route(workspace.id, job.id))
            assert status.status_code == 200
            assert status.json()["state"] == "claimed" and "lease_nonce" not in status.json()
            assert client.get(f"/v1/workspaces/{workspace.id}/events").status_code == 200
            assert _snapshot(platform, workspace.id) == after_claim
            assert presence_snapshot(platform) == presence
            beat = client.post(_job_route(workspace.id, job.id, "heartbeat"), json={"nonce": nonce})
            assert beat.status_code == 200 and beat.json()["cancel_requested"] is False
            first = client.post(_job_route(workspace.id, job.id, "result"), json=_done_body(nonce))
            assert first.status_code == 200 and first.json()["replayed"] is False
            done = _snapshot(platform, workspace.id)
            replay = client.post(_job_route(workspace.id, job.id, "result"), json=_done_body(nonce))
            assert replay.status_code == 200 and replay.json()["replayed"] is True
            assert replay.json()["result_digest"] == first.json()["result_digest"]
            conflict = client.post(_job_route(workspace.id, job.id, "result"),
                                   json=_done_body(nonce, text="tampered"))
            assert conflict.status_code == 409
            assert _snapshot(platform, workspace.id) == done
        assert _events(platform, workspace.id) == ["member_stage_job.queued", "member_stage_job.done"]
        assert set(presence_snapshot(platform)) == {(workspace.id, LOCAL)}
    finally:
        platform.close()


def test_failed_receipt_quarantines_once_and_keeps_raw_worker_text_out(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        secret = "fixture-secret-value-12345"
        raw = f"Traceback\n File \"C:/secret/token.py\"\n api_key={secret}"
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            first = client.post(_job_route(workspace.id, job.id, "result"),
                                json=_failed_body(nonce, message=raw))
            assert first.status_code == 200
            receipt = first.json()
            assert receipt["state"] == "quarantined" and receipt["replayed"] is False
            assert receipt["code"] == "cli_exit" and receipt["hint"] == FAILURE_HINTS["cli_exit"]
            assert secret not in first.text and "Traceback" not in first.text
            stored = _row(platform, workspace.id)
            assert stored[1] == "quarantined" and stored[6] == failure_text("cli_exit")
            assert stored[4] == receipt["result_digest"] and stored[5]
            assert secret not in json.dumps(stored)
            assert _events(platform, workspace.id) == ["member_stage_job.queued",
                                                       "member_stage_job.quarantined"]
            assert secret not in json.dumps(_event_rows(platform, workspace.id))
            failed = _snapshot(platform, workspace.id)
            assert client.post(_claim(workspace.id)).json() == {"job": None}
            replay = client.post(_job_route(workspace.id, job.id, "result"),
                                 json=_failed_body(nonce, message=raw))
            assert replay.status_code == 200 and replay.json()["replayed"] is True
            assert replay.json()["result_digest"] == receipt["result_digest"]
            assert _snapshot(platform, workspace.id) == failed
            conflict = client.post(_job_route(workspace.id, job.id, "result"),
                                   json=_failed_body(nonce, message=f"{raw}."))
            assert conflict.status_code == 409
            assert _snapshot(platform, workspace.id) == failed
        assert "member_stage_job.done" not in _events(platform, workspace.id)
    finally:
        platform.close()


def test_unknown_failure_codes_and_oversize_messages_write_nothing(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        calls = []
        original = MemberJobService.submit_failure

        def counted(*args, **kwargs):
            calls.append("submit_failure")
            return original(*args, **kwargs)

        monkeypatch.setattr(MemberJobService, "submit_failure", counted)
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            before = _snapshot(platform, workspace.id)
            for body in (_failed_body(nonce, code="exploded"), _failed_body(nonce, code="cli_exit\n"),
                         _failed_body(nonce, code="cli_exit "), _failed_body(nonce, code=""),
                         _failed_body(nonce, message="x" * 513),
                         {**_failed_body(nonce), "error": {"code": "cli_exit", "message": "ok", "extra": 1}}):
                assert client.post(_job_route(workspace.id, job.id, "result"), json=body).status_code == 400
        assert calls == []
        assert _snapshot(platform, workspace.id) == before
        assert _events(platform, workspace.id) == ["member_stage_job.queued"]
    finally:
        platform.close()


def test_credential_bearing_result_is_refused_before_anything_is_persisted(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        key = "-----BEGIN RSA PRIVATE KEY-----"
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            before = _snapshot(platform, workspace.id)
            leaked = client.post(_job_route(workspace.id, job.id, "result"),
                                 json=_done_body(nonce, text=f"my key is {key}"))
            assert leaked.status_code == 409 and key not in leaked.text
            for content in (f"key = '{key}'", "api_key=fixture-secret-value-12345"):
                body = _done_body(nonce)
                body["payload"]["files"] = {"proposal.py": base64.b64encode(content.encode()).decode()}
                assert client.post(_job_route(workspace.id, job.id, "result"), json=body).status_code == 409
            assert _snapshot(platform, workspace.id) == before
            assert _events(platform, workspace.id) == ["member_stage_job.queued"]
            accepted = _done_body(nonce, text="diff --git a/x b/x")
            accepted["payload"]["files"] = {"proposal.py": base64.b64encode(b"print('ok')").decode()}
            done = client.post(_job_route(workspace.id, job.id, "result"), json=accepted)
            assert done.status_code == 200 and done.json()["state"] == "done"
        assert _events(platform, workspace.id) == ["member_stage_job.queued", "member_stage_job.done"]
    finally:
        platform.close()


def test_failed_receipt_from_a_stale_claim_writes_nothing(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        _queued(platform, workspace.id, LOCAL)
        _queued(platform, workspace.id, LOCAL, request_id="req-2")
        past = "2000-01-01T00:00:00+00:00"
        with _client(platform) as client:
            lapsed = client.post(_claim(workspace.id)).json()["job"]
            expired = client.post(_claim(workspace.id)).json()["job"]
            _mutate(platform, workspace.id, "UPDATE member_stage_jobs SET leased_until=? WHERE id=?",
                    (past, lapsed["job_id"]))
            _mutate(platform, workspace.id, "UPDATE member_stage_jobs SET deadline_at=? WHERE id=?",
                    (past, expired["job_id"]))
            before = _snapshot(platform, workspace.id)
            assert client.post(_job_route(workspace.id, lapsed["job_id"], "result"),
                               json=_failed_body(lapsed["lease_nonce"])).status_code == 409
            assert client.post(_job_route(workspace.id, expired["job_id"], "result"),
                               json=_failed_body(expired["lease_nonce"])).status_code == 409
            assert _snapshot(platform, workspace.id) == before
            assert [row[1] for row in before[0]] == ["claimed", "claimed"]
        service = platform.workspace(workspace.id).member_jobs
        assert sorted(service.quarantine_expired(now=datetime.now(timezone.utc))) == sorted(
            [lapsed["job_id"], expired["job_id"]])
        assert [row[1] for row in _snapshot(platform, workspace.id)[0]] == ["quarantined", "quarantined"]
    finally:
        platform.close()


def test_cancel_stop_ack_is_recorded_once_and_replays_without_a_second_event(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        service = platform.workspace(workspace.id).member_jobs
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            requested = service.request_cancel(job_id=job.id, workspace_id=workspace.id,
                                               actor_id=LOCAL, now=datetime.now(timezone.utc))
            assert requested == {"state": "cancelling", "proven_unsent": False}
            ack = client.post(_job_route(workspace.id, job.id, "result"),
                              json={"outcome": "cancelled", "nonce": nonce})
            assert ack.status_code == 200
            assert ack.json() == {"state": "cancelled", "replayed": False, "confirmed": True}
            cancelled = _snapshot(platform, workspace.id)
            replay = client.post(_job_route(workspace.id, job.id, "result"),
                                 json={"outcome": "cancelled", "nonce": nonce})
            assert replay.status_code == 200 and replay.json()["replayed"] is True
            assert _snapshot(platform, workspace.id) == cancelled
            forged = client.post(_job_route(workspace.id, job.id, "result"),
                                 json={"outcome": "cancelled", "nonce": "forged"})
            assert forged.status_code == 409
            assert _snapshot(platform, workspace.id) == cancelled
        assert _events(platform, workspace.id) == ["member_stage_job.queued",
                                                   "member_stage_job.cancel_requested",
                                                   "member_stage_job.cancelled"]
    finally:
        platform.close()


# --- boundaries ------------------------------------------------------------------------

def test_member_job_requests_never_launch_a_process_or_open_a_socket(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        assert platform.agent_runtime_descriptor()["configured"] is False

        def _refuse_process(*args, **kwargs):
            raise AssertionError("a member job request must not launch a process")

        def _refuse_connect(*args, **kwargs):
            raise AssertionError("a member job request must not open a network connection")

        monkeypatch.setattr(subprocess, "Popen", _refuse_process)
        monkeypatch.setattr(socket, "create_connection", _refuse_connect)
        with pytest.raises(AssertionError):
            subprocess.Popen(["cmd"])
        with pytest.raises(AssertionError):
            socket.create_connection(("127.0.0.1", 9))

        workspace = platform.workspaces.create(name="Local", slug="local", actor_id=LOCAL)
        job = _queued(platform, workspace.id, LOCAL)
        with _client(platform) as client:
            nonce = client.post(_claim(workspace.id)).json()["job"]["lease_nonce"]
            assert client.post(_job_route(workspace.id, job.id, "heartbeat"),
                               json={"nonce": nonce}).status_code == 200
            assert client.post(_job_route(workspace.id, job.id, "result"),
                               json=_failed_body(nonce)).status_code == 200
        assert _row(platform, workspace.id)[1] == "quarantined"
    finally:
        platform.close()


def test_routes_inherit_the_real_actor_dependency(tmp_path, monkeypatch):
    platform = _platform(tmp_path, monkeypatch, member_cli_enabled=True)
    try:
        routes = _flatten(create_app(platform=platform))
        member = {route.path: route for route in routes if "member-jobs" in getattr(route, "path", "")}
        assert set(member) == set(MEMBER_PATHS)
        for route in member.values():
            calls = {dependency.call for dependency in route.dependant.dependencies}
            assert actor in calls or any(getattr(call, "__name__", "") == "actor" for call in calls)
    finally:
        platform.close()
