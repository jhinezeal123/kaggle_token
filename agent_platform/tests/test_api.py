from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from agent_platform.apps.api.auth import GitHubIdentity, SESSION_COOKIE
from agent_platform.apps.api.main import create_app, event_frame
from agent_platform.domain.entities import utcnow
from agent_platform.tests.conftest import platform
from .test_sqlite import setup_experiment


def client_for(platform, **kwargs):
    return TestClient(create_app(platform=platform), base_url="http://127.0.0.1", client=("127.0.0.1", 50000), **kwargs)


def test_api_workspace_scope_identity_and_restart(platform):
    with client_for(platform) as client:
        health = client.get("/health").json()
        assert health["scheduler_running"] is True
        assert health["execution_enabled"] is True
        assert client.get("/v1/me").json()["id"] == "local-user"
        # Client-supplied identity cannot spoof ownership.
        assert client.post("/v1/workspaces", json={"name": "A", "slug": "a", "actor_id": "admin"}).status_code == 422
        a = client.post("/v1/workspaces", json={"name": "A", "slug": "a"}).json()
        b = client.post("/v1/workspaces", json={"name": "B", "slug": "b"}).json()
        assert a["created_by"] == "local-user"
        prefix = f"/v1/workspaces/{a['id']}"
        experiment = client.post(prefix + "/experiments", json={
            "name": "Baseline", "objective": "Smoke", "code_ref": "commit", "notebook_path": "fixture.ipynb",
        }).json()
        launch = prefix + f"/experiments/{experiment['id']}/runs"
        runtime=platform.workspace(a["id"])
        def durable_counts():
            with runtime.session.connection() as db:
                return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("runs","jobs","events"))
        before=durable_counts()
        missing=client.post(launch,json={"provider":"local"})
        assert missing.status_code==422 and "no executable local recipe" in missing.json()["detail"]
        assert durable_counts()==before
        supported = client.post(prefix + "/experiments", json={
            "name": "CPU baseline", "objective": "Smoke", "code_ref": "local:training.linear_synthetic",
            "config": {"recipe":"training.linear_synthetic","run_config":{"steps":200,"step_delay_seconds":0.02}},
        }).json()
        before_unsupported=durable_counts()
        supported_launch=prefix+f"/experiments/{supported['id']}/runs"
        unsupported=client.post(supported_launch,json={"provider":"kaggle"})
        assert unsupported.status_code==422 and "exact account_ref" in unsupported.json()["detail"].lower()
        assert durable_counts()==before_unsupported
        # Keep this event cursor assertion deterministic; run execution is covered below by
        # the dedicated queue/runner integration checks, and this test only checks API paging.
        platform.scheduler.stop()
        launch=supported_launch
        r = client.post(launch, json={"provider": "local"}, headers={"Idempotency-Key": "launch-1"})
        assert r.status_code == 202
        run = r.json()
        assert run["requested_by"] == "local-user"
        assert client.post(launch, json={"provider": "local"}, headers={"Idempotency-Key": "launch-1"}).json()["id"] == run["id"]
        assert client.get(f"/v1/workspaces/{b['id']}/runs/{run['id']}").status_code == 404
        detail = prefix + f"/runs/{run['id']}"
        assert client.post(detail + "/comments", json={"body": "subset only"}).status_code == 201
        assert client.post(detail + "/cancel").json()["status"] == "CANCEL_REQUESTED"
        events = client.get(prefix + "/events").json()
        cursor = events[-2]["sequence"]
        after=client.get(prefix + f"/events?after_sequence={cursor}").json()
        assert after and after[-1]["sequence"]==events[-1]["sequence"] and all(event["sequence"]>cursor for event in after)
        run_events=client.get(prefix+f"/events?aggregate_id={run['id']}&limit=100").json()
        assert run_events and all(event["aggregate_id"]==run["id"] for event in run_events)
        assert all(event["sequence"]>run_events[0]["sequence"] for event in client.get(prefix+f"/events?aggregate_id={run['id']}&after_sequence={run_events[0]['sequence']}&limit=100").json())
        assert client.get(prefix + "/events/stream", headers={"Last-Event-ID": "bad"}).status_code == 404
    # A new HTTP application process sees persisted records, without opening a worker.
    with client_for(platform) as restarted:
        assert restarted.get(detail + "/comments").json()[0]["body"] == "subset only"
        assert len(restarted.get("/v1/workspaces").json()) == 2


def test_local_identity_rejects_remote_and_cross_origin_requests(platform):
    remote = TestClient(create_app(platform=platform), base_url="http://127.0.0.1", client=("192.0.2.1", 50000))
    with remote:
        assert remote.get("/v1/me").status_code == 403
    with client_for(platform) as client:
        assert client.get("/v1/me", headers={"Origin": "https://attacker.example"}).status_code == 403
        assert client.get("/v1/me", headers={"Host": "attacker.example"}).status_code == 400


