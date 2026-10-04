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
import subprocess
import textwrap
from uuid import uuid4

from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.application.research_service import ResearchService
from agent_platform.execution.bundle import create_bundle
from agent_platform.infrastructure.persistence.research_proposal_inputs import LocalResearchProposalInputs
from agent_platform.ports.agent_runtime import RuntimeProgress, RuntimeResult
from agent_platform.ports.research_outputs import (ResearchOutputValidationError, module_contract_findings,
                                                  module_contract_sha256, normalize_module_contract)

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

    def __init__(self, workload: bytes, helper: bytes | None = None, extra: dict | None = None):
        self.calls: list[str] = []
        self.workload = workload
        self.helper = helper
        self.extra = dict(extra or {})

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
            files.update(self.extra)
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


def _submit_custom(platform, runtime, experiment, agent, *, task_kind, contract=None,
                   proposal_inputs=None):
    # The adapter is built exactly the way the running coordinator builds it, with the
    # default workloads root of this imported checkout and no injected override, unless
    # a case injects its own bounded port on purpose.
    if proposal_inputs is None:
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
    if run.status.value != "SUCCEEDED":
        bundle = Path(runtime.workbench.execution(run_id).bundle_ref)
        evidence = {str(path.relative_to(bundle)): path.read_text(encoding="utf-8", errors="replace")[-800:]
                    for path in sorted(bundle.rglob("*")) if path.is_file() and path.suffix in {".log", ".err", ".json", ".txt"}}
        raise AssertionError((run.status.value, run.error_message, evidence))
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
    # The zero is arithmetic on the pinned CSV (values 1,2,3 -> mean 2.0 -> |2.0-2.0|),
    # not a literal the module was told to return.
    workspace, runtime, _, _, _, done = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("abs(mean - 2.0)"),
        evaluation=_evaluation())
    request_id = done["id"]
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "custom-train-zero")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    assert run.metrics == {"rmse": 0.0}
    artifact = json.loads((Path(runtime.workbench.execution(run_id).bundle_ref)
                           / "output" / "report.json").read_text(encoding="utf-8"))
    assert artifact["mean"] == 2.0 and artifact["rows"] == 3
    attempt = _attempts(platform, workspace.id, request_id)["attempts"][0]
    assert attempt["scope"]["score_registered"] is True
    assert attempt["measured"] is True
    assert attempt["scope"]["evaluation_direction"] == "minimize"
    assert attempt["scope"]["evaluation_metric"] == "rmse"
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


def test_custom_approval_from_a_foreign_workspace_is_refused(platform):
    """A custom proposal is only approvable through its own workspace, creating nothing."""
    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper())
    other = platform.workspaces.create(name="Foreign", slug=f"foreign-{uuid4().hex}",
                                       actor_id="local-user")
    other_runtime = platform.workspace(other.id)
    with _client(platform) as client:
        response = _approve(client, other.id, request["id"], "foreign-approve-1")
    assert response.status_code in {403, 404}, response.text
    assert other_runtime.runs.list(workspace_id=other.id) == []
    assert runtime.runs.list(workspace_id=workspace.id) == []
    assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None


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


# ---------------------------------------------------------------------------
# Declared-contract strictness: every accepted shape is the reader's own shape
# ---------------------------------------------------------------------------

def _findings(contract):
    """Findings are reported against the request task kind, never the contract spelling."""
    requested = "TRAINING" if contract["task_kind"] in {"Training", "TRAINING"} else "Processing"
    return module_contract_findings(contract, task_kind=requested)


