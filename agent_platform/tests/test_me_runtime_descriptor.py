"""The additive `/v1/me` runtime descriptor and the one coordinator runtime decision.

Everything here runs against real settings, real adapters and a real temporary SQLite catalog. The
only child process any of these tests may start is the owned local Python stdio fixture imported
from the BYO profile suite; no vendor CLI, provider, token or network path is touched.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

import agent_platform.apps.bootstrap as bootstrap
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.domain.events import DomainEvent
from agent_platform.infrastructure.agent_runtime import CodexCliRuntime
from agent_platform.infrastructure.persistence.repositories import EventStore
from agent_platform.infrastructure.persistence.session import SQLiteSession
from agent_platform.ports.errors import PermissionDeniedError

from agent_platform.tests.test_agent_cli_profile import (
    _EmptyInventory, _client, _fixture, _prepared_workspace, _receipt_lines, _running_platform,
    _settings,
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


def _isolated_platform(settings, monkeypatch):
    """A real Platform that has neither initialized nor taken a runtime decision yet."""
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    return Platform(settings)


def test_descriptor_projection_never_resolves_or_probes(tmp_path, monkeypatch):
    """A read-only projection of an un-decided coordinator resolves nothing and launches nothing."""
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    calls = []
    real_resolve = bootstrap.resolve_agent_runtime

    def counting_resolve(settings):
        calls.append(1)
        return real_resolve(settings)

    monkeypatch.setattr(bootstrap, "resolve_agent_runtime", counting_resolve)
    platform = _isolated_platform(_settings(tmp_path, script, codex_max_minutes=6,
                                            codex_max_repairs=2), monkeypatch)
    try:
        first = platform.agent_runtime_descriptor()
        second = platform.agent_runtime_descriptor()
    finally:
        platform.close()
    # No startup and no composed workspace: /v1/me reports the honest un-decided state, with the
    # configured policy caps, and the projection itself never became a resolution or probe path.
    assert first == second == {"profile": None, "kind": None, "configured": False,
                               "max_minutes": 6, "max_repairs": 2,
                               "unavailable_reason": "not_resolved"}
    assert calls == [] and not _receipt_lines(receipts)


def test_prestart_composition_decides_once_and_startup_reuses_it(tmp_path, monkeypatch):
    """Workspace before startup -> startup -> two more workspaces -> repeated freeze: one decision."""
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    calls = []
    real_resolve = bootstrap._headless_profile

    def counting_resolve(settings):
        calls.append(1)
        return real_resolve(settings)

    monkeypatch.setattr(bootstrap, "_headless_profile", counting_resolve)
    platform = _isolated_platform(_settings(tmp_path, script, agent_cli_max_minutes=7,
                                            agent_cli_max_repairs=1), monkeypatch)
    try:
        # A workspace composed before startup takes the one decision. Only the catalog is opened
        # first: `Platform.initialize()` -- i.e. coordinator startup -- has deliberately not run.
        platform.catalog.initialize()
        early = platform.workspaces.create(name="Early", slug=f"early-{uuid4().hex}", actor_id="local-user")
        early_research = platform.workspace(early.id).research
        assert calls == [1]
        decision_before_startup = platform.agent_runtime
        early_descriptor = platform.agent_runtime_descriptor()
        assert early_descriptor["profile"] == "team-cli" and early_descriptor["configured"] is True
        assert (early_descriptor["max_minutes"], early_descriptor["max_repairs"]) == (7, 1)

        # ... and startup + repeated freezes reuse that exact immutable object.
        platform.initialize()
        assert platform.freeze_agent_runtime() is decision_before_startup
        assert platform.freeze_agent_runtime() is decision_before_startup
        one = platform.workspaces.create(name="One", slug=f"one-{uuid4().hex}", actor_id="local-user")
        two = platform.workspaces.create(name="Two", slug=f"two-{uuid4().hex}", actor_id="local-user")
        runtimes = [platform.workspace(item.id).research for item in (early, one, two)]
        assert calls == [1]                                          # resolved exactly once, ever
        assert {id(item.runtime) for item in runtimes} == {id(decision_before_startup.runtime)}
        assert {item.authorized_profile for item in runtimes} == {"team-cli"}
        assert {(item.max_minutes_cap, item.max_repair_cap) for item in runtimes} == {(7, 1)}
        assert platform.agent_runtime is decision_before_startup
        assert platform.agent_runtime_descriptor() == early_descriptor
        # The served descriptor is the same decision the already-composed workspace uses.
        with _client(platform) as client:
            assert _me(client)["runtime"] == {**early_descriptor, "owner_allowed": True}
        # After the decision is taken no resolver may be consulted again, in any order of use.
        def refuse(settings):
            raise AssertionError("the coordinator re-resolved after its one decision")

        monkeypatch.setattr(bootstrap, "_codex_profile", refuse)
        monkeypatch.setattr(bootstrap, "_headless_profile", refuse)
        source = platform.agent_runtime
        platform.freeze_agent_runtime()
        assert platform.workspace(two.id).research.runtime is source.runtime
        with _client(platform) as client:
            assert _me(client)["runtime"]["configured"] is True
        assert calls == [1]
    finally:
        platform.close()
    assert not _receipt_lines(receipts)                              # nothing was ever launched


def test_concurrent_first_access_resolves_exactly_once(tmp_path, monkeypatch):
    """Eight simultaneous first users take one decision, not eight."""
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    calls = []
    real_resolve = bootstrap._headless_profile

    def slow_counting_resolve(settings):
        calls.append(1)
        time.sleep(0.05)                    # widen the window a lock-free implementation would lose
        return real_resolve(settings)

    monkeypatch.setattr(bootstrap, "_headless_profile", slow_counting_resolve)
    platform = _isolated_platform(_settings(tmp_path, script), monkeypatch)
    start = threading.Barrier(8)
    decisions: list[object] = []
    descriptors: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            start.wait(timeout=10)
            decisions.append(platform.agent_runtime)
            descriptors.append(platform.agent_runtime_descriptor())
        except BaseException as exc:                                  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(decisions) == len(descriptors) == 8
        assert {id(item) for item in decisions} == {id(decisions[0])}
        assert all(item == descriptors[0] for item in descriptors)
        assert calls == [1]
        assert descriptors[0]["profile"] == "team-cli" and descriptors[0]["configured"] is True
    finally:
        platform.close()
    assert not _receipt_lines(receipts)


def test_two_workspaces_share_one_runtime_without_cross_request_state(tmp_path, monkeypatch):
    """Two real research requests prove the shared adapter keeps request state per invocation."""
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    with _running_platform(_settings(tmp_path, script), monkeypatch) as platform:
        first, _, first_body = _prepared_workspace(platform, slug=f"scope-a-{uuid4().hex}")
        second, _, second_body = _prepared_workspace(platform, slug=f"scope-b-{uuid4().hex}")
        first_body = {**first_body, "text": "first workspace bounded change"}
        second_body = {**second_body, "text": "second workspace bounded change"}
        first_runtime = platform.workspace(first.id).research
        second_runtime = platform.workspace(second.id).research
        shared = first_runtime.runtime
        assert shared is second_runtime.runtime
        # The adapter holds configuration only: every per-request value is a local of run().
        assert set(vars(shared)) == {"executable", "args", "output_limit", "env"}
        before = (shared.executable, shared.args, dict(shared.env or {}), vars(shared)["output_limit"])
        with _client(platform) as client:
            created = {}
            for workspace, body in ((first, first_body), (second, second_body)):
                response = client.post(f"/v1/workspaces/{workspace.id}/requests", json=body,
                                       headers={"Idempotency-Key": f"scope-{workspace.id}"})
                assert response.status_code == 202, response.text
                created[workspace.id] = response.json()["id"]
            done = {workspace_id: client.get(f"/v1/workspaces/{workspace_id}/requests/{request_id}").json()
                    for workspace_id, request_id in created.items()}
        for workspace_id, record in done.items():
            assert record["status"] == "SUCCEEDED", json.dumps(record, indent=2)
            assert {stage["stage"] for stage in record["stages"]} >= {"plan", "prepare_code", "check_code",
                                                                     "analysis"}
            assert {item["role"] for item in record["agent_sessions"]} == {"planner", "coder", "analyst"}
        lines = _receipt_lines(receipts)
        assert len(lines) == 6                       # three roles in each of exactly two requests
        first_lines = [line for line in lines if line["stdin"]["request_id"] == created[first.id]]
        second_lines = [line for line in lines if line["stdin"]["request_id"] == created[second.id]]
        assert len(first_lines) == len(second_lines) == 3
        assert {line["stdin"]["role"] for line in first_lines} == {"planner", "coder", "analyst"}
        # Request identity, the submitted text and the working directory all stayed with their own
        # workspace: no child of either request ever carried the other request's identity or text,
        # and each child ran inside its own request directory rather than a shared one.
        planner_first = next(line for line in first_lines if line["stdin"]["role"] == "planner")
        planner_second = next(line for line in second_lines if line["stdin"]["role"] == "planner")
        assert "first workspace bounded change" in planner_first["stdin"]["prompt"]
        assert "second workspace bounded change" in planner_second["stdin"]["prompt"]
        for line in first_lines:
            assert "second workspace bounded change" not in line["stdin"]["prompt"]
            assert Path(line["cwd"]).name == "source"
            assert Path(line["cwd"]).parent.name == created[first.id]
        for line in second_lines:
            assert "first workspace bounded change" not in line["stdin"]["prompt"]
            assert Path(line["cwd"]).parent.name == created[second.id]
        assert {Path(line["cwd"]).parent.name for line in lines} == set(created.values())
        assert {line["pid"] for line in first_lines}.isdisjoint({line["pid"] for line in second_lines})
        after = (shared.executable, shared.args, dict(shared.env or {}), vars(shared)["output_limit"])
        assert before == after                       # sharing the adapter leaked no request state


def test_workspace_event_publish_stays_durable_typed_and_scoped(tmp_path, monkeypatch):
    """Named regression for the publish delta: no runtime composition, same durable event.

    Delta under test: `_WorkspaceEvents.publish` used to compose a whole workspace runtime (opening
    every store, building the research service and taking the coordinator's runtime decision) just to
    reach the workspace's event log. It now opens the workspace's own session and event store and
    nothing else. This asserts what must not have changed: the event is still committed durably under
    exactly its own workspace, still carries the aggregate/actor/payload it was published with, still
    gets a monotonic sequence, and the store still refuses a foreign workspace's event.
    """
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    calls = []
    real_resolve = bootstrap._headless_profile

    def counting_resolve(settings):
        calls.append(1)
        return real_resolve(settings)

    monkeypatch.setattr(bootstrap, "_headless_profile", counting_resolve)
    platform = _isolated_platform(_settings(tmp_path, script), monkeypatch)
    try:
        platform.catalog.initialize()
        slug = f"events-{uuid4().hex}"
        one = platform.workspaces.create(name="Events", slug=slug, actor_id="local-user")
        other = platform.workspaces.create(name="Other", slug=f"other-{uuid4().hex}",
                                           actor_id="local-user")
        # Publishing took no runtime decision and composed no workspace: the coordinator is still
        # undecided, which is exactly what the delta is for.
        assert calls == [] and platform._agent_runtime_decision is None
        assert platform.agent_runtime_descriptor()["configured"] is False

        def rows(workspace_id, columns="workspace_id,event_type,aggregate_type,aggregate_id,actor_id,sequence,payload"):
            with closing(sqlite3.connect(platform.catalog.workspace_path(workspace_id))) as raw:
                raw.row_factory = sqlite3.Row
                return [dict(row) for row in raw.execute(f"SELECT {columns} FROM events ORDER BY sequence")]

        first_rows, other_rows = rows(one.id), rows(other.id)
        assert len(first_rows) == len(other_rows) == 1          # one committed row, no partial write
        created = first_rows[0]
        assert (created["workspace_id"], created["event_type"], created["aggregate_type"]) == (
            one.id, "workspace.created", "workspace")
        assert created["aggregate_id"] == one.id and created["actor_id"] == "local-user"
        assert created["sequence"] >= 1
        assert json.loads(created["payload"]) == {"name": "Events", "slug": slug}
        # Workspace scope: the other workspace's own log holds its own event and never this one.
        assert other_rows[0]["workspace_id"] == other.id and other_rows[0]["aggregate_id"] == other.id
        assert other_rows[0]["payload"] != created["payload"]
        # A second event in the same workspace appends after the committed one, in its own transaction.
        platform.workspace(one.id).events.publish(DomainEvent(
            workspace_id=one.id, event_type="workspace.touched", aggregate_type="workspace",
            aggregate_id=one.id, actor_id="local-user", payload={"note": "append"}))
        appended = rows(one.id)
        assert [row["event_type"] for row in appended] == ["workspace.created", "workspace.touched"]
        assert appended[1]["sequence"] > appended[0]["sequence"]
        assert calls == [1]                                     # only the composed workspace resolved
        # The store's own workspace-scope guard is untouched: a foreign event is still refused.
        store = EventStore(SQLiteSession(platform.catalog.workspace_path(one.id), one.id))
        with pytest.raises(PermissionDeniedError):
            store.publish(DomainEvent(workspace_id=other.id, event_type="workspace.created",
                                      aggregate_type="workspace", aggregate_id=other.id,
                                      actor_id="local-user", payload={}))
        assert len(rows(one.id)) == 2                           # the refused event wrote nothing
    finally:
        platform.close()
    assert not _receipt_lines(receipts)


def test_invalid_runtime_settings_stay_construction_failures(tmp_path):
    catalog = tmp_path / "catalog.sqlite3"
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, codex_cli_enabled=True, agent_cli_enabled=True,
                 agent_cli_executable=sys.executable)
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, agent_cli_executable=sys.executable, agent_cli_profile="codex-local")
    with pytest.raises(ValueError):
        Settings(catalog_path=catalog, agent_cli_enabled=True, agent_cli_executable="relative/agent.exe")