def team_settings(platform):
    return replace(platform.settings, auth_mode="github", github_client_id="fixture-id",
                   github_client_secret="fixture-secret", github_allowed_logins=("alice",), public_url="https://team.example")


def test_team_session_csrf_rbac_and_cancel_ownership(platform):
    ws, rt, exp = setup_experiment(platform)
    owner_run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    platform.catalog.ensure_user("github:1", "alice")
    platform.catalog.grant(ws.id, "local-user", "github:1", "viewer")
    platform.settings = team_settings(platform)
    with TestClient(create_app(platform=platform), base_url="https://team.example") as client:
        assert client.get("/v1/workspaces").status_code == 401
        token = platform.catalog.create_session("github:1")
        client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
        identity = client.get("/v1/me").json()
        csrf = {"X-AI-Lab-CSRF": identity["csrf_token"]}
        route = f"/v1/workspaces/{ws.id}/runs/{owner_run.id}"
        assert client.get(route).status_code == 200
        assert client.post(route + "/comments", json={"body": "x"}).status_code == 403
        assert client.post(route + "/comments", json={"body": "x"}, headers=csrf).status_code == 403
        platform.catalog.grant(ws.id, "local-user", "github:1", "member")
        assert client.post(route + "/comments", json={"body": "x"}, headers=csrf).status_code == 201
        assert client.post(route + "/cancel", headers=csrf).status_code == 403
        assert client.post(route + "/comments", json={"body": "x"}, headers={**csrf, "Origin": "https://attacker.example"}).status_code == 403
        client.post("/auth/logout", headers=csrf, follow_redirects=False)
        assert client.get("/v1/me").status_code == 401


def test_oauth_pkce_one_use_state_secure_cookie_and_access_policy(platform):
    platform.settings = team_settings(platform)
    observed = []
    def github(request):
        observed.append(request)
        if request.url.path == "/login/oauth/access_token":
            body = parse_qs(request.content.decode())
            assert body["code_verifier"][0]
            assert body["redirect_uri"] == ["https://team.example/auth/github/callback"]
            return httpx.Response(200, json={"access_token": "fixture-access-token"})
        assert request.headers["authorization"] == "Bearer fixture-access-token"
        return httpx.Response(200, json={"id": 1, "login": "alice"})
    identity = GitHubIdentity(platform.settings, transport=httpx.MockTransport(github))
    app = create_app(platform=platform, github_identity=identity)
    with TestClient(app, base_url="https://team.example") as client:
        redirect = client.get("/auth/github/start", follow_redirects=False)
        query = parse_qs(urlsplit(redirect.headers["location"]).query)
        state = query["state"][0]
        assert query["code_challenge_method"] == ["S256"] and len(query["code_challenge"][0]) == 43
        assert client.get("/auth/github/callback", params={"code": "fixture", "state": "wrong"}).status_code == 400
        callback = client.get("/auth/github/callback", params={"code": "fixture", "state": state}, follow_redirects=False)
        assert callback.status_code == 307
        assert "HttpOnly" in callback.headers["set-cookie"] and "Secure" in callback.headers["set-cookie"]
        assert client.get("/v1/me").json()["id"] == "github:1"
        assert platform.catalog.consume_oauth_flow(state) is None
        assert len(observed) == 2
    assert not any("fixture-access-token" in str(row) for row in platform.catalog.list())
    denied = GitHubIdentity(replace(platform.settings, github_allowed_logins=("bob",)), transport=httpx.MockTransport(github))
    with pytest.raises(PermissionError):
        denied.exchange("fixture", "verifier")


def test_expired_team_session_and_oauth_state_are_rejected(platform):
    from datetime import timedelta
    from contextlib import closing
    from agent_platform.infrastructure.persistence.session import connect, transaction
    platform.catalog.create_oauth_flow("expired-flow", "verifier")
    token = platform.catalog.create_session("local-user")
    with closing(connect(platform.catalog.path)) as conn, transaction(conn):
        conn.execute("UPDATE oauth_flows SET expires_at=?", ((utcnow() - timedelta(seconds=1)).isoformat(),))
        conn.execute("UPDATE sessions SET expires_at=?", ((utcnow() - timedelta(seconds=1)).isoformat(),))
    assert platform.catalog.consume_oauth_flow("expired-flow") is None
    assert platform.catalog.session(token) is None


def test_event_frame_contains_resume_cursor_and_json(platform):
    ws, rt, _ = setup_experiment(platform)
    event = rt.events.list(ws.id)[0]
    frame = event_frame(event)
    assert frame.startswith(f"id: {event.sequence}\nevent: update\ndata: ")
    assert event.id in frame and frame.endswith("\n\n")