def test_module_contract_grammar_and_schema_strictness():
    """A declaration is honoured exactly or refused; nothing is silently dropped."""
    valid_processing = _contract()
    assert _findings(valid_processing) == []
    assert normalize_module_contract(valid_processing, task_kind="Processing")["editable_files"] == \
        ["workload.py", HELPER_NAME]

    valid_training = _contract(task_kind="Training", metric="rmse")
    assert _findings(valid_training) == []
    assert normalize_module_contract(valid_training, task_kind="TRAINING")["result_schema"] == {
        "kind": "registered-training-metric", "required_artifact_kinds": ["report"]}

    checkpoint = dict(valid_training, result_schema={
        "kind": "registered-training-metric", "checkpoint_validation": "structured-record-v1"})
    assert _findings(checkpoint) == []
    assert normalize_module_contract(checkpoint, task_kind="TRAINING")["result_schema"] == {
        "kind": "registered-training-metric", "required_artifact_kinds": ["checkpoint", "report"],
        "checkpoint_validation": "structured-record-v1"}

    def patched(**patch):
        return dict(valid_processing, **patch)

    def schema(**patch):
        return dict(valid_processing["result_schema"], **patch)

    types = dict(valid_processing["result_schema"]["required_payload_types"])
    refused = [
        # exactly one existing structural checkpoint validator spelling
        dict(valid_training, result_schema={"kind": "registered-training-metric",
                                            "checkpoint_validation": "structured-v1"}),
        # no nested declaration may be silently discarded
        dict(valid_training, result_schema={"kind": "registered-training-metric",
                                           "required_metrics": ["rmse"]}),
        patched(result_schema=schema(required_payload_types=dict(types, sneaky="string"))),
        patched(result_schema=schema(required_payload_fields=["rows"])),
        # version must be exactly the integer 1
        patched(version=True), patched(version="1"), patched(version=2), patched(version=1.0),
        # unknown top-level keys are refused, not ignored
        patched(data_spec={}), patched(provider="kaggle"),
        # task kind must match the declared recipe family
        patched(task_kind="TRAINING"),
        # owner run configuration cannot name a provider, endpoint or credential
        patched(run_config=dict(valid_processing["run_config"], provider="kaggle")),
        patched(run_config=dict(valid_processing["run_config"], model="gpt-6-luna")),
        patched(run_config=dict(valid_processing["run_config"], api_key="secret")),
        # dependencies are hash-pinned project-local wheels, never a remote source
        patched(dependencies=[{"name": "tiny", "version": "1.0.0", "sha256": "a" * 64,
                               "provider": "pypi"}]),
        patched(dependencies=[{"name": "tiny", "version": "1.0.0", "sha256": "a" * 64,
                               "url": "https://example.invalid/tiny.whl"}]),
        patched(dependencies=[{"name": "tiny", "version": "1.0.0", "sha256": "a" * 64,
                               "wheel_path": "somewhere/tiny-1.0.0-py3-none-any.whl"}]),
        patched(dependencies=[{"name": "tiny", "version": "1.0.0", "sha256": "abcd",
                               "wheel_path": "agent_platform/wheelhouse/tiny-1.0.0-py3-none-any.whl"}]),
        # the helper grammar is the adapter's own grammar: flat ASCII, 1..64 characters
        patched(editable_files=["workload.py", "source/pkg/mod.py"]),
        patched(editable_files=["workload.py", "source/*.py"]),
        patched(editable_files=["workload.py", "source/../evil.py"]),
        patched(editable_files=["workload.py", "source/caf\u00e9.py"]),
        patched(editable_files=["workload.py", "source/" + "a" * 65 + ".py"]),
        patched(editable_files=["workload.py", "source/mod.txt"]),
        patched(editable_files=["workload.py", "/abs/mod.py"]),
        patched(editable_files=["workload.py", "source\\mod.py"]),
        patched(editable_files=["workload.py", HELPER_NAME, HELPER_NAME]),
        patched(editable_files=[]), patched(editable_files=["workload.py"] * 7),
        # the template is one flat file directly under agent_platform/workloads
        patched(template={"path": "agent_platform/workloads/deep/x.py", "sha256": TEMPLATE_SHA256}),
        patched(template={"path": "agent_platform/other/x.py", "sha256": TEMPLATE_SHA256}),
        patched(template={"path": "agent_platform/workloads/x.txt", "sha256": TEMPLATE_SHA256}),
        patched(template={"path": TEMPLATE_PATH, "sha256": "abcd"}),
        patched(template={"path": TEMPLATE_PATH, "sha256": TEMPLATE_SHA256, "extra": 1}),
        patched(template=[]), patched(preflight={"enabled": True, "rows": 3, "extra": 1}),
        patched(max_file_bytes=0), patched(max_total_bytes=10 ** 12),
        # A JSON list or object where a payload type name belongs is a finding, not a crash.
        patched(result_schema=schema(required_payload_types=dict(types, rows=["integer"]))),
        patched(result_schema=schema(required_payload_types=dict(types, rows={"type": "integer"}))),
        patched(result_schema=schema(required_payload_types=dict(types, rows=1))),
        # The recipe grammar is the bundle's own ASCII grammar, never Unicode identifiers.
        patched(recipe="project.\u00e9"), patched(recipe="project."), patched(recipe="project.a b"),
        patched(recipe="Project.Custom"), patched(recipe="project.caf\u00e9_1"),
    ]
    for contract in refused:
        assert _findings(contract), contract
        try:
            normalize_module_contract(contract, task_kind=("TRAINING"
                                                           if contract["task_kind"] in {"Training", "TRAINING"}
                                                           else "Processing"))
        except ResearchOutputValidationError:
            continue
        raise AssertionError(f"a refused contract was normalized: {contract}")

    # An underscore-leading helper is adapter-valid, so it is accepted, not banned.
    assert _findings(patched(editable_files=["workload.py", "source/_private9.py"])) == []

    # The canonical digest covers every declared nested byte and excludes only itself,
    # so a contract edited while keeping its old digest field cannot keep its identity.
    normalized = normalize_module_contract(valid_processing, task_kind="Processing")
    digest = normalized["contract_sha256"]
    assert digest == module_contract_sha256(normalized) == module_contract_sha256(
        dict(normalized, contract_sha256="0" * 64))
    edited = json.loads(json.dumps(normalized))
    edited["result_schema"]["required_payload_types"]["rows"] = "string"
    assert module_contract_sha256(edited) != digest
    try:
        module_contract_sha256(dict(normalized, max_file_bytes=float("inf")))
    except ValueError:
        pass
    else:  # pragma: no cover - the canonical digest refuses non-finite bytes
        raise AssertionError("a non-finite contract was digestible")


