"""Scoped HTTP cases for the member-local stage job routes (phase 2b, production composition)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agent_platform.apps.api.auth import Actor, actor
from agent_platform.apps.api.member_jobs import WRITE_ROLES, presence_snapshot, router
from agent_platform.application.member_job_service import MemberJobService
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect

WS = "ws-1"
OTHER_WS = "ws-other"
OWNER = "owner-1"
OTHER = "member-b"
PATHS = ("/v1/workspaces/{workspace_id}/member-jobs/claim",
         "/v1/workspaces/{workspace_id}/member-jobs/{job_id}",
         "/v1/workspaces/{workspace_id}/member-jobs/{job_id}/heartbeat",
         "/v1/workspaces/{workspace_id}/member-jobs/{job_id}/result")


def build(tmp_path, *, enabled=True, roles=None, who=OWNER):
    path = tmp_path / "workspaces" / "ws.sqlite3"
    migration = connect(path)
    migrate_workspace(migration, 12)
    migration.close()
    session = SQLiteSession(path, WS)
    store = SqliteMemberJobsStore(session)
    service = MemberJobService(session, store)
    mapping = roles if roles is not None else {OWNER: "member", OTHER: "member"}

    def authorize(workspace_id, actor_id, *, write=False, owner=False):
        if workspace_id != WS:
            raise HTTPException(status_code=404, detail="workspace not found")
        role = mapping.get(actor_id)
        if not role:
            raise HTTPException(status_code=404, detail="workspace not found")
        if write and role not in WRITE_ROLES:
            raise HTTPException(status_code=403, detail="Workspace role does not permit this action")
        return role

    platform = SimpleNamespace(settings=SimpleNamespace(member_cli_enabled=enabled),
                               catalog=SimpleNamespace(authorize=authorize),
                               workspace=lambda workspace_id: SimpleNamespace(
                                   session=session, member_jobs=service))
    app = FastAPI()
    app.include_router(router())
    app.state.platform = platform
    app.dependency_overrides[actor] = lambda: Actor(who, "csrf-token")
    presence_snapshot().clear()
    return path, store, service, TestClient(app), app


def rows(path, sql, args=()):
    connection = connect(path)
    try:
        return [tuple(row) for row in connection.execute(sql, args)]
    finally:
        connection.close()


def snapshot(path):
    return (rows(path, "SELECT id,state,lease_nonce,result_digest,updated_at FROM member_stage_jobs"),
            rows(path, "SELECT event_type FROM events ORDER BY sequence"))


def open_job(service, assignee=OWNER, context="ctx-1"):
    return service.open_stage(workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=assignee,
                              prompt='{"role":"coder"}', context_digest=context,
                              deadline_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                              now=datetime.now(timezone.utc))


def result_body(nonce, text="the diff", context="ctx-1", files=None):
    return {"nonce": nonce, "context_digest": context,
            "payload": {"role": "coder", "text": text, "files": files or {}}}


def test_disabled_mode_refuses_before_any_mutation(tmp_path):
    path, _, _, client, _ = build(tmp_path, enabled=False)
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/claim").status_code == 403
    assert client.get(f"/v1/workspaces/{WS}/member-jobs/whatever").status_code == 403
    assert presence_snapshot() == {}
    assert snapshot(path) == ([], [])


def test_non_writer_role_is_refused_without_writes(tmp_path):
    path, _, service, client, _ = build(tmp_path, roles={OWNER: "viewer"})
    job = open_job(service)
    before = snapshot(path)
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/claim").status_code == 403
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/heartbeat",
                       json={"nonce": "x"}).status_code == 403
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result",
                       json=result_body("x")).status_code == 403
    assert snapshot(path) == before and presence_snapshot() == {}


def test_claim_heartbeat_result_replay_conflict_and_pure_get(tmp_path):
    path, _, service, client, _ = build(tmp_path)
    job = open_job(service)
    claimed = client.post(f"/v1/workspaces/{WS}/member-jobs/claim")
    assert claimed.status_code == 200
    payload = claimed.json()["job"]
    assert payload["job_id"] == job.id and payload["role"] == "coder"
    assert payload["context_digest"] == "ctx-1" and payload["lease_nonce"]
    assert (WS, OWNER) in presence_snapshot()
    nonce = payload["lease_nonce"]

    idle = client.post(f"/v1/workspaces/{WS}/member-jobs/claim")
    assert idle.status_code == 200 and idle.json() == {"job": None}
    assert (WS, OWNER) in presence_snapshot()

    beat = client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/heartbeat", json={"nonce": nonce})
    assert beat.status_code == 200 and beat.json()["cancel_requested"] is False

    after_claim = snapshot(path)
    status = client.get(f"/v1/workspaces/{WS}/member-jobs/{job.id}")
    assert status.status_code == 200
    visible = status.json()
    assert visible["state"] == "claimed" and visible["role"] == "coder"
    assert "lease_nonce" not in visible and "result_payload" not in visible
    assert snapshot(path) == after_claim

    first = client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result", json=result_body(nonce))
    assert first.status_code == 200 and first.json()["replayed"] is False
    replay = client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result", json=result_body(nonce))
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    conflict = client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result",
                           json=result_body(nonce, text="tampered"))
    assert conflict.status_code == 409
    done = [row for row in rows(path, "SELECT event_type FROM events") if row == ("member_stage_job.done",)]
    assert len(done) == 1


def test_cross_actor_and_cross_workspace_are_refused(tmp_path):
    path, _, service, client, _ = build(tmp_path, who=OTHER)
    job = open_job(service, assignee=OWNER)
    before = snapshot(path)
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/claim").json() == {"job": None}
    assert (WS, OTHER) in presence_snapshot()
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/heartbeat",
                       json={"nonce": "forged"}).status_code == 409
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result",
                       json=result_body("forged")).status_code == 409
    assert client.get(f"/v1/workspaces/{WS}/member-jobs/{job.id}").status_code == 409
    assert snapshot(path) == before
    assert client.post(f"/v1/workspaces/{OTHER_WS}/member-jobs/claim").status_code == 404


def test_oversize_raw_body_is_rejected_before_mutation(tmp_path):
    path, _, service, client, _ = build(tmp_path)
    job = open_job(service)
    nonce = client.post(f"/v1/workspaces/{WS}/member-jobs/claim").json()["job"]["lease_nonce"]
    before = snapshot(path)
    big = json.dumps(result_body(nonce, text="x" * (300 * 1024)))
    assert len(big.encode("utf-8")) > 256 * 1024
    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result", content=big).status_code == 413

    def chunks():
        for index in range(0, len(big), 8192):
            yield big[index:index + 8192].encode("utf-8")

    assert client.post(f"/v1/workspaces/{WS}/member-jobs/{job.id}/result", content=chunks()).status_code == 413
    assert snapshot(path) == before


def test_routes_inherit_the_existing_actor_dependency(tmp_path):
    _, _, _, _, app = build(tmp_path)
    paths = {route.path for route in app.routes if route.path.startswith("/v1/workspaces/")}
    assert paths == set(PATHS)
    for route in app.routes:
        if route.path in PATHS:
            calls = {dependency.call for dependency in route.dependant.dependencies}
            assert actor in calls or any(getattr(call, "__name__", "") == "actor" for call in calls)