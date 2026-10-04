"""Scoped CLI access to the measured execution report.

``ailab request executions`` is a thin, strictly read-only wrapper over
``GET /v1/workspaces/{workspace_id}/requests/{request_id}/executions``: it must
forward exactly the route's parameters (percent-encoded), render the route's own
JSON unchanged and never reclassify a measurement. These tests drive the shipped
parser/dispatch, and in the end-to-end case the real product CLI as an owned child
process against a real API over HTTP, backed by a real temporary SQLite catalog,
the existing deterministic proposal harness and one genuine local CPU run.

The proposal *source* comes from the existing deterministic fixture AgentRuntime:
no real agent CLI is started anywhere, and the only network is the loopback API of
this test itself. No developer catalog, account registry, database or settings file
is read or written.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest

from agent_platform.application.research_execution_reports import execution_cursor
from agent_platform.sdk.client import ApiClient
from agent_platform.tests import test_proposal_training_runs as training_harness
from agent_platform.tests import test_research_execution_reports as report_harness

PROJECT = Path(__file__).resolve().parents[2]
CURSOR = "2026-10-04T06:35:29.670195+07:00|run_" + "a" * 32


def _project(tmp_path, *, config=None):
    project = tmp_path / "project"
    (project / "agent_platform").mkdir(parents=True)
    if config is not None:
        (project / ".runtime").mkdir()
        (project / ".runtime" / "ailab.json").write_text(json.dumps(config), encoding="utf-8")
    return project


def _capture(monkeypatch, report, *, error=None):
    """Patch the CLI's ApiClient, returning the recorded (method, path, body, headers) calls."""
    import agent_platform.apps.cli.__main__ as cli_module
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        @staticmethod
        def scope(workspace):
            from urllib.parse import quote
            return "/v1/workspaces/" + quote(workspace, safe="")

        def call(self, method, path, body=None, headers=None):
            calls.append((method, path, body, headers))
            if error is not None:
                raise error
            return report

    monkeypatch.setattr(cli_module, "ApiClient", FakeClient)
    return calls


def _attempt(**overrides):
    attempt = {
        "run_id": "run_" + "a" * 32,
        "status": "SUCCEEDED",
        "measured": True,
        "scope": {"notebook_type": "TRAINING", "task_subtype": "Training", "recipe": "training.linear_synthetic",
                  "task_scope": "scored_training", "data": "synthetic", "official_score": False,
                  "evaluation_metric": "mse", "evaluation_direction": "min", "score_registered": True},
        "provenance": {"request_id": "req_1", "frozen": True, "context_sha256": "a" * 64, "diff_sha256": "b" * 64,
                       "source_sha256": "c" * 64, "data_sha256": None},
        "collected_evidence": {"state": "SUCCEEDED", "handle_recorded": True, "manifest_sha256": "d" * 64,
                               "bundle_ref": "runs/" + "a" * 32, "artifacts_truncated": False},
        "metric": {"name": "mse", "value": 0.5, "primary": True},
        "persisted_metric_claim": {"name": "mse", "value": 0.5, "primary": True},
        "artifacts": {"required_kinds": ["checkpoint"], "present_kinds": ["checkpoint"],
                      "missing_required_kinds": [], "inventory_complete": True, "inventory_limit": 500,
                      "items": [{"kind": "checkpoint", "relative_path": "output/checkpoint.json",
                                 "sha256": "e" * 64, "size_bytes": 128,
                                 "created_at": "2026-10-04T06:35:29+07:00"}]},
        "reasons": [],
        "comparison": {"state": "no_reference", "reference_run_id": None, "verdict": None},
    }
    attempt.update(overrides)
    return attempt


def _report(**overrides):
    """A route-shaped payload. Reason texts are abbreviated: the CLI passes them through."""
    report = {
        "kind": "measured_execution_report",
        "narrative": False,
        "source": "persisted_workspace_rows_and_collected_evidence",
        "workspace_id": "ws_saved",
        "request": {"id": "req_1", "status": "SUCCEEDED", "report": {"summary": "unmeasured proposal report"}},
        "page": {"limit": 25, "after": None, "returned": 1, "next_after": None, "truncated": False},
        "attempts": [_attempt()],
        "comparison": {"reference_run_id": None, "state": "no_reference", "verdicts": [],
                       "reason": "abbreviated reason text"},
        "integrity": {"unlinked_mismatched_rows": 0, "writes_performed": False, "measured_facts_only": True},
    }
    report.update(overrides)
    return report


