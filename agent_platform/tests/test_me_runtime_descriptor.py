"""The additive `/v1/me` runtime descriptor and the one coordinator runtime decision.

Everything here runs against real settings, real adapters and a real temporary SQLite catalog. The
only child process any of these tests may start is the owned local Python stdio fixture imported
from the BYO profile suite; no vendor CLI, provider, token or network path is touched.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

import agent_platform.apps.bootstrap as bootstrap
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.infrastructure.agent_runtime import CodexCliRuntime

from agent_platform.tests.test_agent_cli_profile import (
    _client, _fixture, _prepared_workspace, _receipt_lines, _running_platform, _settings,
)

DESCRIPTOR_KEYS = {"profile", "kind", "configured", "owner_allowed", "max_minutes", "max_repairs",
                   "unavailable_reason"}
OWNER_LOGIN, MEMBER_LOGIN, VIEWER_LOGIN = "owner@example.com", "member@example.com", "viewer@example.com"


def _shared_settings(tmp_path, script, receipts):
    """Real shared-mode settings whose only resolved runtime is the owned local fixture."""
    return Settings(
        catalog_path=tmp_path / "catalog.sqlite3", auth_mode="tailscale",
        tailscale_allowed_logins=(OWNER_LOGIN, MEMBER_LOGIN, VIEWER_LOGIN),
        tailscale_owner_login=OWNER_LOGIN, public_url="https://pc.tailnet.ts.net",
        agent_cli_enabled=True, agent_cli_executable=sys.executable, agent_cli_profile="team-cli",
        agent_cli_args=(str(script), "--mode", "ok", "--receipt", str(receipts)))


def _me(client, login=None, **extra):
    headers = {"Tailscale-User-Login": login} if login else {}
    response = client.get("/v1/me", headers=headers, **extra)
    assert response.status_code == 200, response.text
    return response.json()


def test_empty_coordinator_reports_a_truthful_disabled_descriptor(tmp_path, monkeypatch):
    # Non-default Codex caps with every profile disabled: nothing resolves, so the configured caps
    # stay in force instead of drifting to the BYO defaults, and the reason is a real "disabled".
    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3", codex_max_minutes=6, codex_max_repairs=2)
    assert (settings.agent_cli_max_minutes, settings.agent_cli_max_repairs) == (5, 0)
    with _running_platform(settings, monkeypatch) as platform:
        with _client(platform) as client:
            workspaces = client.get("/v1/workspaces")
            body = _me(client)
    assert workspaces.status_code == 200 and workspaces.json() == []      # truthful empty bootstrap
    assert set(body["runtime"]) == DESCRIPTOR_KEYS
    assert body["runtime"] == {"profile": None, "kind": None, "configured": False, "owner_allowed": True,
                               "max_minutes": 6, "max_repairs": 2, "unavailable_reason": "disabled"}
    assert body["capabilities"] == {"can_admin_accounts": True, "can_create_workspace": True}


def test_enabled_profile_without_a_resolved_executable_is_not_resolved(tmp_path, monkeypatch):
    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3", agent_cli_enabled=True,
                        agent_cli_executable=str(tmp_path / "missing" / "agent.exe"),
                        agent_cli_profile="team-cli", codex_max_minutes=6, codex_max_repairs=2)
    with _running_platform(settings, monkeypatch) as platform:
        with _client(platform) as client:
            runtime = _me(client)["runtime"]
    assert runtime["configured"] is False and runtime["unavailable_reason"] == "not_resolved"
    assert runtime["profile"] is None and runtime["kind"] is None
    assert (runtime["max_minutes"], runtime["max_repairs"]) == (6, 2)     # configured caps stay in force


def test_codex_resolution_is_projected_without_paths_and_with_codex_caps(tmp_path, monkeypatch):
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"")
    # The owner-approved Codex configuration is the built-in one: gpt-6-luna at max effort.
    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3", codex_cli_enabled=True,
                        codex_max_minutes=6, codex_max_repairs=2)
    monkeypatch.setattr(bootstrap, "_codex_profile",
                        lambda settings: (CodexCliRuntime(str(executable), settings.codex_model,
                                                          settings.codex_reasoning_effort), "codex-local"))
    with _running_platform(settings, monkeypatch) as platform:
        with _client(platform) as client:
            body = _me(client)
    assert body["runtime"]["profile"] == "codex-local" and body["runtime"]["kind"] == "cli"
    assert body["runtime"]["configured"] is True and body["runtime"]["unavailable_reason"] is None
    assert (body["runtime"]["max_minutes"], body["runtime"]["max_repairs"]) == (6, 2)
    projected = json.dumps(body["runtime"])
    for forbidden in (str(executable), "codex.exe", "gpt-6-luna", "executable", "argv", "env", "token",
                      "cookie", "session"):
        assert forbidden not in projected, forbidden


def test_one_resolution_is_reused_by_me_and_every_workspace(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    calls, composed = [], []
    real_resolve, real_compose = bootstrap._headless_profile, Platform.workspace

    def counting_resolve(settings):
        calls.append(1)
        return real_resolve(settings)

    def counting_compose(self, workspace_id):
        composed.append(workspace_id)
        return real_compose(self, workspace_id)

    monkeypatch.setattr(bootstrap, "_headless_profile", counting_resolve)
    monkeypatch.setattr(Platform, "workspace", counting_compose)
    settings = _settings(tmp_path, script, agent_cli_max_minutes=7, agent_cli_max_repairs=1,
                         codex_max_minutes=6, codex_max_repairs=2)
    with _running_platform(settings, monkeypatch) as platform:
        with _client(platform) as client:
            # Coordinator startup is the one resolution: BYO resolved, so its caps are the policy.
            assert len(calls) == 1
            first = _me(client)["runtime"]
            assert first["profile"] == "team-cli" and first["kind"] == "cli"
            assert (first["max_minutes"], first["max_repairs"]) == (7, 1)
            reads = len(composed)
            assert _me(client)["runtime"] == first and len(composed) == reads   # GET composes nothing
            one = platform.workspaces.create(name="One", slug=f"one-{uuid4().hex}", actor_id="local-user")
            two = platform.workspaces.create(name="Two", slug=f"two-{uuid4().hex}", actor_id="local-user")
            runtimes = [platform.workspace(item.id).research for item in (one, two)]
            assert len(calls) == 1                                    # neither workspace re-resolved
            assert runtimes[0].runtime is runtimes[1].runtime          # one shared, state-safe adapter
            assert runtimes[0].authorized_profile == runtimes[1].authorized_profile == "team-cli"
            assert (runtimes[0].max_minutes_cap, runtimes[0].max_repair_cap) == (7, 1)
            assert (runtimes[1].max_minutes_cap, runtimes[1].max_repair_cap) == (7, 1)
            shared = runtimes[0].runtime
            before = (shared.executable, shared.args, dict(shared.env or {}))
            # After startup no resolver is consulted again, for a GET or for a new workspace.
            def refuse(settings):
                raise AssertionError("the coordinator re-resolved after startup")

            monkeypatch.setattr(bootstrap, "_codex_profile", refuse)
            monkeypatch.setattr(bootstrap, "_headless_profile", refuse)
            assert _me(client)["runtime"]["configured"] is True
            assert platform.workspace(two.id).research.runtime is shared
            assert len(calls) == 1
            after = (shared.executable, shared.args, dict(shared.env or {}))
    assert before == after                                             # sharing leaked no state
    assert not _receipt_lines(receipts)                                # nothing was ever launched


def test_neutral_save_is_schema_valid_and_the_descriptor_caps_are_the_real_policy(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    with _running_platform(_settings(tmp_path, script, agent_cli_max_minutes=7, agent_cli_max_repairs=1,
                                     codex_max_minutes=6, codex_max_repairs=2), monkeypatch) as platform:
        workspace = platform.workspaces.create(name="Neutral", slug=f"neutral-{uuid4().hex}",
                                               actor_id="local-user")
        with _client(platform) as client:
            runtime = _me(client)["runtime"]
            assert (runtime["max_minutes"], runtime["max_repairs"]) == (7, 1)
            over = client.post(f"/v1/workspaces/{workspace.id}/requests",
                               json={"text": "one minute over", "task_kind": "EDA", "agent_profile": "",
                                     "runtime_kind": "", "budget": {"max_minutes": 8, "max_repair_attempts": 0},
                                     "autonomy": "propose_only"}, headers={"Idempotency-Key": "neutral-over"})
            assert over.status_code == 400 and "time budget cap" in over.json()["error"], over.text
            saved = client.post(f"/v1/workspaces/{workspace.id}/requests",
                                json={"text": "bounded neutral idea", "task_kind": "EDA", "agent_profile": "",
                                      "runtime_kind": "", "budget": {"max_minutes": 7, "max_repair_attempts": 0},
                                      "autonomy": "propose_only"}, headers={"Idempotency-Key": "neutral-ok"})
            assert saved.status_code == 202, saved.text
            created = saved.json()
            assert created["status"] == "WAITING_USER" and created.get("agent_sessions") in (None, [])
            durable = client.get(f"/v1/workspaces/{workspace.id}/requests/{created['id']}").json()
            assert durable["status"] == "WAITING_USER" and durable["agent_profile"] == ""
            assert "installed_cli_or_runtime_authorization" in durable["missing_items"]
            assert durable["required_action"] and not durable.get("agent_sessions")
            replay = client.post(f"/v1/workspaces/{workspace.id}/requests",
                                 json={"text": "bounded neutral idea", "task_kind": "EDA", "agent_profile": "",
                                       "runtime_kind": "", "budget": {"max_minutes": 7, "max_repair_attempts": 0},
                                       "autonomy": "propose_only"}, headers={"Idempotency-Key": "neutral-ok"})
            assert replay.status_code == 202 and replay.json()["id"] == created["id"]
    assert not _receipt_lines(receipts)                                # the composed runtime never ran


def test_shared_profile_is_coordinator_owner_only_on_both_routes(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    with _running_platform(_shared_settings(tmp_path, script, receipts), monkeypatch) as platform:
        owner = platform.workspaces.create(name="Shared", slug=f"shared-{uuid4().hex}",
                                           actor_id=tailscale_actor_id(OWNER_LOGIN))
        platform.catalog.grant(owner.id, tailscale_actor_id(OWNER_LOGIN), tailscale_actor_id(MEMBER_LOGIN), "member")
        platform.catalog.grant(owner.id, tailscale_actor_id(OWNER_LOGIN), tailscale_actor_id(VIEWER_LOGIN), "viewer")
        shared = {"text": "run the configured agent", "task_kind": "EDA", "agent_profile": "team-cli",
                  "runtime_kind": "cli"}
        neutral = {"text": "plain idea", "task_kind": "EDA"}
        with _client(platform, base_url="https://pc.tailnet.ts.net") as client:
            descriptors = {login: _me(client, login)["runtime"] for login in (OWNER_LOGIN, MEMBER_LOGIN, VIEWER_LOGIN)}
            # One decision, three identities: only the authority differs.
            policies = {json.dumps({key: value for key, value in item.items() if key != "owner_allowed"},
                                   sort_keys=True) for item in descriptors.values()}
            assert policies == {json.dumps({"profile": "team-cli", "kind": "cli", "configured": True,
                                            "max_minutes": 5, "max_repairs": 0,
                                            "unavailable_reason": None}, sort_keys=True)}
            assert {login: item["owner_allowed"] for login, item in descriptors.items()} == {
                OWNER_LOGIN: True, MEMBER_LOGIN: False, VIEWER_LOGIN: False}
            # A member never posts the shared profile: both agent routes refuse it before any launch.
            for route in ("requests", "commands"):
                refused = client.post(f"/v1/workspaces/{owner.id}/{route}", json=shared,
                                      headers={"Tailscale-User-Login": MEMBER_LOGIN,
                                               "Idempotency-Key": f"member-{route}"})
                assert refused.status_code == 403, refused.text
            # The same member may still save a neutral request, and a viewer may not write at all.
            allowed = client.post(f"/v1/workspaces/{owner.id}/requests", json=neutral,
                                  headers={"Tailscale-User-Login": MEMBER_LOGIN, "Idempotency-Key": "member-neutral"})
            assert allowed.status_code == 202, allowed.text
            assert allowed.json()["status"] == "WAITING_USER" and allowed.json()["agent_profile"] == ""
            viewer = client.post(f"/v1/workspaces/{owner.id}/requests", json=neutral,
                                 headers={"Tailscale-User-Login": VIEWER_LOGIN, "Idempotency-Key": "viewer-neutral"})
            assert viewer.status_code == 403, viewer.text
    assert not _receipt_lines(receipts)


def test_owner_shared_submission_runs_only_the_owned_python_fixture(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    with _running_platform(_settings(tmp_path, script), monkeypatch) as platform:
        workspace, _, body = _prepared_workspace(platform, slug=f"owner-shared-{uuid4().hex}")
        with _client(platform) as client:
            assert _me(client)["runtime"]["owner_allowed"] is True
            created = client.post(f"/v1/workspaces/{workspace.id}/requests", json=body,
                                  headers={"Idempotency-Key": f"owner-shared-{uuid4().hex}"})
            assert created.status_code == 202, created.text
            request = created.json()
            assert request["status"] == "PENDING" and request["agent_profile"] == "team-cli"
            done = client.get(f"/v1/workspaces/{workspace.id}/requests/{request['id']}").json()
            assert done["status"] == "SUCCEEDED", json.dumps(done, indent=2)
            assert {stage["stage"] for stage in done["stages"]} >= {"plan", "prepare_code", "check_code",
                                                                   "analysis"}
    lines = _receipt_lines(receipts)
    assert [line["stdin"]["role"] for line in lines] == ["planner", "coder", "analyst"]
    assert all(line["executable"] == str(Path(sys.executable).resolve()) for line in lines)
    assert all(Path(line["cwd"]).is_dir() for line in lines)


def test_invalid_runtime_settings_stay_construction_failures(tmp_path):
    catalog = tmp_path / "catalog.sqlite3"
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, codex_cli_enabled=True, agent_cli_enabled=True,
                 agent_cli_executable=sys.executable)
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, agent_cli_executable=sys.executable, agent_cli_profile="codex-local")
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, agent_cli_enabled=True, agent_cli_executable="relative/agent.exe")
