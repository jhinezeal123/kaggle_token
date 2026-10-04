"""The declared local Python project workload contract, exercised for real.

The template module is imported and run by the ordinary pinned harness: a real
temporary SQLite catalog, a real workspace, the real API, one genuine owned local CPU
process and the real collected artifacts. Nothing here starts an agent, a vendor
provider or a network dependency install, and no metric or checkpoint is invented.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.workloads import project_template

PROJECT = Path(__file__).resolve().parents[2]
TEMPLATE = "agent_platform/workloads/project_template.py"
SAMPLE = "agent_platform/data/project_template_sample.csv"
RECIPE = "project.sample_csv"
COLUMN = "value"
VALUES = [12.5, 15.0, 9.25, 11.75, 20.0, 7.5, 18.25, 13.0, 10.5, 16.75, 8.0, 14.25]

RESULT_SCHEMA = {"kind": "etc-task-output", "task_subtype": "Processing", "metrics_allowed": False,
                 "required_artifact_kinds": ["dataset", "summary", "report"],
                 "required_payload_fields": ["rows", "synthetic", "column", "transform"],
                 "required_payload_types": {"rows": "integer", "synthetic": "boolean",
                                            "column": "string", "transform": "string"}}


def _client(platform):
    return TestClient(create_app(platform=platform), base_url="http://127.0.0.1", client=("127.0.0.1", 50131))


def _runtime(platform, base):
    """The real workspace runtime for the workspace id carried by its API base path."""
    return platform.workspace(base.rsplit("/", 1)[-1])


def _bundle_envelope(workspace, run_id):
    """The pinned result envelope the runner wrote inside this run's immutable bundle."""
    receipt = workspace.workbench.execution(run_id)
    return json.loads((Path(receipt.bundle_ref) / "output" / "result.json").read_text(encoding="utf-8")), receipt


def _workspace(client, *, data_path=SAMPLE):
    created = client.post("/v1/workspaces", json={"name": "Project workloads", "slug": "project-workloads"})
    assert created.status_code == 201, created.text
    workspace_id = created.json()["id"]
    base = f"/v1/workspaces/{workspace_id}"
    config = client.put(base + "/config", json={"baseline": {}, "data": {"path": data_path}, "evaluation": {}})
    assert config.status_code == 200, config.text
    return base


def _experiment(client, base, *, column=COLUMN, transform="normalize", preflight=True, delay=None,
                result_schema=None, recipe=RECIPE, module=TEMPLATE, synthetic=True):
    run_config = {"task_subtype": "Processing", "column": column, "transform": transform,
                  "synthetic_data": synthetic}
    if delay is not None:
        run_config["delay_seconds"] = delay
    spec = {"name": "Sample CSV processing", "objective": "process one pinned CSV column locally",
            "change_summary": "declared local project workload", "validation_scope": "pinned bundle and preflight",
            "code_ref": f"local:{recipe}",
            "config": {"recipe": recipe, "workload_module": module, "task_subtype": "Processing",
                       "preflight": preflight, "timeout_seconds": 180,
                       "run_config": run_config,
                       "result_schema": RESULT_SCHEMA if result_schema is None else result_schema}}
    created = client.post(base + "/experiments", json=spec)
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _start(client, base, experiment_id, *, preflight=True):
    started = client.post(base + f"/experiments/{experiment_id}/runs",
                          json={"provider": "local", "task_subtype": "Processing", "preflight": preflight})
    assert started.status_code == 202, started.text
    return started.json()["id"]


def _wait(client, base, run_id, *, deadline=120.0, terminal=("SUCCEEDED", "FAILED", "CANCELLED", "SUBMISSION_UNCERTAIN")):
    end = time.monotonic() + deadline
    run = None
    while time.monotonic() < end:
        run = client.get(base + f"/runs/{run_id}").json()
        if run["status"] in terminal:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run did not settle: {run}")


def _artifact_bytes(client, base, run_id, kind):
    items = client.get(base + f"/runs/{run_id}/artifacts").json()
    artifact = next((item for item in items if item["kind"] == kind), None)
    assert artifact is not None, (kind, [item["kind"] for item in items])
    content = client.get(base + f"/runs/{run_id}/artifacts/{artifact['id']}/content")
    assert content.status_code == 200, content.text
    return content.content, items


