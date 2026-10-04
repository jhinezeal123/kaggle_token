"""The foreground member connector: local validation, one CLI call per lease, one frozen receipt.

Everything here is a protocol proof on one machine: a real coordinator over loopback HTTP with a
real SQLite catalog, the shipped CLI as an owned child process, and a clearly labelled fixture
executable that speaks the headless request/response contract. No native agent, no model call and
no second physical device is involved: that fixture process is a test double for whatever agent CLI
the member configured locally, and it is the only thing that "produces" a stage result here.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from agent_platform.apps.cli import member_worker
from agent_platform.apps.cli.member_worker import MemberWorker
from agent_platform.application.member_job_service import canonical_digest
from agent_platform.ports.agent_runtime import (RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress,
                                                RuntimeResult, RuntimeUncertain)
from agent_platform.sdk.client import ApiClient, ApiError

PROJECT = Path(__file__).resolve().parents[2]
PROFILE = "fixture-cli"
MEMBER_PROFILE = "member-local"
CSV_PATH = "agent_platform/data/proposal-fixture.csv"
CSV_BYTES = b"value\n1\n2\n3\n"
WORKLOAD = '''
import csv, json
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
'''
FIXTURE_CLI = '''"""Labelled test fixture for the headless agent CLI protocol. It is not an agent."""
import base64, json, os, sys, time
from pathlib import Path

MODULE = __MODULE__


def main():
    request = json.load(sys.stdin)
    role, workdir = request["role"], Path(request["workdir"])
    (workdir / "fixture-cli.json").write_text(json.dumps(
        {"pid": os.getpid(), "role": role, "request_id": request["request_id"]}), encoding="utf-8")
    mode = os.environ.get("MEMBER_FIXTURE_MODE", "ok")
    if mode == "exit":
        sys.exit(2)
    if mode == "garbage":
        print("this is not the documented response envelope")
        return 0
    if mode == "timeout":
        time.sleep(60)
        return 0
    if role == "planner":
        text = json.dumps({"objective": "process the pinned dataset locally",
                           "scope": "one pinned dataset and one produced module",
                           "change_summary": "fixture plan for the pinned request"})
        files = {}
    elif role == "coder":
        text = "fixture coder stage: one processing module produced for the pinned dataset"
        files = {"workload.py": base64.b64encode(MODULE.encode("utf-8")).decode("ascii")}
    else:
        text = json.dumps({"summary": "no run was measured in this stage",
                           "recommendations": ["approve the proposal and run it locally"], "metrics": {}})
        files = {}
    print(json.dumps({"text": text, "files": files}))
    return 0


sys.exit(main())
'''


# -- fixtures and helpers -------------------------------------------------------
def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _fixture_script(tmp_path, name="fixture-cli.py"):
    script = tmp_path / name
    script.write_text(FIXTURE_CLI.replace("__MODULE__", json.dumps(WORKLOAD)), encoding="utf-8")
    return script


def _project(tmp_path, name):
    """One member project: an importable package root plus its own .runtime tree."""
    project = tmp_path / name
    (project / "agent_platform").mkdir(parents=True)
    return project


def _server_env(origin, catalog, account_root):
    env = {name: value for name, value in os.environ.items() if not name.startswith("AGENT_")}
    env.update({"PYTHONPATH": str(PROJECT), "AGENT_CATALOG_PATH": str(catalog),
                "AGENT_KAGGLE_ACCOUNT_ROOT": str(account_root), "AGENT_AUTH_MODE": "local",
                "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin,
                "AGENT_CODEX_CLI_ENABLED": "false", "AGENT_CODEX_MAX_MINUTES": "5", "AGENT_CODEX_MAX_REPAIRS": "0",
                "AGENT_WANDB_READER_ENABLED": "false", "AGENT_NOTION_TOKEN": "",
                "AGENT_GITHUB_CLIENT_ID": "", "AGENT_GITHUB_CLIENT_SECRET": "", "AGENT_GITHUB_ALLOWED_LOGINS": "",
                "AGENT_TAILSCALE_ALLOWED_LOGINS": "", "AGENT_TAILSCALE_OWNER_LOGIN": "",
                "MEMBER_CLI_ENABLED": "true"})
    return env


def _member_env(fixture, *, mode="ok"):
    """A member machine: its own local agent CLI profile, and never the coordinator's database."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("AGENT_", "MEMBER_CLI", "MEMBER_FIXTURE"))}
    env.update({"PYTHONPATH": str(PROJECT), "AGENT_CLI_ENABLED": "true", "AGENT_CLI_PROFILE": PROFILE,
                "AGENT_CLI_EXECUTABLE": sys.executable, "AGENT_CLI_ARGS": json.dumps([str(fixture)]),
                "AGENT_CLI_ENV_PASSTHROUGH": "MEMBER_FIXTURE_MODE", "MEMBER_FIXTURE_MODE": mode,
                "AGENT_CATALOG_PATH": str(fixture.parent / "member-local-catalog.sqlite3")})
    return env


