"""Owner-declared custom proposal modules: real service, real queue, real CPU runs.

Every case below drives the real ``ResearchService`` pipeline with a deterministic
offline fixture planner/coder/analyst, the real API and a real temporary SQLite
catalog, then runs the approved bundle through the real local CPU runner. No request
record, proposal source or helper layout is fabricated by the test: the helper file is
written by the coder path itself and read back from the persisted proposal directory.
No agent, vendor, provider, GPU or paid call is involved anywhere here.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import textwrap
from uuid import uuid4

from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.application.research_service import ResearchService
from agent_platform.execution.bundle import create_bundle
from agent_platform.infrastructure.persistence.research_proposal_inputs import LocalResearchProposalInputs
from agent_platform.ports.agent_runtime import RuntimeProgress, RuntimeResult
from agent_platform.ports.research_outputs import module_contract_sha256, normalize_module_contract

CSV_PATH = "agent_platform/data/custom-fixture.csv"
CSV_BYTES = b"value\n1\n2\n3\n"
CSV_SHA256 = hashlib.sha256(CSV_BYTES).hexdigest()
TEMPLATE_PATH = "agent_platform/workloads/project_template.py"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_SHA256 = hashlib.sha256((PROJECT_ROOT / TEMPLATE_PATH).read_bytes()).hexdigest()
HELPER_NAME = "source/features.py"


def _helper() -> bytes:
    return textwrap.dedent('''\
        def total(values):
            return sum(int(value) for value in values)
    ''').encode("utf-8")


def _processing_module() -> bytes:
    return textwrap.dedent('''\
        import csv, json
        from pathlib import Path
        from source.features import total

        def preflight(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                rows = [row["value"] for row in csv.DictReader(stream)]
            return {"passed": bool(rows), "rows": len(rows)}

        def run(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                values = [int(row["value"]) for row in csv.DictReader(stream)]
            column = context["config"]["column"]
            transform = context["config"]["transform"]
            output = Path(context["output_dir"])
            output.mkdir(parents=True, exist_ok=True)
            running = 0
            with (output / "processed.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["value", column])
                for value in values:
                    running += value * 2
                    writer.writerow([value, running])
            (output / "summary.json").write_text(json.dumps(
                {"rows": len(values), "synthetic": context["config"]["synthetic_data"],
                 "column": column, "transform": transform}), encoding="utf-8")
            (output / "report.json").write_text(json.dumps(
                {"task_subtype": "Processing", "total": total(values)}), encoding="utf-8")
            return {"measurements": {}, "payload": {"rows": len(values),
                "synthetic": context["config"]["synthetic_data"], "column": column,
                "transform": transform},
                "artifacts": [{"kind": "dataset", "path": "processed.csv"},
                              {"kind": "summary", "path": "summary.json"},
                              {"kind": "report", "path": "report.json"}]}
    ''').encode("utf-8")


def _training_module(metric_expression: str) -> bytes:
    return textwrap.dedent(f'''\
        import csv, json
        from pathlib import Path

        def preflight(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                rows = [row["value"] for row in csv.DictReader(stream)]
            return {{"passed": bool(rows), "rows": len(rows)}}

        def run(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                values = [float(row["value"]) for row in csv.DictReader(stream)]
            mean = sum(values) / len(values)
            error = {metric_expression}
            output = Path(context["output_dir"])
            output.mkdir(parents=True, exist_ok=True)
            (output / "report.json").write_text(json.dumps(
                {{"task_subtype": "Training", "rows": len(values), "mean": mean}}), encoding="utf-8")
            return {{"measurements": {{"rmse": error}}, "payload": {{}},
                    "artifacts": [{{"kind": "report", "path": "report.json"}}]}}
    ''').encode("utf-8")


def _contract(*, task_kind="Processing", metric=None):
    schema = ({"kind": "etc-task-output", "task_subtype": "Processing", "metrics_allowed": False,
               "required_artifact_kinds": ["dataset", "summary", "report"],
               "required_payload_fields": ["rows", "synthetic", "column", "transform"],
               "required_payload_types": {"rows": "integer", "synthetic": "boolean",
                                          "column": "string", "transform": "string"}}
              if metric is None else {"kind": "registered-training-metric"})
    return {
        "version": 1, "recipe": "project.custom_csv", "task_kind": task_kind,
        "template": {"path": TEMPLATE_PATH, "sha256": TEMPLATE_SHA256},
        "editable_files": ["workload.py", HELPER_NAME] if metric is None else ["workload.py"],
        "max_file_bytes": 262144, "max_total_bytes": 1048576,
        "run_config": {"column": "custom_value", "transform": "normalize",
                       "synthetic_data": True, "preflight_rows": 3},
        "preflight": {"enabled": True, "scope": "First three pinned rows", "rows": 3},
        "result_schema": schema, "dependencies": [],
    }


def _evaluation():
    return {"schema": "registered-metric-v1", "version": "1", "metric": "rmse",
            "direction": "minimize", "metrics": ["rmse"], "dataset": Path(CSV_PATH).name,
            "split": "fixed-three-row", "scope": "owner-declared pinned local CPU sample",
            "seed": 17,
            "synthetic_data_policy": "owner-declared pinned sample; not competition evidence"}


class CustomFixtureRuntime:
    """Deterministic offline stand-in for the three research roles; counts every call."""

    def __init__(self, workload: bytes, helper: bytes | None = None):
        self.calls: list[str] = []
        self.workload = workload
        self.helper = helper

    def run(self, request, progress, cancelled):
        self.calls.append(request.role)
        assert not cancelled()
        progress(RuntimeProgress(request.role, "fixture stage completed"))
        if request.role == "planner":
            return RuntimeResult(json.dumps({"objective": "propose one owner-declared module",
                                             "scope": "one explicit local CPU request",
                                             "change_summary": "prepare the declared module"}),
                                 session_id="custom-plan")
        if request.role == "coder":
            files = {"workload.py": self.workload}
            if self.helper is not None:
                files[HELPER_NAME] = self.helper
            return RuntimeResult("prepared", files=files, session_id="custom-code")
        return RuntimeResult(json.dumps({"summary": "Code parses; no measured execution is available.",
                                         "metrics": {}, "recommendations": []}),
                             session_id="custom-analysis")


def _client(platform):
    return TestClient(create_app(platform=platform), base_url="http://127.0.0.1",
                      client=("127.0.0.1", 50002))


def _approve(client, workspace_id, request_id, key):
    return client.post(f"/v1/workspaces/{workspace_id}/requests/{request_id}/run",
                       json={"confirm": True}, headers={"Idempotency-Key": key})


def _workspace_with_contract(platform, contract, *, task_kind, evaluation=None):
    platform.scheduler.stop()
    workspace = platform.workspaces.create(
        name="Custom module test", slug=f"custom-proposal-{uuid4().hex}", actor_id="local-user")
    runtime = platform.workspace(workspace.id)
    experiment = runtime.experiments.create(
        workspace_id=workspace.id, name="Custom CPU baseline", objective="Owner-declared module",
        actor_id="local-user", config={"run_config": {"owner": "custom"}})
    experiment = runtime.experiments.attach_code(
        experiment.id, code_ref="baseline:verified", notebook_path="baseline.ipynb",
        actor_id="local-user")
    dataset = platform.catalog.data_dir / "datasets" / Path(CSV_PATH).name
    dataset.parent.mkdir(parents=True, exist_ok=True)
    dataset.write_bytes(CSV_BYTES)
    runtime.workbench.save_config({
        "baseline": {"module_contract": contract},
        "data": {"path": CSV_PATH, "version": "sha256:" + CSV_SHA256,
                 "dataset_id": "sha256:" + CSV_SHA256,
                 "split": "fixed-three-row", "name": Path(CSV_PATH).name, "sha256": CSV_SHA256,
                 "official_score": False,
                 "notebook_type": "ETC" if task_kind == "Processing" else "TRAINING",
                 "expected_outputs": (["output/processed.csv", "output/report.json"]
                                      if task_kind == "Processing" else [])},
        "evaluation": evaluation or {},
    })
    return workspace, runtime, experiment


def _submit_custom(platform, runtime, experiment, agent, *, task_kind, contract=None):
    # The adapter is built exactly the way the running coordinator builds it, with the
    # default workloads root of this imported checkout and no injected override.
    proposal_inputs = LocalResearchProposalInputs(platform.catalog.data_dir / "research",
                                                  platform.catalog.data_dir / "datasets")
    service = ResearchService(workspace_id=experiment.workspace_id,
                              workbench=runtime.workbench,
                              artifact_root=platform.catalog.data_dir / "research", runtime=agent,
                              authorized_profile="fixture-acp", proposal_inputs=proposal_inputs)
    return service, service.submit("local-user", "Run the owner-declared module.", task_kind,
                                   "fixture-acp", runtime_kind="cli",
                                   budget={"max_minutes": 5, "max_repair_attempts": 0},
                                   autonomy="propose_only", baseline_id=experiment.id,
                                   idempotency_key=f"custom-request-{uuid4().hex}")


def _prepare_custom(platform, *, task_kind, workload, helper=None, contract=None, evaluation=None,
                    expect_waiting=False):
    """Submit a genuine request, run the deterministic proposal pipeline, return the pins."""
    contract = contract if contract is not None else _contract(
        task_kind="Training" if task_kind == "TRAINING" else "Processing",
        metric="rmse" if task_kind == "TRAINING" else None)
    workspace, runtime, experiment = _workspace_with_contract(
        platform, contract, task_kind=task_kind, evaluation=evaluation)
    agent = CustomFixtureRuntime(workload, helper)
    service, request = _submit_custom(platform, runtime, experiment, agent, task_kind=task_kind)
    if expect_waiting:
        return workspace, runtime, experiment, service, agent, request
    assert request["status"] == "PENDING" and request["missing_items"] == [], request
    done = service.run_fixture_or_authorized(request["id"])
    assert done["status"] == "SUCCEEDED", done
    assert done["report"]["evidence"]["source_executed"] is False
    return workspace, runtime, experiment, service, agent, done


def _run_queued(platform, runtime, run_id):
    job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    assert job and job.payload["run_id"] == run_id
    platform._process_submission(runtime, job)


def _attempts(platform, workspace_id, request_id):
    with _client(platform) as client:
        response = client.get(f"/v1/workspaces/{workspace_id}/requests/{request_id}/executions")
    assert response.status_code == 200, response.text
    return response.json()


def _zero_runtime(workspace, runtime, agent, request):
    assert request["status"] == "WAITING_USER", (
        request["status"], request.get("missing_items"), request.get("required_action"),
        runtime.workbench.config().get("baseline"))
    assert agent.calls == [], agent.calls
    assert runtime.runs.list(workspace_id=workspace.id) == []
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0


def test_custom_processing_module_with_declared_helper_runs_through_real_pipeline(platform):
    workspace, runtime, _, _, agent, done = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper())
    request_id = done["id"]
    declared = normalize_module_contract(_contract(), task_kind="Processing")
    # The coder path, not the test, persisted the declared helper: a declared
    # "source/features.py" is physically <request>/source/source/features.py.
    persisted = platform.catalog.data_dir / "research" / request_id / "source" / "source" / "features.py"
    assert persisted.read_bytes() == _helper()
    assert agent.calls == ["planner", "coder", "analyst"], agent.calls
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "custom-approve-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        assert _approve(client, workspace.id, request_id, "custom-approve-1").json()["id"] == run_id
        spec = runtime.runs.require(run_id).spec_snapshot["execution_spec"]
        assert spec["recipe"] == "project.custom_csv"
        assert spec["module_contract_sha256"] == module_contract_sha256(declared)
        assert spec["source_hashes"] == {HELPER_NAME: hashlib.sha256(_helper()).hexdigest()}
        _run_queued(platform, runtime, run_id)

    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    assert run.metrics == {}
    bundle = Path(runtime.workbench.execution(run_id).bundle_ref)
    # The rendered bundle keeps the declared namespace exactly once so the module's
    # "from source.features import total" import resolves inside the bundle.
    assert (bundle / "source" / "features.py").read_bytes() == _helper()
    assert not (bundle / "source" / "source").exists()
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["module_contract_sha256"] == module_contract_sha256(declared)
    assert manifest["preflight"] == {"enabled": True, "scope": "First three pinned rows"}
    result = json.loads((bundle / "output" / "result.json").read_text(encoding="utf-8"))
    assert result["measurements"] == {}
    assert result["payload"] == {"rows": 3, "synthetic": True, "column": "custom_value",
                                 "transform": "normalize"}
    report = json.loads((bundle / "output" / "report.json").read_text(encoding="utf-8"))
    assert report["total"] == 6
    attempt = _attempts(platform, workspace.id, request_id)["attempts"][0]
    assert attempt["scope"]["task_scope"] == "outputs_only"
    assert attempt["scope"]["recipe"] == "project.custom_csv"
    assert attempt["scope"]["data"] == "pinned_file"
    assert attempt["metric"] is None and attempt["measured"] is False


def test_custom_training_module_reports_a_real_registered_zero_metric(platform):
    workspace, runtime, _, _, _, done = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("0.0"), evaluation=_evaluation())
    request_id = done["id"]
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "custom-train-zero")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    assert run.metrics == {"rmse": 0.0}
    attempt = _attempts(platform, workspace.id, request_id)["attempts"][0]
    assert attempt["scope"]["score_registered"] is True
    assert attempt["scope"]["data"] == "pinned_file"
    assert attempt["measured"] is True
    assert attempt["metric"]["value"] == 0.0


def test_custom_training_non_finite_measurement_is_never_a_score(platform):
    workspace, runtime, _, _, _, done = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("float(10 ** 400)"),
        evaluation=_evaluation())
    request_id = done["id"]
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "custom-train-nonfinite")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        _run_queued(platform, runtime, run_id)
    assert runtime.runs.require(run_id).status.value != "SUCCEEDED"
    attempts = _attempts(platform, workspace.id, request_id)["attempts"]
    assert all(item["measured"] is False for item in attempts)
    assert all(item["metric"] is None for item in attempts)


def test_incomplete_contract_parks_request_before_planner_with_zero_runtime_calls(platform):
    contract = _contract()
    contract.pop("editable_files")
    contract["result_schema"].pop("required_payload_types")
    workspace, runtime, _, _, agent, request = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper(),
        contract=contract, expect_waiting=True)
    _zero_runtime(workspace, runtime, agent, request)
    assert any("editable_files" in item for item in request["missing_items"]), request["missing_items"]
    assert "baseline.module_contract" in request["required_action"]


def test_uncorroborated_template_parks_request_before_planner_with_zero_runtime_calls(platform):
    contract = _contract()
    contract["template"] = {"path": "agent_platform/workloads/not_a_declared_template.py",
                            "sha256": "0" * 64}
    workspace, runtime, _, _, agent, request = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper(),
        contract=contract, expect_waiting=True)
    _zero_runtime(workspace, runtime, agent, request)
    assert any("template" in item for item in request["missing_items"]), request["missing_items"]

    mismatched = _contract()
    mismatched["template"] = {"path": "agent_platform/workloads/etc_processing.py",
                              "sha256": "1" * 64}
    workspace2, runtime2, _, _, agent2, request2 = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper(),
        contract=mismatched, expect_waiting=True)
    _zero_runtime(workspace2, runtime2, agent2, request2)
    assert any("template.sha256" in item for item in request2["missing_items"]), request2["missing_items"]


def test_custom_approval_refuses_tampered_helper_and_replays_one_run(platform):
    workspace, runtime, _, _, _, done = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper())
    request_id = done["id"]
    helper_file = (platform.catalog.data_dir / "research" / request_id / "source" / "source"
                   / "features.py")
    helper_file.write_bytes(_helper() + b"\n# tampered\n")
    with _client(platform) as client:
        refused = _approve(client, workspace.id, request_id, "custom-tamper-1")
        assert refused.status_code == 400, refused.text
        assert runtime.runs.list(workspace_id=workspace.id) == []
        helper_file.write_bytes(_helper())
        accepted = _approve(client, workspace.id, request_id, "custom-tamper-2")
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        assert _approve(client, workspace.id, request_id, "custom-tamper-2").json()["id"] == run_id
        assert len(runtime.runs.list(workspace_id=workspace.id)) == 1


def test_custom_proposal_resume_is_refused_before_any_process(platform, tmp_path):
    workload_only = _contract()
    workload_only["editable_files"] = ["workload.py"]
    contract = normalize_module_contract(workload_only, task_kind="Processing")
    source = _processing_module()
    request_id = "req_" + "0" * 32
    spec = {"recipe": contract["recipe"], "notebook_type": "ETC", "task_subtype": "Processing",
            "source_path": f"research-proposals/{request_id}/workload.py",
            "source_sha256": hashlib.sha256(source).hexdigest(), "source_files": [],
            "module_contract": contract, "module_contract_sha256": contract["contract_sha256"],
            "config": {}, "evaluation": {}, "baseline": {}, "data_spec": {},
            "research_proposal": {"request_id": request_id, "context_sha256": "0" * 64,
                                  "diff_sha256": "0" * 64,
                                  "source_sha256": hashlib.sha256(source).hexdigest(),
                                  "data_sha256": None}}
    parent, parent_hash = create_bundle(tmp_path, "run_" + "a" * 32, dict(spec),
                                        project_root=PROJECT_ROOT, proposal_source=source)
    child = dict(spec, resume_bundle_ref=str(parent), resume_manifest_sha256=parent_hash,
                 parent_run_id="run_" + "a" * 32)
    try:
        create_bundle(tmp_path, "run_" + "b" * 32, child, project_root=PROJECT_ROOT,
                      proposal_source=source)
    except ValueError as exc:
        assert "cannot be resumed" in str(exc), str(exc)
    else:  # pragma: no cover - the refusal is the contract
        raise AssertionError("Custom proposal resume was not refused")