def test_cli_executions_default_query_and_explicit_parameters(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    assert ApiClient.scope("ws/saved space") == "/v1/workspaces/ws%2Fsaved%20space"
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws/saved space"})
    report = _report()
    calls = _capture(monkeypatch, report)

    assert cli_module.main(["--json", "--project", str(project), "request", "executions", "req/one two"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert calls[-1] == ("GET", "/v1/workspaces/ws%2Fsaved%20space/requests/req%2Fone%20two/executions?limit=25",
                         None, None)

    assert cli_module.main(["--json", "--project", str(project), "request", "executions", "req_1",
                            "--reference-run-id", "run_ref", "--after", CURSOR, "--limit", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert calls[-1][0] == "GET" and calls[-1][2] is None and calls[-1][3] is None
    assert calls[-1][1] == ("/v1/workspaces/ws%2Fsaved%20space/requests/req_1/executions?limit=1"
                            "&reference_run_id=run_ref&after=2026-10-04T06%3A35%3A29.670195%2B07%3A00%7Crun_"
                            + "a" * 32)


def test_cli_executions_bounds_and_lengths_rejected_before_http(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"})
    calls = _capture(monkeypatch, _report())
    base = ["--json", "--project", str(project), "request", "executions", "req_1"]

    for limit in ("1", "100"):
        assert cli_module.main(base + ["--limit", limit]) == 0
        capsys.readouterr()
        assert calls[-1][1].endswith(f"/executions?limit={limit}")
    assert cli_module.main(base + ["--reference-run-id", "r" * 120, "--after", "c" * 200]) == 0
    capsys.readouterr()
    assert calls[-1][1] == ("/v1/workspaces/ws_saved/requests/req_1/executions?limit=25"
                            "&reference_run_id=" + "r" * 120 + "&after=" + "c" * 200)
    accepted = len(calls)

    for extra, message in ((["--limit", "0"], "between 1 and 100"), (["--limit", "101"], "between 1 and 100"),
                           (["--reference-run-id", "r" * 121], "1 to 120 characters"),
                           (["--reference-run-id", ""], "1 to 120 characters"),
                           (["--after", "c" * 201], "1 to 200 characters"),
                           (["--after", ""], "1 to 200 characters")):
        assert cli_module.main(base + extra) == 2
        assert message in json.loads(capsys.readouterr().out)["error"]
    assert len(calls) == accepted

    assert cli_module.main(base + ["--limit", "many"]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["exit_code"] == 2 and "invalid int value" in error["error"] and len(calls) == accepted


def test_cli_executions_missing_workspace_and_no_config_write(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1"})
    calls = _capture(monkeypatch, _report())

    assert cli_module.main(["--json", "--project", str(project), "request", "executions", "req_1"]) == 2
    assert "Select a workspace" in json.loads(capsys.readouterr().out)["error"] and calls == []

    bare = _project(tmp_path / "bare")
    assert cli_module.main(["--json", "--project", str(bare), "--api", "http://127.0.0.1:2",
                            "--workspace", "ws_explicit", "request", "executions", "req_1"]) == 0
    capsys.readouterr()
    assert calls[-1][1] == "/v1/workspaces/ws_explicit/requests/req_1/executions?limit=25"
    assert not (bare / ".runtime").exists()

def test_cli_executions_preserves_route_json_without_reclassification(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"})
    unmeasured = _attempt(run_id="run_" + "b" * 32, status="FAILED", measured=False, metric=None,
                          persisted_metric_claim=None, reasons=["persisted_metric_claim_absent",
                                                                "collected_evidence_not_succeeded"],
                          artifacts={"required_kinds": None, "present_kinds": [],
                                     "missing_required_kinds": None, "inventory_complete": True,
                                     "inventory_limit": 500, "items": []})
    payloads = [
        _report(attempts=[_attempt(), unmeasured],
                comparison={"reference_run_id": "run_ref", "reference_status": "SUCCEEDED",
                            "reference_notebook_type": "TRAINING", "reference_metric_name": "mse",
                            "state": "no_comparable_attempt", "verdicts": [], "reason": "abbreviated reason text"}),
        _report(attempts=[], page={"limit": 25, "after": None, "returned": 0, "next_after": CURSOR,
                                   "truncated": True},
                comparison={"reference_run_id": None, "state": "no_reference", "verdicts": [],
                            "reason": "abbreviated reason text"}),
    ]
    for payload in payloads:
        _capture(monkeypatch, payload)
        assert cli_module.main(["--json", "--project", str(project), "request", "executions", "req_1"]) == 0
        rendered = json.loads(capsys.readouterr().out)
        assert rendered == payload
        if payload["attempts"]:
            assert [item["measured"] for item in rendered["attempts"]] == [True, False]
            assert rendered["attempts"][1]["reasons"] == ["persisted_metric_claim_absent",
                                                          "collected_evidence_not_succeeded"]
        else:
            assert rendered["attempts"] == [] and rendered["page"]["next_after"] == CURSOR


def test_cli_executions_surfaces_api_errors_on_existing_exit_path(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    from agent_platform.sdk.client import ApiError
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"})

    for status, detail in ((404, "Unknown or cross-workspace reference run"), (422, "Execution report cursor must be")):
        calls = _capture(monkeypatch, None, error=ApiError(status, json.dumps({"detail": detail})))
        assert cli_module.main(["--json", "--project", str(project), "request", "executions", "req_1",
                                "--reference-run-id", "run_ref"]) == 4
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["status"] == status and detail in parsed["error"]
        assert [call[0] for call in calls] == ["GET"] and calls[0][2] is None and calls[0][3] is None


def _copy_tree(source, target):
    """Consistent copies: SQLite through the backup API, everything else byte-for-byte.

    Live lock files and SQLite sidecars of the source process are skipped by name:
    the backup API already produced a consistent database, and a stale ``-wal`` or a
    held ``coordinator.lock`` must not travel into the owned server.
    """
    copied, skipped = [], []
    for path in sorted(source.rglob("*")):
        if target in path.parents or path == target or not path.is_file():
            continue
        relative = path.relative_to(source)
        if path.suffix == ".lock" or path.name.endswith((".sqlite3-wal", ".sqlite3-shm")):
            skipped.append(relative.as_posix())
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".sqlite3":
            with sqlite3.connect(path) as src, sqlite3.connect(destination) as dst:
                src.backup(dst)
        else:
            shutil.copy2(path, destination)
        copied.append(relative.as_posix())
    return copied, skipped


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _server_env(origin, catalog, account_root):
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "SystemDrive")
           if key in os.environ}
    env.update({"PYTHONPATH": str(PROJECT), "AGENT_CATALOG_PATH": str(catalog),
                "AGENT_KAGGLE_ACCOUNT_ROOT": str(account_root), "AGENT_AUTH_MODE": "local",
                "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin})
    return env


def _read_only_dump(path):
    """Every persisted row of one SQLite file as a deterministic logical dump.

    Only reads are issued. A ``mode=ro`` URI is preferred; a WAL database can refuse a
    read-only handle while another process holds it open, so the fallback opens an
    ordinary connection and executes nothing but SELECT and ``iterdump``.
    """
    for attempt in range(4):
        db = None
        try:
            try:
                db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            except sqlite3.OperationalError:
                db = sqlite3.connect(path)
            tables = {name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                      for (name,) in db.execute(
                          "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}
            return tables, "\n".join(db.iterdump())
        except sqlite3.OperationalError:
            if attempt == 3:
                raise
            time.sleep(0.2)
        finally:
            if db is not None:
                db.close()


def _logical_snapshot(root):
    """Full-row snapshot of every SQLite file a served API can read."""
    snapshot = {}
    for path in sorted(root.rglob("*.sqlite3")):
        tables, dump = _read_only_dump(path)
        snapshot[path.relative_to(root).as_posix()] = {
            "tables": tables, "sha256": hashlib.sha256(dump.encode("utf-8")).hexdigest(), "dump": dump}
    return snapshot


def _merged_table_counts(snapshot):
    merged = {}
    for entry in snapshot.values():
        for name, count in entry["tables"].items():
            merged[name] = merged.get(name, 0) + count
    return merged


def _assert_server_snapshot_unchanged(before, after):
    """Full-row proof over the actual served files: file set, table counts and every dumped line."""
    assert sorted(before) == sorted(after), (sorted(before), sorted(after))
    for name, entry in before.items():
        other = after[name]
        assert other["tables"] == entry["tables"], (name, entry["tables"], other["tables"])
        if other["sha256"] != entry["sha256"]:
            expected_lines, actual_lines = entry["dump"].splitlines(), other["dump"].splitlines()
            assert len(expected_lines) == len(actual_lines), (name, len(expected_lines), len(actual_lines))
            for index, (expected, actual) in enumerate(zip(expected_lines, actual_lines)):
                assert expected == actual, (name, index, expected, actual)
        assert other["dump"] == entry["dump"], name


def test_scoped_cli_request_executions_matches_route_over_owned_api(tmp_path, platform):
    prepared = report_harness._training_success(platform)
    workspace_id = prepared.workspace.id
    request_id = prepared.request_id
    with training_harness._client(platform) as client:
        in_process = report_harness._get(client, workspace_id, request_id).json()
    assert in_process["attempts"] and in_process["attempts"][0]["measured"] is True

    server_dir = tmp_path / "owned-server"
    copied, skipped = _copy_tree(tmp_path, server_dir)
    assert "catalog.sqlite3" in copied and any(name.startswith("workspaces/") for name in copied)
    assert all(name.endswith(".lock") or ".sqlite3-" in name for name in skipped), skipped
    print("copied=" + json.dumps(copied) + " skipped=" + json.dumps(skipped))
    server_catalog = server_dir / "catalog.sqlite3"
    workspace_db = server_dir / "workspaces" / f"{workspace_id}.sqlite3"
    # Controls only: the harness databases the owned server was copied from. They are not
    # proof about the served files; the server-side snapshot below is that proof.
    before_rows = report_harness._run_snapshot(prepared.runtime, workspace_id)
    before_request = report_harness._request_snapshot(prepared.runtime, workspace_id, request_id)

    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    env = _server_env(origin, server_catalog, tmp_path / "owned-accounts")
    log = (tmp_path / "owned-server.log").open("wb")
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                               "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                              cwd=PROJECT, env=env, stdout=log, stderr=subprocess.STDOUT, **options)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise RuntimeError(f"Owned API exited during startup with {server.returncode}")
            try:
                if httpx.get(origin + "/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise TimeoutError("Owned API did not become healthy")

        # Taken from the actual served files, after health/identity initialization and before
        # any report request: every request/stage, run, job and event payload is in the dump.
        before_server = _logical_snapshot(server_dir)
        assert workspace_db.relative_to(server_dir).as_posix() in before_server, sorted(before_server)
        presence = _merged_table_counts(before_server)
        for table in ("requests", "runs", "jobs", "events", "run_execution"):
            assert presence.get(table, 0) >= 1, (table, presence)
        assert "request_stages" in presence, sorted(presence)
        server_dumps = "\n".join(entry["dump"] for entry in before_server.values())
        assert request_id in server_dumps and prepared.run_id in server_dumps
        assert "Propose a bounded synthetic training change" in server_dumps
        assert "run.submit" in server_dumps
        print("server-snapshot-before=" + json.dumps(
            {"files": {name: entry["tables"] for name, entry in before_server.items()},
             "sha256": {name: entry["sha256"] for name, entry in before_server.items()},
             "merged_counts": presence}))

        with httpx.Client(base_url=origin, timeout=15) as client:
            route = f"/v1/workspaces/{workspace_id}/requests/{request_id}/executions"
            direct = client.get(route).json()
            direct_reference = client.get(route, params={"reference_run_id": prepared.run_id}).json()
            direct_limited = client.get(route, params={"limit": 1}).json()
            cursor = execution_cursor(prepared.runtime.runs.require(prepared.run_id))
            assert "|" in cursor
            direct_after = client.get(route, params={"after": cursor}).json()
        assert direct == in_process and direct["attempts"][0]["measured"] is True
        assert direct_reference["comparison"]["state"] == "no_comparable_attempt"
        assert direct_reference["comparison"]["reference_run_id"] == prepared.run_id
        assert direct_reference["attempts"][0]["comparison"]["state"] == "self_reference"
        assert direct_limited["page"]["limit"] == 1 and direct_limited["page"]["returned"] == 1
        assert direct_after["page"]["after"] == cursor and direct_after["attempts"] == []

        receipts = []
        for extra, expected in (([], direct),
                                (["--reference-run-id", prepared.run_id], direct_reference),
                                (["--limit", "1"], direct_limited),
                                (["--after", cursor], direct_after)):
            command = [sys.executable, "-m", "agent_platform.apps.cli", "--project", str(PROJECT), "--api", origin,
                       "--workspace", workspace_id, "--json", "request", "executions", request_id, *extra]
            child = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True)
            started = time.time()
            try:
                out, err = child.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
            receipts.append({"pid": child.pid, "returncode": child.returncode, "seconds": round(time.time() - started, 2),
                             "command": command[1:], "cwd": str(tmp_path), "extra": extra})
            assert child.returncode == 0, err
            assert err == ""
            assert json.loads(out) == expected
        print("cli-child-receipts=" + json.dumps(receipts))
        print("owned-api=" + json.dumps({"pid": server.pid, "origin": origin, "catalog": str(server_catalog)}))

        after_server = _logical_snapshot(server_dir)
        _assert_server_snapshot_unchanged(before_server, after_server)
        print("server-snapshot-after=" + json.dumps(
            {"files": {name: entry["tables"] for name, entry in after_server.items()},
             "sha256": {name: entry["sha256"] for name, entry in after_server.items()},
             "unchanged": True}))

        # Controls only (see above): the fixture databases stayed untouched too.
        assert report_harness._run_snapshot(prepared.runtime, workspace_id) == before_rows
        assert report_harness._request_snapshot(prepared.runtime, workspace_id, request_id) == before_request
    finally:
        if server.poll() is None:
            server.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        log.close()
    if os.name == "nt":
        assert server.returncode in {0, 3}
    else:
        assert server.returncode in {0, -signal.SIGTERM}