def _context(tmp_path, *, config, column_values=None):
    """A direct context shaped exactly like execution/runner.py:112-117."""
    inputs_dir = tmp_path / "input"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    source = inputs_dir / "pinned.csv"
    if column_values is not None:
        rows = ["value,extra"] + [f"{value},x" for value in column_values]
        source.write_text("\n".join(rows) + "\n", encoding="utf-8")
    output = tmp_path / "output"
    return {"config": config, "input_dir": inputs_dir, "output_dir": output, "run_id": "run_" + "b" * 32,
            "source_sha256": "c" * 64, "data_sha256": "d" * 64,
            "inputs": {"kind": "file", "label": "pinned", "files": [{"path": "input/pinned.csv", "sha256": "e" * 64}]},
            "task_subtype": "Processing", "result_schema": RESULT_SCHEMA, "evaluation_sha256": "f" * 64,
            "compatibility_sha256": "a" * 64, "environment": {"python": "test", "device": "cpu"},
            "resume_state": None}


def test_template_reads_only_the_pinned_file_and_refuses_substitutes(tmp_path):
    context = _context(tmp_path, config={"column": COLUMN, "synthetic_data": True}, column_values=None)
    context["inputs"] = {"kind": "none", "label": "none", "files": []}
    with pytest.raises(ValueError, match="requires a pinned data file"):
        project_template.preflight(context)
    with pytest.raises(ValueError, match="requires a pinned data file"):
        project_template.run(context)
    declared_but_absent = _context(tmp_path / "absent", config={"column": COLUMN, "synthetic_data": True},
                                   column_values=None)
    with pytest.raises(ValueError, match="missing from the run bundle"):
        project_template.run(declared_but_absent)


def test_template_preflight_validates_a_bounded_sample_and_main_processes_the_file(tmp_path):
    context = _context(tmp_path, config={"column": COLUMN, "transform": "normalize", "synthetic_data": True},
                       column_values=VALUES)
    preflight = project_template.preflight(context)
    assert preflight["passed"] is True and preflight["scope"]["rows_checked"] == 5
    assert preflight["scope"]["synthetic_data"] is True and preflight["scope"]["provenance"] == "owner-declared"
    assert not (context["output_dir"] / "processed.csv").exists()
    assert json.loads((context["output_dir"] / "preflight-summary.json").read_text(encoding="utf-8"))["rows_checked"] == 5

    result = project_template.run(context)
    assert result["measurements"] == {}
    summary = json.loads((context["output_dir"] / "summary.json").read_text(encoding="utf-8"))
    assert summary["rows"] == len(VALUES) and summary["rows_in_file"] == len(VALUES)
    assert summary["subset_used"] is False and summary["synthetic"] is True
    assert summary["provenance"] == "owner-declared" and result["payload"]["provenance"] == "owner-declared"
    assert summary["maximum"] == 20.0 and summary["transformed_maximum"] == 1.0
    assert summary["transformed_total"] == pytest.approx(sum(VALUES) / 20.0)
    assert summary["scope"]["sampled_subset"] is False and "Full pinned file processed." == summary["scope"]["scope_note"]
    rows = list(csv.DictReader((context["output_dir"] / "processed.csv").read_text(encoding="utf-8").splitlines()))
    assert len(rows) == len(VALUES) and rows[4][f"{COLUMN}_normalize"] == "1.000000"
    assert {item["kind"] for item in result["artifacts"]} == {"dataset", "summary", "report"}


def test_template_refuses_missing_column_empty_and_non_finite_values(tmp_path):
    missing = _context(tmp_path / "missing", config={"column": "absent", "synthetic_data": True}, column_values=VALUES)
    with pytest.raises(ValueError, match="missing the declared column"):
        project_template.run(missing)
    with pytest.raises(ValueError, match="must be one of"):
        project_template.run(_context(tmp_path / "transform",
                                      config={"column": COLUMN, "transform": "median", "synthetic_data": True},
                                      column_values=VALUES))
    broken = _context(tmp_path / "broken", config={"column": COLUMN, "synthetic_data": True}, column_values=VALUES)
    (broken["input_dir"] / "pinned.csv").write_text("value,extra\n1,x\n,y\n3,z\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty 'value' value"):
        project_template.run(broken)
    nan = _context(tmp_path / "nan", config={"column": COLUMN, "synthetic_data": True}, column_values=VALUES)
    (nan["input_dir"] / "pinned.csv").write_text("value\n1\nnan\n3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-finite"):
        project_template.run(nan)