class _Coordinator:
    """One owned coordinator process on loopback with its own real SQLite catalog."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "coordinator"
        self.root.mkdir(parents=True)
        self.catalog = self.root / "catalog.sqlite3"
        self.port = _free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.env = _server_env(self.origin, self.catalog, self.root / "accounts")
        self.log_path = self.root / "coordinator.log"
        self.log = self.log_path.open("wb")
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        self.process = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                                         "--host", "127.0.0.1", "--port", str(self.port), "--no-access-log"],
                                        cwd=PROJECT, env=self.env, stdout=self.log, stderr=subprocess.STDOUT, **options)

    def __enter__(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"owned coordinator exited during startup with {self.process.returncode}")
            try:
                if httpx.get(self.origin + "/health", timeout=0.5).status_code == 200:
                    return self
            except httpx.HTTPError:
                time.sleep(0.05)
        raise TimeoutError("owned coordinator did not become healthy")

    def __exit__(self, *exc):
        try:
            _stop_process(self.process)
        finally:
            self.log.close()

    def tail(self, limit=2000):
        return self.log_path.read_text(encoding="utf-8", errors="replace")[-limit:]

    def client(self):
        return ApiClient(self.origin, timeout=30)


def _stop_process(process, timeout=30):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=timeout)


def _cli(env, origin, workspace_id, *command, expect=0, timeout=180, project=None):
    argv = [sys.executable, "-m", "agent_platform.apps.cli", "--project", str(project), "--api", origin,
            "--json", "--workspace", workspace_id, *command]
    child = subprocess.Popen(argv, cwd=PROJECT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    started = time.time()
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_process(child)
        raise
    receipt = {"pid": child.pid, "returncode": child.returncode, "seconds": round(time.time() - started, 2),
               "command": command}
    assert child.returncode == expect, (receipt, err, out)
    return (json.loads(out) if out.strip().startswith(("{", "[")) else out), receipt


def _workspace(env, origin, project, slug):
    created, _ = _cli(env, origin, "pending", "workspace", "create", "Member flow", slug, project=project)
    return created["id"]


def _experiment(env, origin, project, workspace_id, tmp_path, name):
    spec = {"name": name, "objective": "member flow baseline",
            "change_summary": "owner-declared baseline for the member connector proof",
            "validation_scope": "pinned bundle and preflight", "code_ref": "baseline:verified",
            "config": {"run_config": {"output_column": "cumulative_processed_value"}}}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    created, _ = _cli(env, origin, workspace_id, "experiment", "create", "--file", str(path), project=project)
    return created["id"]


def _training_body(experiment_id):
    return {"text": "fix the fixture workload", "task_kind": "TRAINING", "agent_profile": MEMBER_PROFILE,
            "runtime_kind": "cli", "budget": {"max_minutes": 2, "max_repair_attempts": 0},
            "autonomy": "propose_only", "baseline_id": experiment_id,
            "data_spec": {"dataset_id": "fixture", "sha256": "01" * 32},
            "evaluation": {"metric": "auc", "direction": "maximize", "scope": "fold-1"}}


def _processing_body(experiment_id, digest):
    return {"text": "produce one processing module for the pinned CSV", "task_kind": "Processing",
            "agent_profile": MEMBER_PROFILE, "runtime_kind": "cli",
            "budget": {"max_minutes": 2, "max_repair_attempts": 0}, "autonomy": "propose_only",
            "baseline_id": experiment_id,
            "data_spec": {"dataset_id": "sha256:" + digest, "sha256": digest, "name": Path(CSV_PATH).name,
                          "version": "sha256:" + digest, "notebook_type": "ETC", "official_score": False,
                          "expected_outputs": ["output/processed.csv", "output/report.json"]}}


def _processing_setup(coordinator, env, project, workspace_id, tmp_path, name):
    """Pin one real local dataset for this workspace, the way the owner does it."""
    digest = hashlib.sha256(CSV_BYTES).hexdigest()
    dataset = Path(coordinator.catalog).parent / "datasets" / Path(CSV_PATH).name
    dataset.parent.mkdir(parents=True, exist_ok=True)
    dataset.write_bytes(CSV_BYTES)
    data_file = tmp_path / f"data-{name}.json"
    data_file.write_text(json.dumps({"path": CSV_PATH, "version": "sha256:" + digest,
                                     "split": "fixed-three-row"}), encoding="utf-8")
    _cli(env, coordinator.origin, workspace_id, "resource", "set", "data", "--file", str(data_file), project=project)
    return digest


def _wait(predicate, *, timeout=180, interval=0.2, message="condition was not reached"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(message)


def _start_worker(origin, project, workspace_id, env):
    argv = [sys.executable, "-m", "agent_platform.apps.cli", "--project", str(project), "--api", origin,
            "--json", "--workspace", workspace_id, "member", "work", "--profile", PROFILE]
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    log = (project / "connector.log").open("wb")
    child = subprocess.Popen(argv, cwd=PROJECT, env=env, stdout=log, stderr=subprocess.STDOUT, **options)
    return child, log


def _halt_worker(child):
    """The operator's own interrupt: SIGINT, or CTRL_BREAK on a Windows console."""
    if child.poll() is None:
        child.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)