# ---------------------------------------------------------------------------
# Owner drift after approval: refused before any run or job exists
# ---------------------------------------------------------------------------

def _refuse_approval(runtime, client, workspace_id, request_id, key, expect):
    response = _approve(client, workspace_id, request_id, key)
    assert response.status_code == 400, response.text
    assert expect in response.text, response.text
    assert runtime.runs.list(workspace_id=workspace_id) == []
    assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None


def test_owner_contract_and_data_drift_refuse_before_any_run(platform):
    """Contract and data drift after approval never reaches a launch.

    Every scope mutation is compared over the union of the declared snapshots, so a
    removed key, an added key, a null and a changed type are all drift. The template is
    the real read-only owner template of this checkout; the template-drift case lives in
    its own test with an injected temporary workloads root.
    """
    contract = dict(_contract())
    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper(),
        contract=contract)
    with _client(platform) as client:
        config = runtime.workbench.config()
        runtime.workbench.save_config(dict(config, baseline={"module_contract": dict(
            contract, max_file_bytes=131072)}))
        _refuse_approval(runtime, client, workspace.id, request["id"], "drift-contract-1",
                         "changed after the proposal was approved")
        runtime.workbench.save_config(config)

        approved_data = config["data"]
        mutations = [("replace", dict(approved_data, split="another-split")),
                     ("remove", {key: item for key, item in approved_data.items() if key != "split"}),
                     ("add", dict(approved_data, extra_scope="added")),
                     ("null", dict(approved_data, split=None)),
                     ("type", dict(approved_data, split=7))]
        for label, changed in mutations:
            runtime.workbench.save_config(dict(config, data=changed))
            _refuse_approval(runtime, client, workspace.id, request["id"], f"drift-data-{label}",
                             "scope changed after the proposal was pinned")
        runtime.workbench.save_config(config)

        # Restored to the approved object, the same request still launches and runs.
        response = _approve(client, workspace.id, request["id"], "drift-ok-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    assert run.metrics == {}


def test_custom_training_scope_drift_refuses_before_any_run(platform):
    """Custom Training refuses changed data and evaluation scope, not just bytes."""
    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("abs(mean - 2.0)"),
        contract=_contract(task_kind="Training", metric="rmse"), evaluation=_evaluation())
    with _client(platform) as client:
        config = runtime.workbench.config()
        runtime.workbench.save_config(dict(config, evaluation=dict(_evaluation(), seed=18)))
        _refuse_approval(runtime, client, workspace.id, request["id"], "train-eval-drift-1",
                         "was pinned")
        runtime.workbench.save_config(config)

        runtime.workbench.save_config(dict(config, data=dict(config["data"], split="another-split")))
        _refuse_approval(runtime, client, workspace.id, request["id"], "train-data-drift-1",
                         "was pinned")
        runtime.workbench.save_config(config)

        response = _approve(client, workspace.id, request["id"], "train-drift-ok-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    assert run.metrics == {"rmse": 0.0}


def test_approval_refuses_tampered_workload_and_helper_files(platform):
    """Proposal bytes edited after validation are refused, never re-pinned."""
    for tampered in ("workload.py", "source/features.py"):
        workspace, runtime, experiment, service, agent, request = _prepare_custom(
            platform, task_kind="Processing", workload=_processing_module(), helper=_helper())
        path = platform.catalog.data_dir / "research" / request["id"] / "source" / tampered
        assert path.is_file(), path
        path.write_bytes(path.read_bytes() + b"# owner edited the saved proposal file\n")
        with _client(platform) as client:
            _refuse_approval(runtime, client, workspace.id, request["id"],
                             f"tamper-{tampered.replace('/', '-')}", "Saved proposal")


# ---------------------------------------------------------------------------
# A narrow workload-only port, coder file violations and one real offline wheel
# ---------------------------------------------------------------------------

class _NarrowProposalPort:
    """The minimum workload-only port: no helper keyword and no extra reads."""

    def __init__(self, inner):
        self.inner = inner

    def read_proposal(self, request_id):
        return self.inner.read_proposal(request_id)

    def read_dataset(self, relative):
        return self.inner.read_dataset(relative)

    def read_workload_module(self, relative):
        return self.inner.read_workload_module(relative)


def _plain_processing_module() -> bytes:
    return (_processing_module().replace(b"from source.features import total\n", b"")
            .replace(b"total(values)", b"sum(values)"))


def test_workload_only_custom_module_runs_through_a_narrow_port(platform):
    """A module with no helpers never needs the helper keyword on the port at all."""
    contract = dict(_contract(), editable_files=["workload.py"])
    workspace, runtime, experiment = _workspace_with_contract(platform, contract,
                                                             task_kind="Processing")
    inner = LocalResearchProposalInputs(platform.catalog.data_dir / "research",
                                        platform.catalog.data_dir / "datasets")
    agent = CustomFixtureRuntime(_plain_processing_module())
    service, request = _submit_custom(platform, runtime, experiment, agent, task_kind="Processing",
                                      proposal_inputs=_NarrowProposalPort(inner))
    assert request["status"] == "PENDING" and request["missing_items"] == [], request
    done = service.run_fixture_or_authorized(request["id"])
    assert done["status"] == "SUCCEEDED", done
    with _client(platform) as client:
        response = _approve(client, workspace.id, request["id"], "narrow-approve-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        spec = runtime.runs.require(run_id).spec_snapshot["execution_spec"]
        assert spec["source_files"] == [] and spec["source_hashes"] == {}
    _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    bundle = Path(runtime.workbench.execution(run_id).bundle_ref)
    assert [str(path.relative_to(bundle)) for path in (bundle / "source").rglob("*")] == []
    assert json.loads((bundle / "output" / "report.json").read_text(encoding="utf-8"))["total"] == 6
    assert run.metrics == {}


def _park_only(platform, *, workload, helper=None, extra=None, contract=None):
    """A refused coder output parks the request with no run, no job and no extra role."""
    contract = contract if contract is not None else _contract()
    workspace, runtime, experiment = _workspace_with_contract(platform, contract,
                                                             task_kind="Processing")
    agent = CustomFixtureRuntime(workload, helper, extra)
    service, request = _submit_custom(platform, runtime, experiment, agent, task_kind="Processing")
    if request["status"] == "PENDING":
        request = service.run_fixture_or_authorized(request["id"])
    assert request["status"] in {"WAITING_USER", "FAILED"}, request
    assert request.get("report") is None
    assert runtime.runs.list(workspace_id=workspace.id) == []
    assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None
    assert agent.calls == ["planner", "coder"], agent.calls


def test_coder_file_violations_park_the_request_before_any_run(platform):
    """Undeclared, missing, oversize and non-text coder files never reach a run."""
    _park_only(platform, workload=_processing_module())                      # missing helper
    _park_only(platform, workload=_plain_processing_module(), helper=_helper(),
               extra={"source/undeclared.py": b"VALUE = 1\n"})               # undeclared helper
    _park_only(platform, workload=b"# padding\n" * 40_000)                   # oversize workload
    _park_only(platform, workload=b"\xff\xfe\x00\x01not source")             # non-text workload


def _build_probe_wheel(directory: Path) -> Path:
    """One tiny, real, project-local wheel built here and installed offline by pip."""
    import base64
    import zipfile
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "ailab_probe-0.0.1-py3-none-any.whl"
    dist = "ailab_probe-0.0.1.dist-info"
    entries = {
        "ailab_probe.py": b"PROBE_VALUE = 42\n",
        dist + "/METADATA": b"Metadata-Version: 2.1\nName: ailab-probe\nVersion: 0.0.1\n\n",
        dist + "/WHEEL": b"Wheel-Version: 1.0\nGenerator: ailab-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    rows = [f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},"
            f"{len(data)}" for name, data in entries.items()]
    rows.append(dist + "/RECORD,,")
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        archive.writestr(dist + "/RECORD", ("\n".join(rows) + "\n").encode("utf-8"))
    return wheel



# ---------------------------------------------------------------------------
# Post-launch integrity, resume refusal and the comparison boundary
# ---------------------------------------------------------------------------

def _reports(runtime, workspace, evidence=None):
    from agent_platform.application.research_execution_reports import ResearchExecutionReports
    return ResearchExecutionReports(workspace.id, runtime.workbench, runtime.run_repository,
                                    evidence if evidence is not None else runtime.workbench)


class _MissingArtifactEvidence:
    """The same collected evidence with one run's artifact rows withheld.

    The collected rows are durable, so a file deleted on disk after the fact does not
    change what was collected; withholding the row here is how a genuinely missing
    collected artifact is presented to the same verifier.
    """

    def __init__(self, inner, run_id):
        self.inner, self.run_id = inner, run_id

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def artifacts(self, run_id, offset, limit):
        if run_id == self.run_id:
            return []
        return self.inner.artifacts(run_id, offset, limit)


def test_post_launch_tampering_is_never_measured(platform):
    """A missing artifact, a changed contract or a bad metric is never a score."""
    from dataclasses import replace

    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("abs(mean - 2.0)"),
        contract=_contract(task_kind="Training", metric="rmse"), evaluation=_evaluation())
    with _client(platform) as client:
        response = _approve(client, workspace.id, request["id"], "integrity-approve-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    _run_queued(platform, runtime, run_id)
    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED", run.error_message
    reports = _reports(runtime, workspace)
    assert reports.build(request["id"])["attempts"][0]["measured"] is True

    # 1. A required collected artifact that is not there is never a measurement.
    withheld = _reports(runtime, workspace, _MissingArtifactEvidence(runtime.workbench, run_id))
    missing = withheld._verify(run)
    assert missing.metric is None and missing.reasons
    assert missing.missing, missing.missing

    # 2. A malformed, non-finite, out-of-range or mismatching persisted metric is never
    #    a measurement, and neither is a claim without its frozen evaluation entry.
    for bad in ({"rmse": float("inf")}, {"rmse": float("nan")}, {"rmse": 10 ** 400},
                {"rmse": "0.0"}, {"rmse": True}, {}):
        verification = reports._verify(replace(run, metrics=dict(bad)))
        assert verification.metric is None, (bad, verification.metric)
        assert verification.reasons, bad

    # 3. A contract edited inside the frozen spec while keeping its old digest field is
    #    refused by the recomputed canonical digest, and is never an approved attempt.
    snapshot = json.loads(json.dumps(run.spec_snapshot))
    snapshot["execution_spec"]["module_contract"]["max_file_bytes"] = 131072
    edited = replace(run, spec_snapshot=snapshot)
    assert "module_contract_pin_mismatch" in reports._verify(edited).reasons
    from agent_platform.application.research_execution_reports import _approved_attempt
    frozen = runtime.workbench.get_request(workspace.id, request["id"])
    assert _approved_attempt(run, frozen, request["id"], workspace.id) is True
    assert _approved_attempt(edited, frozen, request["id"], workspace.id) is False


def test_custom_training_resume_is_refused_without_creating_anything(platform):
    """A custom module run refuses resume through the real API and creates nothing."""
    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="TRAINING", workload=_training_module("abs(mean - 2.0)"),
        contract=_contract(task_kind="Training", metric="rmse"), evaluation=_evaluation())
    with _client(platform) as client:
        response = _approve(client, workspace.id, request["id"], "resume-approve-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    _run_queued(platform, runtime, run_id)
    assert runtime.runs.require(run_id).status.value == "SUCCEEDED"
    before = {run.id for run in runtime.runs.list(workspace_id=workspace.id)}
    with _client(platform) as client:
        response = client.post(f"/v1/workspaces/{workspace.id}/runs/{run_id}/resume",
                               json={"additional_steps": 1},
                               headers={"Idempotency-Key": "custom-resume-1"})
    assert response.status_code in {400, 409}, response.text
    # The honest refusal: only the bounded synthetic contract may resume at all.
    assert "resume" in response.text, response.text
    assert "synthetic" in response.text or "cannot be resumed" in response.text, response.text
    assert {run.id for run in runtime.runs.list(workspace_id=workspace.id)} == before
    assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None


def test_custom_code_variants_compare_through_the_existing_verdict(platform):
    """Same pinned data/evaluation, different owner code: the existing comparison applies.

    One run computes ``|mean - 2.0|`` (a real computed zero) and the other
    ``|mean - 5.0|`` (a real computed nonzero) on the same pinned three-row CSV, so the
    measured values differ only because the owner code differs.
    """
    from dataclasses import replace

    contract = _contract(task_kind="Training", metric="rmse")
    workspace, runtime, experiment = _workspace_with_contract(platform, contract,
                                                             task_kind="TRAINING",
                                                             evaluation=_evaluation())
    run_ids, request_ids = [], []
    for index, expression in enumerate(("abs(mean - 2.0)", "abs(mean - 5.0)")):
        agent = CustomFixtureRuntime(_training_module(expression))
        service, request = _submit_custom(platform, runtime, experiment, agent, task_kind="TRAINING")
        assert request["status"] == "PENDING" and request["missing_items"] == [], request
        done = service.run_fixture_or_authorized(request["id"])
        assert done["status"] == "SUCCEEDED", done
        request_ids.append(request["id"])
        with _client(platform) as client:
            response = _approve(client, workspace.id, request["id"], f"compare-{index}-approve")
            assert response.status_code == 202, response.text
            run_ids.append(response.json()["id"])
        _run_queued(platform, runtime, run_ids[-1])
        assert runtime.runs.require(run_ids[-1]).status.value == "SUCCEEDED"
    assert runtime.runs.require(run_ids[0]).metrics == {"rmse": 0.0}
    assert runtime.runs.require(run_ids[1]).metrics == {"rmse": 3.0}

    reports = _reports(runtime, workspace)
    report = reports.build(request_ids[0], reference_run_id=run_ids[1])
    assert report["comparison"]["state"] == "verdicts", report["comparison"]
    assert report["attempts"][0]["comparison"]["state"] == "verdict"
    verdict = report["attempts"][0]["comparison"]["verdict"]
    assert verdict["comparable"] is True, verdict
    assert verdict["metric"] == "rmse"
    assert verdict["left_run_id"] == run_ids[0] and verdict["right_run_id"] == run_ids[1]
    # Different owner code, identical pinned data, evaluation and configuration keys.
    assert verdict["source_changed"] is True
    assert verdict["data_identity_changed"] is False and verdict["evaluation_changed"] is False

    # The reference operand is held to the same proof as the primary one: mutating its
    # contract digest, its metric or its collected artifacts prevents the verdict too.
    primary, reference = runtime.runs.require(run_ids[0]), runtime.runs.require(run_ids[1])
    primary_verification, reference_verification = reports._verify(primary), reports._verify(reference)
    assert reports._attempt_comparison(primary, primary_verification, reference,
                                       reference_verification)["state"] == "verdict"

    snapshot = json.loads(json.dumps(reference.spec_snapshot))
    snapshot["execution_spec"]["module_contract"]["max_file_bytes"] = 131072
    edited = replace(reference, spec_snapshot=snapshot)
    assert "module_contract_pin_mismatch" in reports._verify(edited).reasons
    assert reports._attempt_comparison(primary, primary_verification, edited,
                                       reports._verify(edited))["state"] == "not_comparable"

    for bad in (float("inf"), float("nan"), 10 ** 400, "3.0", True):
        tampered = replace(reference, metrics={"rmse": bad})
        verification = reports._verify(tampered)
        assert verification.metric is None, (bad, verification.metric)
        assert reports._attempt_comparison(primary, primary_verification, tampered,
                                           verification)["state"] == "not_comparable"

    withheld = _reports(runtime, workspace, _MissingArtifactEvidence(runtime.workbench, run_ids[1]))
    assert reports._attempt_comparison(primary, primary_verification, reference,
                                       withheld._verify(reference))["state"] == "not_comparable"
    # Removing or nulling BOTH custom fields must not fall through to the builtin branch:
    # the frozen spec still carries the custom Research proposal identity, so the digest
    # proof is still required on either side.
    for side, target, other, other_verification in (
            ("reference", reference, primary, primary_verification),
            ("primary", primary, reference, reference_verification)):
        base_snapshot = json.loads(json.dumps(target.spec_snapshot))
        assert "module_contract" in base_snapshot["execution_spec"]
        for mutation in ("null-both", "remove-both"):
            mutated = json.loads(json.dumps(base_snapshot))
            execution = mutated["execution_spec"]
            if mutation == "null-both":
                execution["module_contract"] = None
                execution["module_contract_sha256"] = None
            else:
                execution.pop("module_contract", None)
                execution.pop("module_contract_sha256", None)
            edited = replace(target, spec_snapshot=mutated)
            verification = reports._verify(edited)
            assert "module_contract_pin_mismatch" in verification.reasons, (side, mutation, verification.reasons)
            assert verification.metric is None, (side, mutation)
            if side == "primary":
                pair = (edited, verification, other, other_verification)
            else:
                pair = (other, other_verification, edited, verification)
            assert reports._attempt_comparison(*pair)["state"] == "not_comparable", (side, mutation)
    # And the same mutation on the primary operand prevents it just as well.
    primary_snapshot = json.loads(json.dumps(primary.spec_snapshot))
    primary_snapshot["execution_spec"]["module_contract"]["max_file_bytes"] = 131072
    edited_primary = replace(primary, spec_snapshot=primary_snapshot)
    assert "module_contract_pin_mismatch" in reports._verify(edited_primary).reasons
    assert reports._attempt_comparison(edited_primary, reports._verify(edited_primary), reference,
                                       reference_verification)["state"] == "not_comparable"


def test_non_string_payload_type_and_unicode_recipe_park_with_zero_runtime_calls(platform):
    """Both invalid contracts are findings that park the request, never a crash."""
    cases = [("payload-type", dict(_contract(), result_schema=dict(
        _contract()["result_schema"], required_payload_types={
            "rows": ["integer"], "synthetic": "boolean",
            "column": "string", "transform": "string"}))),
        ("unicode-recipe", dict(_contract(), recipe="project.\u00e9"))]
    for label, contract in cases:
        assert _findings(contract), label
        workspace, runtime, experiment = _workspace_with_contract(platform, contract,
                                                                 task_kind="Processing")
        agent = CustomFixtureRuntime(_processing_module(), _helper())
        service, request = _submit_custom(platform, runtime, experiment, agent,
                                          task_kind="Processing")
        assert request["missing_items"], (label, request)
        _zero_runtime(workspace, runtime, agent, request)
def test_owner_declared_dependency_runs_through_the_real_pipeline(platform, tmp_path):
    """A coder-approved custom module really uses an owner-declared pinned wheel on CPU."""
    project = tmp_path / "isolated-project"
    wheel = _build_probe_wheel(project / "agent_platform" / "wheelhouse")
    (project / "agent_platform").mkdir(parents=True, exist_ok=True)
    (project / "agent_platform" / "__init__.py").write_bytes(
        (PROJECT_ROOT / "agent_platform" / "__init__.py").read_bytes())
    for name in ("bundle.py", "runner.py", "supervisor.py"):
        target = project / "agent_platform" / "execution" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((PROJECT_ROOT / "agent_platform" / "execution" / name).read_bytes())
    unrelated = tmp_path / "unrelated-sentinel-0.0.1-py3-none-any.whl"
    unrelated.write_bytes(b"pre-existing unrelated wheel bytes\n")
    sentinel = (hashlib.sha256(unrelated.read_bytes()).hexdigest(), unrelated.stat().st_size)
    wheelhouse = PROJECT_ROOT / "agent_platform" / "wheelhouse"
    listed_before = sorted(item.name for item in wheelhouse.iterdir()) if wheelhouse.is_dir() else None

    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    dependencies = [{"name": "ailab-probe", "version": "0.0.1",
                     "wheel_path": "agent_platform/wheelhouse/" + wheel.name, "sha256": digest}]
    module = (_processing_module()
              .replace(b"import csv, json\n", b"import csv, json\nimport ailab_probe\n")
              .replace(b'{"task_subtype": "Processing", "total": total(values)}',
                       b'{"task_subtype": "Processing", "total": total(values),'
                       b' "probe": ailab_probe.PROBE_VALUE}'))
    assert b"import ailab_probe" in module and b'"probe"' in module

    # The isolated temp project root is injected through the existing bundle-store seam,
    # so the declared wheel resolves without writing anything into the checkout.
    platform.project_root = project
    try:
        workspace, runtime, experiment, service, agent, request = _prepare_custom(
            platform, task_kind="Processing", workload=module, helper=_helper(),
            contract=dict(_contract(), dependencies=dependencies))
        with _client(platform) as client:
            response = _approve(client, workspace.id, request["id"], "wheel-e2e-1")
            assert response.status_code == 202, response.text
            run_id = response.json()["id"]
            spec = runtime.runs.require(run_id).spec_snapshot["execution_spec"]
            assert spec["module_contract"]["dependencies"] == dependencies
            assert spec["module_contract_sha256"] == spec["module_contract"]["contract_sha256"]
        _run_queued(platform, runtime, run_id)
        run = runtime.runs.require(run_id)
        assert run.status.value == "SUCCEEDED", run.error_message
        bundle = Path(runtime.workbench.execution(run_id).bundle_ref)
        assert (bundle / "wheelhouse" / wheel.name).read_bytes() == wheel.read_bytes()
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        assert digest in json.dumps(manifest, sort_keys=True)
        report = json.loads((bundle / "output" / "report.json").read_text(encoding="utf-8"))
        assert report["probe"] == 42 and report["total"] == 6
        attempt = _attempts(platform, workspace.id, request["id"])["attempts"][0]
        # ETC keeps its real contract: no registered metric, outputs_only, not measured -
        # the wheel import and the collected report payload are the evidence here.
        assert attempt["measured"] is False and attempt["metric"] is None, attempt
        assert attempt["scope"]["task_scope"] == "outputs_only", attempt["scope"]
        outputs = sorted(item.name for item in (bundle / "output").iterdir())
        assert "report.json" in outputs and len(outputs) >= 3, outputs
        assert run.metrics == {}
    finally:
        platform.project_root = PROJECT_ROOT
    assert (hashlib.sha256(unrelated.read_bytes()).hexdigest(), unrelated.stat().st_size) == sentinel
    listed_after = sorted(item.name for item in wheelhouse.iterdir()) if wheelhouse.is_dir() else None
    assert listed_after == listed_before


def test_owner_template_and_post_intent_drift_refuse(platform, tmp_path, monkeypatch):
    """Template hash drift refuses before intent and again after durable intent."""
    from agent_platform.apps import bootstrap as bootstrap_module

    workloads = tmp_path / "workloads"
    workloads.mkdir()
    template = workloads / "project_template.py"
    template.write_bytes((PROJECT_ROOT / TEMPLATE_PATH).read_bytes())
    original = bootstrap_module.LocalResearchProposalInputs

    def factory(research_root, data_root, **kwargs):
        return original(research_root, data_root, workloads_root=workloads, **kwargs)

    monkeypatch.setattr(bootstrap_module, "LocalResearchProposalInputs", factory)
    contract = dict(_contract())
    assert contract["template"]["sha256"] == hashlib.sha256(template.read_bytes()).hexdigest()
    workspace, runtime, experiment, service, agent, request = _prepare_custom(
        platform, task_kind="Processing", workload=_processing_module(), helper=_helper(),
        contract=contract)
    assert request["status"] == "SUCCEEDED" and request["missing_items"] == [], request

    template.write_bytes(template.read_bytes() + b"# owner edited the template\n")
    with _client(platform) as client:
        _refuse_approval(runtime, client, workspace.id, request["id"], "template-drift-pre",
                         "template changed after the proposal was approved")
    template.write_bytes((PROJECT_ROOT / TEMPLATE_PATH).read_bytes())
    with _client(platform) as client:
        response = _approve(client, workspace.id, request["id"], "template-drift-ok")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    assert len(runtime.runs.list(workspace_id=workspace.id)) == 1

    template.write_bytes(template.read_bytes() + b"# edited after durable intent\n")
    job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    assert job is not None
    platform._process_submission(runtime, job)
    run = runtime.runs.require(run_id)
    assert run.status.value in {"FAILED", "SUBMISSION_UNCERTAIN", "BLOCKED"}, run.status
    template.write_bytes((PROJECT_ROOT / TEMPLATE_PATH).read_bytes())