def test_declared_project_workload_runs_on_real_local_cpu_with_pinned_file(platform):
    with _client(platform) as client:
        base = _workspace(client)
        experiment_id = _experiment(client, base)
        run_id = _start(client, base, experiment_id)
        run = _wait(client, base, run_id)
        assert run["status"] == "SUCCEEDED", run
        assert not run["metrics"]
        summary, items = _artifact_bytes(client, base, run_id, "summary")
        summary = json.loads(summary)
        assert summary["rows"] == len(VALUES) and summary["subset_used"] is False
        assert summary["column"] == COLUMN and summary["transform"] == "normalize"
        assert summary["synthetic"] is True and summary["minimum"] == 7.5
        assert summary["provenance"] == "owner-declared" and summary["scope"]["synthetic_data"] is True
        processed, _ = _artifact_bytes(client, base, run_id, "dataset")
        rows = list(csv.DictReader(processed.decode("utf-8").splitlines()))
        assert len(rows) == len(VALUES) and rows[4][f"{COLUMN}_normalize"] == "1.000000"
        result_envelope, receipt = _bundle_envelope(_runtime(platform, base), run_id)
        assert result_envelope["preflight"] == "PASSED" and result_envelope["measurements"] == {}
        assert result_envelope["payload"]["rows"] == len(VALUES)
        assert result_envelope["payload"]["synthetic"] is True
        assert result_envelope["payload"]["provenance"] == "owner-declared"
        kinds = {item["kind"] for item in items}
        assert {"dataset", "summary", "report", "notebook", "source", "config", "manifest"}.issubset(kinds)
        assert "checkpoint" not in kinds and "test-results" not in kinds
        comparison = client.get(base + f"/runs/{run_id}/compare/{run_id}").json()
        assert comparison["comparable"] is False
        assert "no registered metric" in json.dumps(comparison)

        workspace = _runtime(platform, base)
        manifest = json.loads((Path(receipt.bundle_ref) / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["recipe"] == RECIPE and manifest["notebook_type"] == "ETC"
        assert manifest["task_subtype"] == "Processing" and manifest["result_schema"] == RESULT_SCHEMA
        assert manifest["preflight"]["enabled"] is True
        assert manifest["data_sha256"] == hashlib.sha256(json.dumps(
            {"inputs": manifest["inputs"]["files"], "declared": manifest["inputs"]["declared"]},
            sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        assert manifest["source"]["path"] == TEMPLATE
        assert manifest["source"]["sha256"] == hashlib.sha256((PROJECT / TEMPLATE).read_bytes()).hexdigest()
        assert manifest["inputs"]["files"][0]["path"] == "input/project_template_sample.csv"
        assert manifest["inputs"]["files"][0]["sha256"] == hashlib.sha256((PROJECT / SAMPLE).read_bytes()).hexdigest()
        assert manifest["inputs"]["files"][0]["source_path"] == SAMPLE
        assert manifest["inputs"]["declared"] == {"path": SAMPLE}
        notebook = json.loads((Path(receipt.bundle_ref) / "notebook.ipynb").read_text(encoding="utf-8"))
        assert [cell["id"].rsplit("-", 1)[-1] for cell in notebook["cells"]] == ["config", "install", "run", "result"]
        for cell in notebook["cells"]:
            source = "".join(cell["source"]).encode()
            assert hashlib.sha256(source).hexdigest() == cell["metadata"]["sha256"]
        assert workspace.workbench.list_requests() == []


def test_preflight_off_is_recorded_honestly_and_missing_column_fails_the_run(platform):
    with _client(platform) as client:
        base = _workspace(client)
        experiment_id = _experiment(client, base, preflight=False)
        run_id = _start(client, base, experiment_id, preflight=False)
        run = _wait(client, base, run_id)
        assert run["status"] == "SUCCEEDED", run
        envelope, _ = _bundle_envelope(_runtime(platform, base), run_id)
        assert envelope["preflight"] == "OFF"

        failing = _experiment(client, base, column="absent", preflight=True)
        failed_id = _start(client, base, failing)
        failed = _wait(client, base, failed_id)
        assert failed["status"] == "FAILED", failed
        kinds = {item["kind"] for item in client.get(base + f"/runs/{failed_id}/artifacts").json()}
        assert "dataset" not in kinds and "summary" not in kinds
        assert _runtime(platform, base).workbench.execution(failed_id) is not None


def test_bounded_read_stops_at_the_bound_and_refuses_an_oversized_file(tmp_path, monkeypatch):
    """No unbounded read: the counted iterator proves how many lines are actually pulled."""
    wide = tmp_path / "wide.csv"
    wide.write_text("value\n" + "\n".join(f"{index}.5" for index in range(1, 9)) + "\n,broken\n", encoding="utf-8")
    pulled = []
    watched = {wide}
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self not in watched:
            return handle

        class Counting:
            def __iter__(self):
                return self

            def __next__(self):
                line = next(handle)
                pulled.append(line)
                return line

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                handle.close()
                return False

        return Counting()

    monkeypatch.setattr(Path, "open", counting_open)
    # limit=3 keeps one row more than the bound, which is exactly what makes an oversized
    # input detectable without reading the rest of the file.
    assert project_template._read_rows(wide, COLUMN, limit=3) == [1.5, 2.5, 3.5, 4.5]
    assert len(pulled) == 5, "header plus limit+1 rows only"
    with pytest.raises(ValueError, match="empty 'value' value"):
        project_template._read_rows(wide, COLUMN)

    # The same bound through run(): a small patched MAX_ROWS, never a gigantic fixture.
    monkeypatch.setattr(project_template, "MAX_ROWS", 3)
    context = _context(tmp_path / "oversized", config={"column": COLUMN, "synthetic_data": True}, column_values=None)
    pinned = context["input_dir"] / "pinned.csv"
    pinned.write_text("value\n1\n2\n3\n4\n", encoding="utf-8")
    watched.add(pinned)
    pulled.clear()
    with pytest.raises(ValueError, match="exceeds the 3 row local limit"):
        project_template.run(context)
    assert len(pulled) == 5, "header plus MAX_ROWS+1 rows: the file is refused, not scanned"
    assert not context["output_dir"].exists(), "a refused input writes no artifact at all"


def test_non_finite_transform_or_aggregate_is_refused_before_any_artifact(tmp_path):
    """Overflow is an explanatory failure, never a passed preflight or an inf artifact."""
    for transform, reason in (("running_total", "Transform 'running_total' on the bounded sample"),
                              ("normalize", "Aggregating the processed rows")):
        context = _context(tmp_path / transform,
                           config={"column": COLUMN, "transform": transform, "synthetic_data": True},
                           column_values=[1e308, 1e308])
        preflight = project_template.preflight(context)
        assert preflight["passed"] is False, (transform, preflight)
        assert reason in preflight["reason"] and "non-finite" in preflight["reason"], preflight
        assert not (context["output_dir"] / "preflight-summary.json").exists()
        with pytest.raises(ValueError, match="non-finite"):
            project_template.run(context)
        assert not context["output_dir"].exists(), (transform, "refusal must write nothing")

    # Ordinary finite input keeps producing the ordinary finite outputs.
    ordinary = _context(tmp_path / "ordinary", config={"column": COLUMN, "synthetic_data": True}, column_values=VALUES)
    assert project_template.preflight(ordinary)["passed"] is True
    project_template.run(ordinary)
    summary = json.loads((ordinary["output_dir"] / "summary.json").read_text(encoding="utf-8"))
    assert summary["transformed_maximum"] == 1.0 and math.isfinite(summary["mean"])


def test_provenance_is_the_owners_declaration_and_is_never_inferred(tmp_path):
    undeclared = _context(tmp_path / "undeclared", config={"column": COLUMN}, column_values=VALUES)
    for call in (project_template.preflight, project_template.run):
        with pytest.raises(ValueError, match="config.synthetic_data"):
            call(undeclared)
    coerced = _context(tmp_path / "coerced", config={"column": COLUMN, "synthetic_data": 1}, column_values=VALUES)
    with pytest.raises(ValueError, match="config.synthetic_data"):
        project_template.run(coerced)

    declared_real = _context(tmp_path / "real", config={"column": COLUMN, "synthetic_data": False}, column_values=VALUES)
    preflight = project_template.preflight(declared_real)
    assert preflight["scope"]["synthetic_data"] is False and preflight["scope"]["provenance"] == "owner-declared"
    result = project_template.run(declared_real)
    summary = json.loads((declared_real["output_dir"] / "summary.json").read_text(encoding="utf-8"))
    assert summary["synthetic"] is False and result["payload"]["synthetic"] is False
    assert summary["provenance"] == "owner-declared" and result["payload"]["provenance"] == "owner-declared"


def test_an_overflowing_pinned_input_fails_the_run_with_no_output_artifact(platform):
    """The real platform run: preflight refuses the overflow, so main never writes a dataset."""
    staged = PROJECT / "agent_platform" / "data" / "_test_project_overflow.csv"
    staged.write_text("value\n1e308\n1e308\n", encoding="utf-8")
    try:
        with _client(platform) as client:
            base = _workspace(client, data_path="agent_platform/data/_test_project_overflow.csv")
            for transform in ("running_total", "normalize"):
                experiment_id = _experiment(client, base, transform=transform)
                run_id = _start(client, base, experiment_id)
                run = _wait(client, base, run_id)
                assert run["status"] == "FAILED", (transform, run)
                assert "Preflight failed" in json.dumps(run), (transform, run)
                kinds = {item["kind"] for item in client.get(base + f"/runs/{run_id}/artifacts").json()}
                assert "dataset" not in kinds and "summary" not in kinds, (transform, kinds)
    finally:
        staged.unlink()


def test_a_required_artifact_that_is_never_written_refuses_success(platform):
    with _client(platform) as client:
        base = _workspace(client)
        schema = {**RESULT_SCHEMA, "required_artifact_kinds": ["dataset", "summary", "report", "test-results"]}
        experiment_id = _experiment(client, base, result_schema=schema)
        run_id = _start(client, base, experiment_id)
        run = _wait(client, base, run_id)
        assert run["status"] == "FAILED", run
        kinds = {item["kind"] for item in client.get(base + f"/runs/{run_id}/artifacts").json()}
        assert "test-results" not in kinds and "dataset" not in kinds


def test_cancel_is_acknowledged_before_the_owned_cpu_process_is_terminal(platform):
    with _client(platform) as client:
        base = _workspace(client)
        experiment_id = _experiment(client, base, preflight=False, delay=12.0)
        run_id = _start(client, base, experiment_id, preflight=False)
        workspace = _runtime(platform, base)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if client.get(base + f"/runs/{run_id}").json()["status"] in {"STARTING", "RUNNING"}:
                break
            time.sleep(0.05)
        requested_at = time.monotonic()
        cancelled = client.post(base + f"/runs/{run_id}/cancel")
        assert cancelled.status_code in {200, 202, 204}, cancelled.text
        # The acknowledgement itself: the platform reports CANCEL_REQUESTED for the owned run.
        assert cancelled.json()["status"] == "CANCEL_REQUESTED"
        acknowledged = client.get(base + f"/runs/{run_id}").json()
        # The owned CPU process can already have been stopped between those two calls, so the
        # honest claim is "never SUCCEEDED": only CANCEL_REQUESTED or CANCELLED are valid here.
        assert acknowledged["status"] in {"CANCEL_REQUESTED", "CANCELLED"}, acknowledged
        settled = _wait(client, base, run_id)
        assert settled["status"] == "CANCELLED", settled
        # The workload was given a 12s delay: settling far sooner proves the owned process was
        # actually stopped rather than allowed to finish.
        assert time.monotonic() - requested_at < 8.0, "the owned CPU process must be stopped, not waited out"
        assert workspace.workbench.execution(run_id).state == "CANCELLED"
        assert workspace.workbench.cancel_operation_state(run_id) == "TERMINAL"
        kinds = {item["kind"] for item in client.get(base + f"/runs/{run_id}/artifacts").json()}
        assert "dataset" not in kinds and "summary" not in kinds
