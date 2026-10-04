"""Coordinator-configured BYO local agent CLI profile (backend composition only).

The runtime under test is the shipped `HeadlessCliRuntime` adapter driven by an owned local
Python child that speaks its documented argv/stdin/stdout contract. That child is a
deterministic fixture: it is not a vendor CLI, opens no socket, reads no credential and
consumes no external allowance. Its typed role outputs exercise the unchanged
`ResearchService` pipeline - this is a local fixture path, not a real LLM or live agent
acceptance, and no network, Kaggle, W&B, Notion or model call happens here.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform, _agent_cli_child_env, _headless_profile
from agent_platform.apps.settings import Settings, _agent_cli_argv, tailscale_actor_id
from agent_platform.infrastructure.agent_runtime import HeadlessCliRuntime
from agent_platform.ports.agent_runtime import RuntimeCancelled, RuntimeRequest

from agent_platform.tests import test_proposal_training_runs as training_harness


OWNER_LOGIN = "owner@example.com"
MEMBER_LOGIN = "member@example.com"
PUBLIC = "https://pc.tailnet.ts.net"
NOTION_SENTINEL = "sentinel-notion-token-0123456789"
GITHUB_SENTINEL = "sentinel-github-secret-0123456789"
TEAM_SENTINEL = "sentinel-team-token-0123456789"

# The child records its own receipt before acting, so argv, cwd, the selected environment
# keys and the parsed stdin payload are observed from the real process, not from the parent.
_FIXTURE_SCRIPT = r'''
import base64, json, os, sys, time
from pathlib import Path

argv = sys.argv


def _option(name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default


mode = _option("--mode", "ok")
receipt = _option("--receipt")
raw = sys.stdin.read()
try:
    payload = json.loads(raw)
except Exception:
    payload = {"raw": raw}
if receipt:
    with open(receipt, "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": os.getpid(), "executable": sys.executable, "argv": argv,
                                 "cwd": os.getcwd(), "env_keys": sorted(os.environ),
                                 "stdin": payload}, ensure_ascii=False) + "\n")
if mode == "exit3":
    sys.stderr.write("fixture refused to run\n")
    raise SystemExit(3)
if mode == "badjson":
    sys.stdout.write("this is not json")
    raise SystemExit(0)
if mode in {"sleep", "cancel"}:
    time.sleep(30)
    raise SystemExit(0)
role = str(payload.get("role", ""))
if role == "planner":
    envelope = {"text": json.dumps({"objective": "propose a bounded synthetic training change",
                                    "scope": "one explicit local CPU training request",
                                    "change_summary": "prepare a training proposal for owner review"}),
                "session_id": "byo-plan"}
elif role == "coder":
    # The adapter's file contract is strict base64, exactly as _decode_files enforces.
    source = Path(__file__).with_name("workload_source.py").read_bytes()
    envelope = {"text": "prepared", "files": {"workload.py": base64.b64encode(source).decode("ascii")},
                "session_id": "byo-code"}
else:
    envelope = {"text": json.dumps({"summary": "Code parses; no measured execution is available.",
                                    "metrics": {}, "recommendations": []}),
                "session_id": "byo-analysis"}
sys.stdout.write(json.dumps(envelope))
'''


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("BYO CLI tests must not discover or refresh accounts")


def _fixture(tmp_path, name="agent cli (fixture) & co"):
    """Owned local fixture: a real Python child plus the synthetic training source it returns."""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    script = root / "agent_cli_fixture.py"
    script.write_text(_FIXTURE_SCRIPT, encoding="utf-8")
    (root / "workload_source.py").write_text(training_harness._training_source(), encoding="utf-8")
    return root, script


def _settings(tmp_path, script, *, enabled=True, profile="team-cli", data_dir=None, args_extra=(), **overrides):
    """Coordinator settings for one isolated data directory; each Platform needs its own."""
    root = Path(data_dir) if data_dir is not None else tmp_path
    args = (str(script), "--mode", "ok", "--receipt", str(tmp_path / "receipts.jsonl"), *args_extra)
    values = dict(catalog_path=root / "catalog.sqlite3", agent_cli_enabled=enabled,
                  agent_cli_executable=sys.executable, agent_cli_profile=profile, agent_cli_args=args)
    values.update(overrides)
    return Settings(**values)


@contextmanager
def _running_platform(settings, monkeypatch, *, stop_scheduler=False):
    """Own one real Platform and always close it, even when initialization or a later step fails.

    A close failure only surfaces when nothing else is already failing, and a partially
    initialized platform still gets its coordinator lock released.
    """
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(settings)
    try:
        platform.initialize()
        if stop_scheduler:
            platform.scheduler.stop()
        yield platform
    finally:
        pending = sys.exc_info()[0] is not None      # sampled before close(): close() raises into us
        try:
            platform.close()
        except Exception:
            if not pending:
                raise


def _client(platform, *, base_url="http://127.0.0.1"):
    return TestClient(create_app(platform=platform), base_url=base_url, client=("127.0.0.1", 50000))


def _receipt_lines(path):
    if not Path(path).is_file():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _pid_alive(pid):
    if os.name == "nt":
        found = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=30)
        return str(pid) in found.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _await(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _prepared_workspace(platform, *, slug):
    """Real workspace SQLite rows: an experiment, the pinned config and a valid Training body."""
    workspace = platform.workspaces.create(name="BYO training", slug=slug, actor_id="local-user")
    runtime = platform.workspace(workspace.id)
    config = {"recipe": "training.linear_synthetic", "run_config": {"steps": 20, "seed": 17}}
    experiment = runtime.experiments.create(workspace_id=workspace.id, name="Synthetic training baseline",
                                            objective="Explicitly synthetic local CPU training",
                                            actor_id="local-user", config=config)
    experiment = runtime.experiments.attach_code(experiment.id, code_ref="baseline:verified",
                                                 notebook_path="baseline.ipynb", actor_id="local-user")
    runtime.workbench.save_config({"baseline": {}, "data": dict(training_harness.SYNTHETIC_DATA),
                                   "evaluation": dict(training_harness.SYNTHETIC_EVALUATION)})
    body = {"text": "Propose a bounded synthetic training change", "task_kind": "TRAINING",
            "agent_profile": "team-cli", "budget": {"max_minutes": 5, "max_repair_attempts": 0},
            "autonomy": "propose_only", "baseline_id": experiment.id,
            "data_spec": dict(training_harness.SYNTHETIC_DATA),
            "evaluation": dict(training_harness.SYNTHETIC_EVALUATION)}
    return workspace, runtime, body


def test_owner_caps_stay_configured_when_no_runtime_resolves_at_all(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    # Non-default Codex caps with Codex and the BYO profile both disabled: nothing resolves, so the
    # owner-configured caps must stay exactly as configured instead of drifting to the BYO defaults.
    settings = Settings(catalog_path=tmp_path / "none" / "catalog.sqlite3",
                        codex_max_minutes=6, codex_max_repairs=2)
    assert (settings.codex_max_minutes, settings.codex_max_repairs) == (6, 2)
    assert (settings.agent_cli_max_minutes, settings.agent_cli_max_repairs) == (5, 0)
    with _running_platform(settings, monkeypatch) as platform:
        workspace = platform.workspaces.create(name="No runtime", slug="no-runtime", actor_id="local-user")
        research = platform.workspace(workspace.id).research
        assert research.runtime is None and research.authorized_profile is None
        assert (research.max_minutes_cap, research.max_repair_cap) == (6, 2)
        assert research.selects_authorized_runtime("team-cli", "cli") is False
        with pytest.raises(ValueError, match="time budget cap"):
            research.submit("local-user", "over the time cap", "EDA", "", runtime_kind="",
                            budget={"max_minutes": 7, "max_repair_attempts": 0}, autonomy="propose_only")
        with pytest.raises(ValueError, match="repair cap"):
            research.submit("local-user", "over the repair cap", "EDA", "", runtime_kind="",
                            budget={"max_minutes": 6, "max_repair_attempts": 3}, autonomy="bounded_repairs")
        request = research.submit("local-user", "exactly within the configured caps", "EDA", "",
                                  runtime_kind="", budget={"max_minutes": 6, "max_repair_attempts": 2},
                                  autonomy="bounded_repairs")
        assert request["status"] == "WAITING_USER", json.dumps(request, indent=2)
        assert "installed_cli_or_runtime_authorization" in request["missing_items"]
        with _client(platform) as client:
            durable = client.get(f"/v1/workspaces/{workspace.id}/requests/{request['id']}").json()
        assert durable["status"] == "WAITING_USER", json.dumps(durable, indent=2)
        assert durable["missing_items"] and not durable.get("agent_sessions")
    assert not list(tmp_path.rglob("receipts.jsonl"))       # the unused fixture never ran


def test_settings_default_and_byo_config_contract(tmp_path):
    base = Settings(catalog_path=tmp_path / "catalog.sqlite3")
    assert base.agent_cli_enabled is False and base.agent_cli_profile == "local-cli"
    assert base.agent_cli_executable == "" and base.agent_cli_args == ()
    assert base.agent_cli_env_passthrough == ()
    assert (base.agent_cli_max_minutes, base.agent_cli_max_repairs) == (5, 0)

    _, script = _fixture(tmp_path)
    accepted = _settings(tmp_path, script, agent_cli_env_passthrough=("TEAM_FIXTURE_TOKEN",),
                         agent_cli_max_minutes=7, agent_cli_max_repairs=1)
    assert accepted.agent_cli_args[0] == str(script)
    assert accepted.agent_cli_env_passthrough == ("TEAM_FIXTURE_TOKEN",)
    assert (accepted.agent_cli_max_minutes, accepted.agent_cli_max_repairs) == (7, 1)

    catalog = tmp_path / "catalog.sqlite3"
    for override in (dict(agent_cli_enabled=True),
                     dict(agent_cli_enabled=True, agent_cli_executable="relative/python.exe"),
                     dict(agent_cli_executable=sys.executable, agent_cli_profile="bad profile"),
                     dict(agent_cli_executable=sys.executable, agent_cli_profile="codex-local"),
                     dict(agent_cli_executable=sys.executable, agent_cli_profile="member-local"),
                     dict(agent_cli_executable=sys.executable, agent_cli_args=("ok", "bad\x00arg")),
                     dict(agent_cli_executable=sys.executable, agent_cli_env_passthrough=("BAD-NAME",)),
                     dict(agent_cli_executable=sys.executable, agent_cli_max_minutes=0),
                     dict(agent_cli_executable=sys.executable, agent_cli_max_minutes=121),
                     dict(agent_cli_executable=sys.executable, agent_cli_max_repairs=4),
                     dict(agent_cli_executable=sys.executable, agent_cli_args=[1, 2]),
                     dict(agent_cli_enabled=True, agent_cli_executable=sys.executable, codex_cli_enabled=True)):
        with pytest.raises(ValueError):
            Settings(catalog_path=catalog, **override)

    assert _agent_cli_argv('["/opt/agent cli", "--flag=a b"]') == ("/opt/agent cli", "--flag=a b")
    assert _agent_cli_argv("") == ()
    for bad in ('"--flag"', '["ok", 3]', '{"args": []}', "[", "--flag a b"):
        with pytest.raises(ValueError):
            _agent_cli_argv(bad)


def test_from_env_parses_json_argv_and_named_passthrough(tmp_path, monkeypatch):
    _, script = _fixture(tmp_path)
    env = {"AGENT_CLI_ENABLED": "true", "AGENT_CLI_PROFILE": "team-cli",
           "AGENT_CLI_EXECUTABLE": sys.executable,
           "AGENT_CLI_ARGS": json.dumps([str(script), "--flag=a b", "c&d"], ensure_ascii=False),
           "AGENT_CLI_ENV_PASSTHROUGH": "TEAM_FIXTURE_TOKEN, OTHER_NAME",
           "AGENT_CLI_MAX_MINUTES": "9", "AGENT_CLI_MAX_REPAIRS": "2"}
    monkeypatch.setattr("agent_platform.apps.settings.environment", lambda path=".env.platform": env)
    settings = Settings.from_env()
    assert settings.agent_cli_enabled is True and settings.agent_cli_profile == "team-cli"
    assert settings.agent_cli_args == (str(script), "--flag=a b", "c&d")
    assert settings.agent_cli_env_passthrough == ("TEAM_FIXTURE_TOKEN", "OTHER_NAME")
    assert (settings.agent_cli_max_minutes, settings.agent_cli_max_repairs) == (9, 2)

    env["AGENT_CLI_ARGS"] = "--flag a b"          # a shell-style command line is refused, never split
    with pytest.raises(ValueError):
        Settings.from_env()


def test_headless_profile_is_opt_in_native_and_never_from_requests(tmp_path, monkeypatch):
    _, script = _fixture(tmp_path)
    monkeypatch.setenv("AGENT_NOTION_TOKEN", NOTION_SENTINEL)
    monkeypatch.setenv("TEAM_FIXTURE_TOKEN", TEAM_SENTINEL)

    assert _headless_profile(Settings(catalog_path=tmp_path / "catalog.sqlite3")) == (None, None)
    runtime, profile = _headless_profile(_settings(tmp_path, script, agent_cli_env_passthrough=("TEAM_FIXTURE_TOKEN",)))
    assert profile == "team-cli" and isinstance(runtime, HeadlessCliRuntime)
    assert runtime.executable == str(Path(sys.executable).resolve())
    assert runtime.args == (str(script), "--mode", "ok", "--receipt", str(tmp_path / "receipts.jsonl"))
    assert callable(runtime.run)                       # satisfies the existing AgentRuntime port shape
    assert runtime.env["TEAM_FIXTURE_TOKEN"] == TEAM_SENTINEL and "PATH" in runtime.env
    assert "AGENT_NOTION_TOKEN" not in runtime.env

    fake = SimpleNamespace(agent_cli_enabled=True, agent_cli_executable="agent.exe", agent_cli_args=(),
                           agent_cli_profile="team-cli", agent_cli_env_passthrough=())
    assert _headless_profile(fake) == (None, None)     # a relative path is never resolved through PATH
    fake.agent_cli_executable = str(tmp_path / "absent" / "agent.exe")
    assert _headless_profile(fake) == (None, None)     # a missing executable launches nothing
    if os.name == "nt":
        shim = tmp_path / "agent.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        fake.agent_cli_executable = str(shim)
        assert _headless_profile(fake) == (None, None)  # a shell shim is never executed


def test_real_platform_composes_the_byo_profile_through_the_existing_port(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    settings = _settings(tmp_path, script, data_dir=tmp_path / "compose",
                         agent_cli_max_minutes=7, agent_cli_max_repairs=1)
    with _running_platform(settings, monkeypatch) as platform:
        workspace = platform.workspaces.create(name="BYO", slug="byo-workspace", actor_id="local-user")
        research = platform.workspace(workspace.id).research
        assert isinstance(research.runtime, HeadlessCliRuntime)
        assert research.authorized_profile == "team-cli"
        assert (research.max_minutes_cap, research.max_repair_cap) == (7, 1)
        assert research.selects_authorized_runtime("team-cli", "cli") is True
        assert research.selects_authorized_runtime("ghost", "cli") is False
        assert research.selects_authorized_runtime("team-cli", "") is False
    assert not receipts.exists()                       # composition alone starts nothing


def test_fixture_child_argv_stdin_cwd_and_scrubbed_environment(tmp_path):
    workdir = tmp_path / "request dir (v2) & co" / "source"
    workdir.mkdir(parents=True)
    _, script = _fixture(tmp_path)
    receipts = tmp_path / "receipts.jsonl"
    settings = _settings(tmp_path, script, args_extra=("--note", "two words & symbols"),
                         agent_cli_env_passthrough=("TEAM_FIXTURE_TOKEN",))
    child_env = _agent_cli_child_env(settings, {"PATH": "/usr/bin:/bin", "TEAM_FIXTURE_TOKEN": TEAM_SENTINEL,
                                                "AGENT_NOTION_TOKEN": NOTION_SENTINEL,
                                                "AGENT_GITHUB_CLIENT_SECRET": GITHUB_SENTINEL})
    assert child_env == {"PATH": "/usr/bin:/bin", "TEAM_FIXTURE_TOKEN": TEAM_SENTINEL}

    runtime = HeadlessCliRuntime(sys.executable, settings.agent_cli_args, env=child_env)
    request = RuntimeRequest("req-fixture-1", "planner", "plan a bounded change", workdir, timeout_seconds=30)
    result = runtime.run(request, lambda event: None, lambda: False)
    assert json.loads(result.text)["objective"] == "propose a bounded synthetic training change"
    assert result.session_id == "byo-plan" and result.files == {}

    (line,) = _receipt_lines(receipts)
    assert line["argv"] == [str(script), "--mode", "ok", "--receipt", str(receipts), "--note", "two words & symbols"]
    assert line["cwd"] == str(workdir)
    assert line["stdin"] == {"request_id": "req-fixture-1", "role": "planner",
                             "prompt": "plan a bounded change", "workdir": str(workdir)}
    assert "TEAM_FIXTURE_TOKEN" in line["env_keys"] and "PATH" in line["env_keys"]
    assert "AGENT_NOTION_TOKEN" not in line["env_keys"] and "AGENT_GITHUB_CLIENT_SECRET" not in line["env_keys"]
    text = receipts.read_text(encoding="utf-8")
    assert NOTION_SENTINEL not in text and GITHUB_SENTINEL not in text   # only keys are recorded


def test_fixture_child_failures_are_truthful_and_the_child_is_reaped(tmp_path):
    _, script = _fixture(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()
    receipts = tmp_path / "receipts.jsonl"

    def runtime_for(mode, *, timeout=30):
        args = (str(script), "--mode", mode, "--receipt", str(receipts))
        runtime = HeadlessCliRuntime(sys.executable, args,
                                     env={"PATH": os.environ.get("PATH", ""), "SystemRoot": os.environ.get("SystemRoot", "")})
        request = RuntimeRequest(f"req-{mode}", "planner", "do the bounded thing", workdir, timeout_seconds=timeout)
        return runtime, request

    def assert_reaped():
        line = _receipt_lines(receipts)[-1]
        pid = line["pid"]
        assert _await(lambda: not _pid_alive(pid)), f"owned child {pid} was not reaped"

    runtime, request = runtime_for("exit3")
    with pytest.raises(RuntimeError, match="exited with status 3") as failure:
        runtime.run(request, lambda event: None, lambda: False)
    assert NOTION_SENTINEL not in str(failure.value)
    assert_reaped()

    runtime, request = runtime_for("badjson")
    with pytest.raises(ValueError, match="not valid JSON"):
        runtime.run(request, lambda event: None, lambda: False)
    assert_reaped()

    runtime, request = runtime_for("sleep", timeout=1)
    with pytest.raises(TimeoutError, match="exceeded its time limit"):
        runtime.run(request, lambda event: None, lambda: False)
    assert_reaped()

    runtime, request = runtime_for("cancel")
    cancelled = threading.Event()

    def cancel_once_started():
        _await(lambda: any(line["argv"][2] == "cancel" for line in _receipt_lines(receipts)), timeout=20)
        cancelled.set()

    flipper = threading.Thread(target=cancel_once_started, daemon=True)
    flipper.start()
    with pytest.raises(RuntimeCancelled):
        runtime.run(request, lambda event: None, cancelled.is_set)
    flipper.join(timeout=20)
    assert_reaped()


def test_api_infers_the_authorized_byo_profile_and_runs_the_typed_fixture(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    with _running_platform(_settings(tmp_path, script, data_dir=tmp_path / "api"), monkeypatch) as platform:
        workspace, _, body = _prepared_workspace(platform, slug=f"byo-training-{uuid4().hex}")
        key = f"byo-request-{uuid4().hex}"
        with _client(platform) as client:
            created = client.post(f"/v1/workspaces/{workspace.id}/requests", json=body,
                                  headers={"Idempotency-Key": key})
            assert created.status_code == 202, created.text
            request = created.json()
            assert request["status"] == "PENDING" and request["missing_items"] == [], json.dumps(request, indent=2)
            # No runtime_kind was sent: the API inferred "cli" from the configured profile, so the
            # request is launchable instead of waiting for an authorization that already exists.
            assert {stage["stage"]: stage["state"] for stage in request["stages"]}["resolve_agent"] == "SUCCEEDED"
            assert "installed_cli_or_runtime_authorization" not in json.dumps(request["stages"])

            done = client.get(f"/v1/workspaces/{workspace.id}/requests/{request['id']}").json()
            assert done["status"] == "SUCCEEDED", json.dumps(done, indent=2)
            assert done["report"]["evidence"]["source_executed"] is False
            assert [item["role"] for item in done["agent_sessions"]] == ["planner", "coder", "analyst"], \
                json.dumps(done["agent_sessions"], indent=2)
            assert [item["session_id"] for item in done["agent_sessions"]] == ["byo-plan", "byo-code", "byo-analysis"]
            assert {stage["stage"] for stage in done["stages"]} >= {"plan", "prepare_code", "check_code", "analysis"}
            assert all(stage["state"] != "RUNNING" for stage in done["stages"])
            diff = platform.catalog.data_dir / "research" / request["id"] / "proposed.diff"
            assert diff.is_file() and b"FILE workload.py" in diff.read_bytes()

            replay = client.post(f"/v1/workspaces/{workspace.id}/requests", json=body,
                                 headers={"Idempotency-Key": key})
            assert replay.status_code == 202 and replay.json()["id"] == request["id"]

        lines = _receipt_lines(receipts)
        assert [line["stdin"]["role"] for line in lines] == ["planner", "coder", "analyst"], json.dumps(lines, indent=2)
        assert all(line["stdin"]["request_id"] == request["id"] for line in lines)
        assert all(Path(line["cwd"]) == Path(line["stdin"]["workdir"]) for line in lines)
        assert all(Path(line["cwd"]).is_dir() for line in lines)
        assert all(str(Path(line["cwd"])).startswith(str(platform.catalog.data_dir / "research")) for line in lines)
        assert all(line["executable"] == str(Path(sys.executable).resolve()) for line in lines)
        assert len(lines) == 3                      # the idempotent replay started no second attempt


def test_disabled_unknown_and_forged_executable_paths_never_spawn(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    enabled_settings = _settings(tmp_path, script, data_dir=tmp_path / "enabled",
                                 agent_cli_max_minutes=6, agent_cli_max_repairs=2)
    disabled_settings = Settings(catalog_path=tmp_path / "disabled" / "catalog.sqlite3")
    with _running_platform(enabled_settings, monkeypatch) as enabled:
        with _running_platform(disabled_settings, monkeypatch) as disabled:
            # An unknown profile never reaches a child, and the owner-config caps are the ones enforced.
            workspace, runtime, body = _prepared_workspace(enabled, slug=f"byo-unknown-{uuid4().hex}")
            assert (runtime.research.max_minutes_cap, runtime.research.max_repair_cap) == (6, 2)
            with _client(enabled) as client:
                ghost = client.post(f"/v1/workspaces/{workspace.id}/requests",
                                    json=dict(body, agent_profile="ghost"),
                                    headers={"Idempotency-Key": f"ghost-{uuid4().hex}"})
                assert ghost.status_code == 202
                assert ghost.json()["status"] == "WAITING_USER", json.dumps(ghost.json(), indent=2)
                assert "installed_cli_or_runtime_authorization" in ghost.json()["missing_items"]
                with pytest.raises(ValueError):
                    runtime.research.submit("local-user", "over the cap", "TRAINING", "team-cli", runtime_kind="cli",
                                            budget={"max_minutes": 7, "max_repair_attempts": 0}, autonomy="propose_only")
                # A forged executable field is refused outright by the request schema's extra="forbid",
                # so a caller can never name an executable: only the coordinator configuration runs.
                forged = client.post(f"/v1/workspaces/{workspace.id}/requests",
                                     json=dict(body, runtime_kind="cli", executable=str(tmp_path / "evil.exe")),
                                     headers={"Idempotency-Key": f"forged-{uuid4().hex}"})
                assert forged.status_code == 422, forged.text
                assert forged.json()["detail"][0]["type"] == "extra_forbidden", forged.text
            lines = _receipt_lines(receipts)
            assert lines == [], json.dumps(lines, indent=2)     # unknown profile and forged field launched nothing
            assert not receipts.exists()
            before = len(lines)

            # A coordinator with no authorized runtime launches nothing and stays truthful.
            workspace, _, body = _prepared_workspace(disabled, slug=f"byo-disabled-{uuid4().hex}")
            with _client(disabled) as client:
                waiting = client.post(f"/v1/workspaces/{workspace.id}/requests", json=body,
                                      headers={"Idempotency-Key": f"disabled-{uuid4().hex}"})
                assert waiting.status_code == 202 and waiting.json()["status"] == "WAITING_USER"
                assert "installed_cli_or_runtime_authorization" in waiting.json()["missing_items"]
            assert len(_receipt_lines(receipts)) == before


def test_byo_cli_selection_is_coordinator_owner_only_in_shared_mode(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts.jsonl"
    _, script = _fixture(tmp_path)
    settings = Settings(catalog_path=tmp_path / "shared" / "catalog.sqlite3", auth_mode="tailscale",
                        tailscale_allowed_logins=(OWNER_LOGIN, MEMBER_LOGIN), tailscale_owner_login=OWNER_LOGIN,
                        public_url=PUBLIC, agent_cli_enabled=True, agent_cli_executable=sys.executable,
                        agent_cli_profile="team-cli",
                        agent_cli_args=(str(script), "--mode", "ok", "--receipt", str(receipts)))
    with _running_platform(settings, monkeypatch, stop_scheduler=True) as platform:
        owner, member = tailscale_actor_id(OWNER_LOGIN), tailscale_actor_id(MEMBER_LOGIN)
        workspace = platform.workspaces.create(name="Shared BYO", slug="shared-byo", actor_id=owner)
        platform.catalog.grant(workspace.id, owner, member, "member")
        payload = {"text": "run the configured local agent", "task_kind": "EDA", "agent_profile": "team-cli"}
        with _client(platform, base_url=PUBLIC) as client:
            headers = {"Tailscale-User-Login": MEMBER_LOGIN}
            assert client.post(f"/v1/workspaces/{workspace.id}/requests", json=payload, headers=headers).status_code == 403
            assert client.post(f"/v1/workspaces/{workspace.id}/commands", json=payload, headers=headers).status_code == 403
            assert client.post(f"/v1/workspaces/{workspace.id}/requests",
                               json={"text": "plain idea", "task_kind": "EDA"}, headers=headers).status_code == 202
        assert not receipts.exists()                # the member request never reached a child
