"""Scoped CLI support for owner-declared local Python project workloads.

``ailab experiment create`` and ``ailab resource show|set`` are thin wrappers over the
existing ``POST .../experiments`` and ``GET|PUT .../config`` endpoints: an invalid or
unreadable file is refused before any HTTP call, the caller's JSON object is forwarded
once and unchanged, and no recipe, metric or schema is classified by the client.

The end-to-end case drives the real product CLI as an owned child process against a
real API over loopback HTTP, backed by a real temporary SQLite catalog and one genuine
owned local CPU run of the shipped example module. No developer catalog, credential,
provider or network dependency install is touched.
"""
from __future__ import annotations

import csv
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from agent_platform.sdk.client import ApiClient
from agent_platform.tests.test_project_template_workload import (COLUMN, RECIPE, RESULT_SCHEMA, SAMPLE, TEMPLATE,
                                                                VALUES)

PROJECT = Path(__file__).resolve().parents[2]


def _project(tmp_path, *, config=None):
    project = tmp_path / "project"
    (project / "agent_platform").mkdir(parents=True)
    if config is not None:
        (project / ".runtime").mkdir()
        (project / ".runtime" / "ailab.json").write_text(json.dumps(config), encoding="utf-8")
    return project


def _capture(monkeypatch, response):
    """Patch the CLI's ApiClient, recording (method, path, body, headers) calls."""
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
            return response

    monkeypatch.setattr(cli_module, "ApiClient", FakeClient)
    return calls


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_cli_experiment_create_forwards_one_caller_object_unchanged(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws/saved space"})
    spec = {"name": "Sample CSV processing", "objective": "process one pinned column", "code_ref": "local:project.sample_csv",
            "config": {"recipe": RECIPE, "workload_module": TEMPLATE, "task_subtype": "Processing",
                       "run_config": {"task_subtype": "Processing", "column": COLUMN, "transform": "normalize"},
                       "result_schema": RESULT_SCHEMA}}
    calls = _capture(monkeypatch, {"id": "exp_created"})
    assert cli_module.main(["--json", "--project", str(project), "experiment", "create",
                            "--file", str(_write(tmp_path / "spec.json", spec))]) == 0
    assert json.loads(capsys.readouterr().out) == {"id": "exp_created"}
    assert calls == [("POST", "/v1/workspaces/ws%2Fsaved%20space/experiments", spec, None)]


def test_cli_resource_set_replaces_one_section_and_keeps_the_others(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"})
    stored = {"baseline": {"name": "baseline"}, "data": {"old": True}, "evaluation": {"metric": "mse"}}
    calls = _capture(monkeypatch, stored)
    data = _write(tmp_path / "data.json", {"path": SAMPLE})
    assert cli_module.main(["--json", "--project", str(project), "resource", "set", "data", "--file", str(data)]) == 0
    assert json.loads(capsys.readouterr().out) == stored
    assert calls == [("GET", "/v1/workspaces/ws_saved/config", None, None),
                     ("PUT", "/v1/workspaces/ws_saved/config",
                      {"baseline": {"name": "baseline"}, "data": {"path": SAMPLE}, "evaluation": {"metric": "mse"}}, None)]


def test_cli_resource_show_reads_one_section_with_a_single_get(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project = _project(tmp_path, config={"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"})
    calls = _capture(monkeypatch, {"baseline": {}, "data": {"path": SAMPLE}, "evaluation": {}})
    assert cli_module.main(["--json", "--project", str(project), "resource", "show", "data"]) == 0
    assert json.loads(capsys.readouterr().out) == {"path": SAMPLE}
    assert calls == [("GET", "/v1/workspaces/ws_saved/config", None, None)]


def test_cli_project_commands_refuse_bad_input_before_http(tmp_path, monkeypatch, capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    config = {"api_url": "http://127.0.0.1:1", "workspace_id": "ws_saved"}
    project = _project(tmp_path, config=config)
    saved = (project / ".runtime" / "ailab.json").read_text(encoding="utf-8")
    calls = _capture(monkeypatch, {})
    missing = tmp_path / "absent.json"
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    array = _write(tmp_path / "array.json", [1, 2, 3])
    undecodable = tmp_path / "undecodable.json"
    undecodable.write_bytes(b'{"name": "\xff\xfe not utf-8"}')
    for group, command in (("experiment", ["experiment", "create", "--file", str(missing)]),
                           ("experiment", ["experiment", "create", "--file", str(malformed)]),
                           ("experiment", ["experiment", "create", "--file", str(array)]),
                           ("experiment", ["experiment", "create", "--file", str(undecodable)]),
                           ("resource", ["resource", "set", "evaluation", "--file", str(malformed)]),
                           ("resource", ["resource", "set", "evaluation", "--file", str(undecodable)]),
                           ("resource", ["resource", "set", "workloads", "--file", str(malformed)])):
        assert cli_module.main(["--json", "--project", str(project), *command]) == 2, (group, command)
        payload = json.loads(capsys.readouterr().out)
        assert payload["exit_code"] == 2 and payload["error"]
    bare = _project(tmp_path / "bare", config={"api_url": "http://127.0.0.1:1"})
    bare_config = bare / ".runtime" / "ailab.json"
    saved_bare = bare_config.read_text(encoding="utf-8")
    assert cli_module.main(["--json", "--project", str(bare), "experiment", "create",
                            "--file", str(_write(tmp_path / "spec.json", {"name": "x", "objective": "y"}))]) == 2
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2
    assert calls == []
    assert (project / ".runtime" / "ailab.json").read_text(encoding="utf-8") == saved
    assert bare_config.read_text(encoding="utf-8") == saved_bare


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _server_env(origin, catalog, account_root):
    """A hermetic child environment: real Settings names, every optional feature off.

    Ambient ``AGENT_*`` values are dropped first so a developer machine cannot switch a
    vendor, provider, Notion/W&B reader or Codex agent path on behind the test's back.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("AGENT_")}
    env.update({"PYTHONPATH": str(PROJECT), "AGENT_CATALOG_PATH": str(catalog),
                "AGENT_KAGGLE_ACCOUNT_ROOT": str(account_root), "AGENT_AUTH_MODE": "local",
                "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin,
                "AGENT_CODEX_CLI_ENABLED": "false", "AGENT_CODEX_MAX_MINUTES": "1", "AGENT_CODEX_MAX_REPAIRS": "0",
                "AGENT_WANDB_READER_ENABLED": "false", "AGENT_NOTION_TOKEN": "",
                "AGENT_GITHUB_CLIENT_ID": "", "AGENT_GITHUB_CLIENT_SECRET": "", "AGENT_GITHUB_ALLOWED_LOGINS": "",
                "AGENT_TAILSCALE_ALLOWED_LOGINS": "", "AGENT_TAILSCALE_OWNER_LOGIN": ""})
    return env


def _cli(env, origin, workspace_id, *command, expect=0, timeout=180, project=PROJECT):
    argv = [sys.executable, "-m", "agent_platform.apps.cli", "--project", str(project), "--api", origin,
            "--json", "--workspace", workspace_id, *command]
    child = subprocess.Popen(argv, cwd=PROJECT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    started = time.time()
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Reap the exact owned child before re-raising: no orphan is left running.
        child.kill()
        child.wait(timeout=30)
        raise
    receipt = {"pid": child.pid, "returncode": child.returncode, "seconds": round(time.time() - started, 2),
               "command": command}
    assert child.returncode == expect, (receipt, err, out)
    return (json.loads(out) if out.strip() else None), receipt


def test_real_cli_declares_and_runs_a_project_workload_over_owned_api(tmp_path):
    scoped_config = PROJECT / ".runtime" / "ailab.json"
    saved_scoped = scoped_config.read_bytes() if scoped_config.is_file() else None
    origin_dir = tmp_path / "owned"
    catalog = origin_dir / "catalog.sqlite3"
    origin_dir.mkdir(parents=True)
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    env = _server_env(origin, catalog, origin_dir / "accounts")
    log = (tmp_path / "owned-api.log").open("wb")
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                               "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                              cwd=PROJECT, env=env, stdout=log, stderr=subprocess.STDOUT, **options)
    receipts = []
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise RuntimeError(f"owned API exited during startup with {server.returncode}")
            try:
                if httpx.get(origin + "/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise TimeoutError("owned API did not become healthy")
        assert catalog.is_file(), "the owned server must create its own real SQLite catalog"

        # The real CLI child keeps its scoped state in a temporary project, so the
        # developer's own project config is neither read nor written by this test.
        cli_project = tmp_path / "cli-project"
        (cli_project / "agent_platform").mkdir(parents=True)
        (cli_project / ".runtime").mkdir(parents=True)
        created, receipt = _cli(env, origin, "pending", "workspace", "create", "Project CLI", "project-cli",
                                project=cli_project)
        receipts.append(receipt)
        workspace_id = created["id"]
        workspace_db = Path(catalog).parent / "workspaces" / f"{workspace_id}.sqlite3"

        def cli(*command, expect=0):
            return _cli(env, origin, workspace_id, *command, expect=expect, project=cli_project)

        data_file = _write(tmp_path / "data.json", {"path": SAMPLE})
        spec = {"name": "Sample CSV processing", "objective": "process one pinned CSV column locally",
                "change_summary": "declared local project workload", "validation_scope": "pinned bundle and preflight",
                "code_ref": f"local:{RECIPE}",
                "config": {"recipe": RECIPE, "workload_module": TEMPLATE, "task_subtype": "Processing",
                           "preflight": True, "timeout_seconds": 180,
                           "run_config": {"task_subtype": "Processing", "column": COLUMN, "transform": "normalize",
                                          "synthetic_data": True},
                           "result_schema": RESULT_SCHEMA}}
        spec_file = _write(tmp_path / "spec.json", spec)

        stored, receipt = cli("resource", "set", "data", "--file", str(data_file))
        receipts.append(receipt)
        assert stored["data"] == {"path": SAMPLE} and stored["evaluation"] == {}
        shown, receipt = cli("resource", "show", "data")
        receipts.append(receipt)
        assert shown == {"path": SAMPLE}
        experiment, receipt = cli("experiment", "create", "--file", str(spec_file))
        receipts.append(receipt)
        started, receipt = cli("run", "start", experiment["id"],
                                "--provider", "local", "--task-subtype", "Processing")
        receipts.append(receipt)
        run_id = started["id"]

        run = None
        end = time.monotonic() + 180
        while time.monotonic() < end:
            run, receipt = cli("run", "show", run_id)
            receipts.append(receipt)
            if run["status"] in {"SUCCEEDED", "FAILED", "CANCELLED", "SUBMISSION_UNCERTAIN"}:
                break
            time.sleep(0.2)
        assert run["status"] == "SUCCEEDED", (run, (tmp_path / "owned-api.log").read_text(errors="replace")[-2000:])
        assert not run["metrics"]
        artifacts, receipt = cli("run", "artifacts", run_id)
        receipts.append(receipt)
        kinds = {item["kind"] for item in artifacts}
        assert {"dataset", "summary", "report", "notebook", "source", "config", "manifest"}.issubset(kinds)
        assert "checkpoint" not in kinds
        summary_id = next(item["id"] for item in artifacts if item["kind"] == "summary")
        dataset_id = next(item["id"] for item in artifacts if item["kind"] == "dataset")
        summary_path = tmp_path / "summary.json"
        dataset_path = tmp_path / "processed.csv"
        _, receipt = cli("run", "artifact", run_id, summary_id, "--output", str(summary_path))
        receipts.append(receipt)
        _, receipt = cli("run", "artifact", run_id, dataset_id, "--output", str(dataset_path))
        receipts.append(receipt)
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["rows"] == len(VALUES) and summary["rows_in_file"] == len(VALUES)
        assert summary["synthetic"] is True and summary["transform"] == "normalize"
        assert summary["provenance"] == "owner-declared"
        assert summary["scope"]["synthetic_data"] is True
        rows = list(csv.DictReader(dataset_path.read_text(encoding="utf-8").splitlines()))
        assert len(rows) == len(VALUES) and rows[4][f"{COLUMN}_normalize"] == "1.000000"

        variant_spec = json.loads(json.dumps(spec))
        variant_spec["config"]["run_config"]["transform"] = "running_total"
        variant_spec["name"] = "Sample CSV running total"
        variant, receipt = cli("experiment", "create",
                                "--file", str(_write(tmp_path / "variant.json", variant_spec)))
        receipts.append(receipt)
        variant_run, receipt = cli("run", "start", variant["id"],
                                    "--provider", "local", "--task-subtype", "Processing")
        receipts.append(receipt)
        end = time.monotonic() + 180
        while time.monotonic() < end:
            variant_state, receipt = cli("run", "show", variant_run["id"])
            receipts.append(receipt)
            if variant_state["status"] in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.2)
        assert variant_state["status"] == "SUCCEEDED", variant_state
        diff, receipt = cli("run", "diff", run_id, variant_run["id"])
        receipts.append(receipt)
        assert diff["comparison"]["comparable"] is False
        assert "no registered metric" in json.dumps(diff["comparison"])
        requests, receipt = cli("requests", "list")
        receipts.append(receipt)
        assert requests == [], "a direct local run must not create a research request"
        assert workspace_db.is_file(), workspace_db
        assert (scoped_config.read_bytes() if scoped_config.is_file() else None) == saved_scoped, \
            "the real CLI must not read or write the developer's scoped project config"
        print("cli-receipts=" + json.dumps({"origin": origin, "catalog": str(catalog),
                                            "workspace_db": str(workspace_db), "server_pid": server.pid,
                                            "child_count": len(receipts), "children": receipts}))
    finally:
        if server.poll() is None:
            server.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        log.close()