def _connector_log(project):
    return (project / "connector.log").read_text(encoding="utf-8", errors="replace")


def _job_rows(catalog, workspace_id):
    database = Path(catalog).parent / "workspaces" / f"{workspace_id}.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(
            "SELECT id,request_id,role,actor_id,state FROM member_stage_jobs ORDER BY rowid")]


def _request(client, workspace_id, request_id):
    return client.call("GET", client.scope(workspace_id) + "/requests/" + request_id)


def _submit(client, workspace_id, body):
    try:
        return client.call("POST", client.scope(workspace_id) + "/requests", body,
                           headers={"Idempotency-Key": os.urandom(16).hex()})
    except ApiError as exc:  # the coordinator's own refusal is the interesting evidence
        raise AssertionError(f"the coordinator refused this request: {exc}") from exc


def _process_alive(pid):
    if os.name == "nt":
        probe = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in probe.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _job(role="planner", **overrides):
    context = {"request_id": "req_" + "ab" * 16, "role": role, "prompt": "role prompt for the fixture",
               "timeout_seconds": 30, "max_output_bytes": 200_000}
    context.update(overrides.pop("context", {}))
    job = {"job_id": "job-fixture", "role": role, "lease_nonce": "nonce-fixture",
           "prompt": json.dumps(context, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
           "context_digest": overrides.pop("context_digest", canonical_digest(context)),
           "deadline_at": overrides.pop("deadline_at",
                                        (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())}
    job.update(overrides)
    return job


class _ScriptedClient:
    """Test double for the SDK client: records every call and replays scripted answers."""

    def __init__(self, *, identity=None, heartbeats=(), receipt_errors=()):
        self.identity = {"member_cli_enabled": True} if identity is None else identity
        self.calls, self.receipts = [], []
        self.heartbeats = list(heartbeats)
        self.receipt_errors = list(receipt_errors)

    def call(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, body))
        return self.identity

    def member_claim(self, workspace_id):
        return {"job": None}

    def member_heartbeat(self, workspace_id, job_id, nonce):
        answer = self.heartbeats.pop(0) if self.heartbeats else {"state": "claimed", "cancel_requested": False}
        if isinstance(answer, Exception):
            raise answer
        return answer

    def member_result(self, workspace_id, job_id, body):
        self.receipts.append(body)
        if self.receipt_errors:
            raise self.receipt_errors.pop(0)
        return {"state": body["outcome"]}


class _StubRuntime:
    """A local agent runtime whose single call is scripted: the worker's own protocol edges."""

    def __init__(self, *, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def run(self, request, progress, cancelled):
        self.calls.append(request)
        progress(RuntimeProgress(stage=request.role, message="fixture agent started"))
        if self.error is not None:
            raise self.error
        return self.result if self.result is not None else RuntimeResult(text="fixture text")


def _worker(tmp_path, client, runtime, *, as_json=True):
    return MemberWorker(workspace_id="ws_fixture", profile=PROFILE, runtime=runtime, client=client,
                        project=tmp_path / "project", as_json=as_json, out=io.StringIO())


class _BlockedHeartbeatClient(_ScriptedClient):
    """A renewal that is still blocked in the client when its stage ends, and answers late."""

    def __init__(self, gate):
        super().__init__()
        self.gate, self.entered, self.heartbeats_seen = gate, threading.Event(), 0

    def member_heartbeat(self, workspace_id, job_id, nonce):
        self.heartbeats_seen += 1
        if self.heartbeats_seen == 1:
            self.entered.set()
            self.gate.wait(30)
            # The late answer of a stage that is already over: it would stop a later stage if the
            # heartbeat callback were not bound to the stage it was started for.
            return {"state": "cancelled", "cancel_requested": True}
        return {"state": "claimed", "cancel_requested": False}


class _LongRuntime(_StubRuntime):
    """A local call that lasts long enough for one renewal to be in flight when it ends."""

    def __init__(self, entered, **kwargs):
        super().__init__(**kwargs)
        self.entered = entered

    def run(self, request, progress, cancelled):
        assert self.entered.wait(5), "the stage heartbeat never entered its renewal"
        return super().run(request, progress, cancelled)


# -- an operator stop and a heartbeat are both monotonic -------------------------

def test_an_interrupt_between_the_claim_and_the_local_call_is_never_erased(tmp_path):
    """Ctrl+C after the claim but before the local call means no call at all, and no receipt either."""
    client, runtime = _ScriptedClient(), _StubRuntime(result=RuntimeResult(text="fixture text"))
    worker = _worker(tmp_path, client, runtime)
    worker._halt("interrupt")          # the handler ran after the claim and before this stage started
    assert worker._run_job(_job()) == "stopped"
    assert runtime.calls == [] and client.receipts == []
    # The per-job reason is reset by the next job; the operator flag is not, and it decides the code.
    assert worker._interrupted.is_set() and worker._reason is None


def test_a_heartbeat_that_outlives_its_stage_reports_nothing_and_never_stops_the_next_one(
        tmp_path, monkeypatch):
    """An unfinished renewal is uncertain: no result, no next claim, and no stale callback."""
    monkeypatch.setattr(member_worker, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(member_worker, "HTTP_TIMEOUT_SECONDS", 0.2)
    gate = threading.Event()
    client = _BlockedHeartbeatClient(gate)
    runtime = _LongRuntime(client.entered, result=RuntimeResult(text="fixture text"))
    worker = _worker(tmp_path, client, runtime)
    assert worker._run_job(_job()) == "uncertain"
    assert client.receipts == [] and worker._uncertain is True
    gate.set()                                    # the stale renewal finally answers "cancel requested"
    assert worker._run_job(_job("coder", job_id="job-second")) == "done"
    # Only the stage that ran after it reported, and the late answer stopped nothing.
    assert [body["outcome"] for body in client.receipts] == ["done"]
    assert worker._reason is None and [call.role for call in runtime.calls] == ["planner", "coder"]


# -- local validation happens before any network or native call ------------------
def test_member_work_validates_project_workspace_url_and_profile_before_any_call(tmp_path, monkeypatch, capsys):
    """A missing or wrong selection is refused locally: no HTTP request and no child process."""
    import agent_platform.apps.cli.__main__ as cli

    project = _project(tmp_path, "member-project")
    (project / ".runtime").mkdir()
    (project / ".runtime" / "ailab.json").write_text(json.dumps({"api_url": "", "workspace_id": ""}), encoding="utf-8")
    started = []

    def forbidden(*args, **kwargs):
        started.append(args)
        raise AssertionError("no socket or child process may be opened before local validation")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    cases = [(["--project", str(project), "member", "work"], "coordinator URL"),
             (["--project", str(project), "--api", "http://127.0.0.1:1", "member", "work"], "workspace"),
             (["--project", str(project), "--api", "http://127.0.0.1:1", "--workspace", "ws_1", "member", "work"],
              "--profile"),
             (["--project", str(project), "--api", "http://127.0.0.1:1", "--workspace", "ws_1", "member", "work",
               "--profile", PROFILE], "no authorized local agent CLI")]
    for argv, expected in cases:
        assert cli.main([*argv, "--json"]) == 2, argv
        assert expected in json.loads(capsys.readouterr().out)["error"], argv
    assert started == []
    assert not (project / ".runtime" / "member").exists()


def test_member_work_refuses_a_profile_the_project_is_not_configured_with(tmp_path, monkeypatch, capsys):
    """The profile is local configuration: the coordinator never supplies an executable or argv."""
    import agent_platform.apps.cli.__main__ as cli

    fixture = _fixture_script(tmp_path)
    project = _project(tmp_path, "member-project")
    monkeypatch.setenv("AGENT_CLI_ENABLED", "true")
    monkeypatch.setenv("AGENT_CLI_PROFILE", PROFILE)
    monkeypatch.setenv("AGENT_CLI_EXECUTABLE", sys.executable)
    monkeypatch.setenv("AGENT_CLI_ARGS", json.dumps([str(fixture)]))
    base = ["--project", str(project), "--api", "http://127.0.0.1:1", "--workspace", "ws_1", "member", "work"]
    assert cli.main([*base, "--profile", "someone-elses-cli", "--json"]) == 2
    assert "is not this project's local agent CLI profile" in json.loads(capsys.readouterr().out)["error"]
    monkeypatch.setenv("AGENT_CLI_ENABLED", "false")
    assert cli.main([*base, "--profile", PROFILE, "--json"]) == 2
    assert "no authorized local agent CLI" in json.loads(capsys.readouterr().out)["error"]
    assert not Path(os.environ["AGENT_CATALOG_PATH"]).exists() if os.environ.get("AGENT_CATALOG_PATH") else True


# -- the client's browser-style headers are only added for a real session --------
def test_sdk_client_sends_cookie_csrf_and_origin_only_with_a_session():
    """A cookie session presents the CSRF token and the matching Origin; a CLI request presents none."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            seen.append({name.lower(): value for name, value in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        ApiClient(origin, session="session-fixture", csrf="csrf-fixture", origin=origin).member_claim("ws_1")
        assert seen[-1]["cookie"] == "__Host-ailab_session=session-fixture"
        assert seen[-1]["x-ai-lab-csrf"] == "csrf-fixture"
        assert seen[-1]["origin"] == origin
        ApiClient(origin).member_claim("ws_1")
        assert "cookie" not in seen[-1] and "x-ai-lab-csrf" not in seen[-1] and "origin" not in seen[-1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# -- one lease, one local call, one frozen receipt ------------------------------
def test_worker_refuses_a_claim_whose_frozen_context_does_not_match_its_digest(tmp_path, monkeypatch):
    """Nothing runs when the claimed context is not the frozen shape its digest covers."""
    monkeypatch.setattr(member_worker, "IDLE_SECONDS", 0.05)
    client = _ScriptedClient()
    runtime = _StubRuntime()
    worker = _worker(tmp_path, client, runtime)
    tampered = _job()
    tampered["prompt"] = tampered["prompt"].replace("role prompt", "tampered prompt")
    for job in (tampered, _job(context_digest="f" * 64),
                _job(context={"role": "analyst"}), _job(context={"timeout_seconds": 0}),
                _job(context={"extra": "field"})):
        assert worker._run_job(job) == "failed"
    assert runtime.calls == [], "no local agent call may happen for an unverified context"
    assert [(body["outcome"], body["error"]["code"], body["error"]["message"]) for body in client.receipts] == \
        [("failed", "invalid_output", "")] * 5


def test_worker_maps_one_fixed_failure_code_and_never_sends_the_raw_output(tmp_path, monkeypatch):
    """A failed stage reports one documented code with an empty message, never local raw text."""
    monkeypatch.setattr(member_worker, "IDLE_SECONDS", 0.05)
    cases = [(ValueError("this is not valid base64: AKIAIOSFODNN7EXAMPLE"), "invalid_output"),
             (RuntimeError("Configured agent exited with status 2 (token=ghp_fixture)"), "cli_exit"),
             (TimeoutError("Configured agent exceeded its time limit"), "cli_timeout"),
             (RuntimePermissionRequired("the local CLI needs a human decision"), "worker_error")]
    for error, expected in cases:
        client = _ScriptedClient()
        worker = _worker(tmp_path, client, _StubRuntime(error=error))
        assert worker._run_job(_job()) == "failed"
        body = client.receipts[-1]
        assert (body["outcome"], body["error"]["code"], body["error"]["message"]) == ("failed", expected, "")
        assert "AKIA" not in json.dumps(body) and "ghp_" not in json.dumps(body)
    transport = (tmp_path / "project" / ".runtime" / "member" / "job-fixture" / "worker.log").read_text(encoding="utf-8")
    assert "AKIA" not in transport and "ghp_" not in transport


def test_worker_reuses_one_frozen_receipt_and_never_repeats_the_local_call(tmp_path, monkeypatch):
    """An unknown send outcome retries the identical receipt; the CLI invocation count stays one."""
    monkeypatch.setattr(member_worker, "IDLE_SECONDS", 0.05)
    monkeypatch.setattr(member_worker, "RECEIPT_RETRY_SECONDS", 0.01)
    client = _ScriptedClient(receipt_errors=[urllib.error.URLError("connection reset"),
                                             ApiError(500, "coordinator restarting")])
    runtime = _StubRuntime(result=RuntimeResult(text="fixture answer", files={"notes.md": b"# fixture\n"}))
    worker = _worker(tmp_path, client, runtime)
    job = _job()
    assert worker._run_job(job) == "done"
    assert len(runtime.calls) == 1, "one lease authorizes exactly one local agent call"
    assert len(client.receipts) == 3 and client.receipts[0] == client.receipts[1] == client.receipts[2]
    assert client.receipts[-1] == {"outcome": "done", "nonce": job["lease_nonce"],
                                   "context_digest": job["context_digest"],
                                   "payload": {"role": "planner", "text": "fixture answer",
                                               "files": {"notes.md": base64.b64encode(b"# fixture\n").decode()}}}
    refused = _ScriptedClient(receipt_errors=[ApiError(409, "a different result was already finalised")])
    assert _worker(tmp_path, refused, _StubRuntime())._run_job(_job()) == "stopped"
    assert len(refused.receipts) == 1, "a refused receipt is never retried"


def test_worker_never_acknowledges_a_stop_it_could_not_prove(tmp_path, monkeypatch):
    """An unconfirmed process stop reports nothing: no cancellation ack and no result receipt."""
    monkeypatch.setattr(member_worker, "IDLE_SECONDS", 0.05)
    client = _ScriptedClient()
    worker = _worker(tmp_path, client, _StubRuntime(error=RuntimeUncertain("child could not be stopped")))
    assert worker._run_job(_job()) == "uncertain"
    assert client.receipts == []


def test_worker_stops_the_local_call_and_acknowledges_a_coordinator_cancellation(tmp_path, monkeypatch):
    """A heartbeat that reports a cancellation stops the proven-dead CLI and then acknowledges it."""
    monkeypatch.setattr(member_worker, "HEARTBEAT_SECONDS", 0.05)
    client = _ScriptedClient(heartbeats=[{"state": "cancelling", "cancel_requested": True}])

    class _Cancellable:
        def __init__(self):
            self.calls = 0

        def run(self, request, progress, cancelled):
            self.calls += 1
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if cancelled():
                    raise RuntimeCancelled("Agent request cancelled")
                time.sleep(0.02)
            raise AssertionError("the fixture runtime was never cancelled")

    runtime = _Cancellable()
    worker = _worker(tmp_path, client, runtime)
    job = _job()
    assert worker._run_job(job) == "cancelled"
    assert runtime.calls == 1
    assert client.receipts == [{"outcome": "cancelled", "nonce": job["lease_nonce"]}]


def test_worker_leaves_the_lease_alone_when_the_heartbeat_loses_the_coordinator(tmp_path, monkeypatch):
    """A revoked or unreachable lease stops the local CLI and reports nothing at all."""
    monkeypatch.setattr(member_worker, "HEARTBEAT_SECONDS", 0.05)
    for error in (ApiError(409, "lease is not held by this nonce, or it expired"),
                  ApiError(500, "coordinator restarting"), OSError("connection refused")):
        client = _ScriptedClient(heartbeats=[error])

        class _Slow:
            calls = 0

            def run(self, request, progress, cancelled):
                _Slow.calls += 1
                while not cancelled():
                    time.sleep(0.02)
                raise RuntimeCancelled("Agent request cancelled")

        worker = _worker(tmp_path, client, _Slow())
        assert worker._run_job(_job()) == "stopped"
        assert client.receipts == [], f"a lost lease must not produce a receipt ({error})"


# -- the real thing: two member machines, one coordinator ------------------------
def test_two_member_connectors_serve_only_their_own_workspace_over_real_processes(tmp_path):
    """Two owned member processes, one real coordinator: plan, coding and analysis per workspace."""
    fixture = _fixture_script(tmp_path)
    members = []
    with _Coordinator(tmp_path) as coordinator:
        env = coordinator.env
        for name in ("member-a", "member-b"):
            project = _project(tmp_path, name)
            workspace_id = _workspace(env, coordinator.origin, project, f"member-flow-{name}")
            experiment_id = _experiment(env, coordinator.origin, project, workspace_id, tmp_path, name)
            digest = _processing_setup(coordinator, env, project, workspace_id, tmp_path, name)
            worker, log = _start_worker(coordinator.origin, project, workspace_id, _member_env(fixture))
            members.append({"name": name, "project": project, "workspace_id": workspace_id,
                            "experiment_id": experiment_id, "digest": digest, "worker": worker, "log": log})
        try:
            # Every connector is really polling before a request is admitted for its workspace.
            for member in members:
                _wait(lambda m=member: "idle" in _connector_log(m["project"]),
                      message="the member connector never reached its idle poll")
            client = coordinator.client()
            for member in members:
                created = _submit(client, member["workspace_id"],
                                  _processing_body(member["experiment_id"], member["digest"]))
                assert created["status"] == "PENDING", created
                member["request_id"] = created["id"]
            for member in members:
                record = _wait(lambda m=member: _request(client, m["workspace_id"], m["request_id"]).get("status")
                               in {"SUCCEEDED", "FAILED", "WAITING_USER"}
                               and _request(client, m["workspace_id"], m["request_id"]),
                               message="the member request never reached a terminal state")
                assert record["status"] == "SUCCEEDED", (record, coordinator.tail())
                assert "workload.py" in record["files"]
                assert record["metrics_allowed"] is False
                assert record["report"]["evidence"]["code_check"] == "passed"
                rows = _wait(lambda m=member: len(_job_rows(coordinator.catalog, m["workspace_id"])) == 3
                             and _job_rows(coordinator.catalog, m["workspace_id"]),
                             message="the three role jobs were not persisted")
                assert {row["role"] for row in rows} == {"planner", "coder", "analyst"}
                assert {row["state"] for row in rows} == {"done"}
                assert {row["request_id"] for row in rows} == {member["request_id"]}
                assert {row["actor_id"] for row in rows} == {"local-user"}
                member["job_ids"] = {row["id"] for row in rows}
                directories = sorted((member["project"] / ".runtime" / "member").iterdir())
                assert len(directories) == 3 and all(path.is_dir() for path in directories)
                process_ids = set()
                for directory in directories:
                    stage = json.loads((directory / "fixture-cli.json").read_text(encoding="utf-8"))
                    assert stage["request_id"] == member["request_id"]
                    process_ids.add(stage["pid"])
                    assert (directory / "worker.log").is_file()
                assert len(process_ids) == 3, "each stage is one separate fixture CLI process"
            # Neither connector ever saw the other workspace's jobs, and neither opened a local database.
            for member in members:
                other = next(item for item in members if item is not member)
                log = _connector_log(member["project"])
                for job_id in member["job_ids"]:
                    assert job_id in log, "a connector logs every stage it claimed itself"
                for job_id in other["job_ids"]:
                    assert job_id not in log, "a connector must never see another workspace's stage job"
                assert not Path(_member_env(fixture)["AGENT_CATALOG_PATH"]).exists(), \
                    "a member connector never opens a local platform database"
        finally:
            for member in members:
                _halt_worker(member["worker"])
            for member in members:
                try:
                    member["worker"].wait(timeout=30)
                finally:
                    member["log"].close()
        assert "Traceback" not in coordinator.tail()


def test_owner_approval_runs_the_module_the_member_connector_produced(tmp_path):
    """The produced module is approved and executed locally over the pinned CSV through real cells.

    Single-actor proof, and reported as such: in this local trusted-proxy fixture the author of the
    proposal and the approving owner are the same ``local-user`` actor. An owner approving a
    *different* member's frozen proposal is not possible in the shipped code yet -- the approval
    route requires the workspace/machine owner while the proposal validator requires
    ``request.created_by == approving actor`` -- so this test pins that provenance rather than
    claiming a team-wide proposal-to-run.
    """
    fixture = _fixture_script(tmp_path)
    with _Coordinator(tmp_path) as coordinator:
        env = coordinator.env
        project = _project(tmp_path, "member-processing")
        workspace_id = _workspace(env, coordinator.origin, project, "member-processing")
        experiment_id = _experiment(env, coordinator.origin, project, workspace_id, tmp_path, "processing")
        digest = _processing_setup(coordinator, env, project, workspace_id, tmp_path, "processing")
        worker, log = _start_worker(coordinator.origin, project, workspace_id, _member_env(fixture))
        try:
            _wait(lambda: "idle" in _connector_log(project), message="the member connector never reached its idle poll")
            client = coordinator.client()
            created = _submit(client, workspace_id, _processing_body(experiment_id, digest))
            request_id = created["id"]
            record = _wait(lambda: _request(client, workspace_id, request_id).get("status")
                           in {"SUCCEEDED", "FAILED", "WAITING_USER"} and _request(client, workspace_id, request_id),
                           message="the processing proposal never completed")
            assert record["status"] == "SUCCEEDED", (record, coordinator.tail())
            assert record["created_by"] == "local-user", "the proposal author is reported as authored"
            assert record["metrics_allowed"] is False and record["report"]["evidence"]["code_check"] == "passed"
            source = Path(coordinator.catalog).parent / "research" / request_id / "source" / "workload.py"
            assert source.read_text(encoding="utf-8") == WORKLOAD
        finally:
            _halt_worker(worker)
            worker.wait(timeout=30)
            log.close()
        approved, _ = _cli(env, coordinator.origin, workspace_id, "run", "accept-proposal", request_id,
                           "--idempotency-key", "member-approval-1", project=project)
        run_id = approved["id"]
        run = _wait(lambda: _cli(env, coordinator.origin, workspace_id, "run", "show", run_id, project=project)[0]
                    if _cli(env, coordinator.origin, workspace_id, "run", "show", run_id, project=project)[0]["status"]
                    in {"SUCCEEDED", "FAILED", "CANCELLED", "SUBMISSION_UNCERTAIN"} else None,
                    message="the approved proposal run never finished")
        assert run["status"] == "SUCCEEDED", (run, coordinator.tail())
        assert run["metrics"] == {}
        artifacts, _ = _cli(env, coordinator.origin, workspace_id, "run", "artifacts", run_id, project=project)
        assert {"dataset", "summary", "report"}.issubset({item["kind"] for item in artifacts})
        dataset_artifact = next(item["id"] for item in artifacts if item["kind"] == "dataset")
        target = tmp_path / "processed.csv"
        _cli(env, coordinator.origin, workspace_id, "run", "artifact", run_id, dataset_artifact,
             "--output", str(target), project=project)
        rows = list(csv.DictReader(target.read_text(encoding="utf-8").splitlines()))
        assert [(int(row["value"]), int(row["cumulative_processed_value"])) for row in rows] == [(1, 2), (2, 6), (3, 12)]
        bundles = list((Path(coordinator.catalog).parent / "artifacts").rglob("notebook.ipynb"))
        assert len(bundles) == 1, bundles
        bundle = bundles[0].parent
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        # The run is bound to this proposal's frozen pins, not to whatever the source tree says now.
        assert manifest["research_proposal"]["request_id"] == request_id
        assert manifest["research_proposal"]["data_sha256"] == hashlib.sha256(CSV_BYTES).hexdigest()
        assert manifest["recipe"] == "etc.processing_csv" and manifest["preflight"]["enabled"] is True
        # Author and approver are separate roles in the persisted execution facts. In this local
        # fixture they are the same single actor; approving another member's proposal is the
        # integration gap this unit reports, and the assertion below pins both roles explicitly.
        executions, _ = _cli(env, coordinator.origin, workspace_id, "request", "executions", request_id,
                             project=project)
        entries = executions if isinstance(executions, list) else next(
            (value for value in executions.values() if isinstance(value, list)), [])
        attempt = next(item for item in entries if item.get("run_id") == run_id)
        assert attempt["approved_by"] == attempt["launched_by"] == record["created_by"] == "local-user"
        notebook = json.loads(bundles[0].read_text(encoding="utf-8"))
        assert len(notebook["cells"]) == 4
        assert [cell["metadata"]["tags"][1] for cell in notebook["cells"]] == ["config", "install", "run", "result"]
        output = bundle / "output"
        result = json.loads((output / "result.json").read_text(encoding="utf-8"))
        assert result["payload"] == {"rows": 3, "synthetic": False} and result["measurements"] == {}
        assert result["execution_evidence"]["metrics_available"] is False
        assert "Runtime and output contract verified: True" in (output / "report.md").read_text(encoding="utf-8")


def test_operator_interrupt_stops_the_local_cli_before_any_receipt(tmp_path):
    """Ctrl+C during an active stage kills the owned CLI child, reports nothing and exits."""
    fixture = _fixture_script(tmp_path)
    with _Coordinator(tmp_path) as coordinator:
        env = coordinator.env
        project = _project(tmp_path, "member-interrupt")
        workspace_id = _workspace(env, coordinator.origin, project, "member-interrupt")
        experiment_id = _experiment(env, coordinator.origin, project, workspace_id, tmp_path, "interrupt")
        worker, log = _start_worker(coordinator.origin, project, workspace_id,
                                    _member_env(fixture, mode="timeout"))
        try:
            _wait(lambda: "idle" in _connector_log(project), message="the member connector never reached its idle poll")
            client = coordinator.client()
            request_id = _submit(client, workspace_id, _training_body(experiment_id))["id"]
            claimed = _wait(lambda: next((row for row in _job_rows(coordinator.catalog, workspace_id)
                                          if row["state"] == "claimed" and row["request_id"] == request_id), None),
                            message="the member connector never claimed the first stage")
            stage_dir = project / ".runtime" / "member" / claimed["id"]
            child_pid = _wait(lambda: (json.loads((stage_dir / "fixture-cli.json").read_text(encoding="utf-8"))["pid"]
                                       if (stage_dir / "fixture-cli.json").is_file() else None),
                              message="the fixture CLI process never started")
            assert _process_alive(child_pid)
            _halt_worker(worker)
            worker.wait(timeout=30)
            assert worker.returncode == 130, (worker.returncode, _connector_log(project))
            assert _wait(lambda: not _process_alive(child_pid), message="the owned CLI child survived Ctrl+C")
            row = next(row for row in _job_rows(coordinator.catalog, workspace_id) if row["id"] == claimed["id"])
            assert row["state"] != "done", "an interrupted stage must never report a finished result"
            assert _request(client, workspace_id, request_id)["status"] in {"PENDING", "RUNNING", "WAITING_USER"}
        finally:
            _stop_process(worker)
            log.close()
