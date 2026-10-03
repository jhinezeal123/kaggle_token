"""Owner-approved, explicitly synthetic Training proposals executed on the real local CPU path.

These tests exercise the shipped composition (temporary SQLite catalog, the real job queue, the
real LocalNotebookEnv/supervisor subprocess and the real bundle/result contracts). The only stand-in
is the deterministic in-process AgentRuntime used to produce the proposal source; it never launches a
real agent CLI and never touches the network.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import textwrap
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.application.comparison import compare_runs
from agent_platform.application.research_service import ResearchService
from agent_platform.domain.enums import RunStatus
from agent_platform.execution import bundle as execution_bundle
from agent_platform.execution.bundle import verify_notebook
from agent_platform.ports.agent_runtime import RuntimeProgress, RuntimeResult
from agent_platform.ports.errors import PermissionDeniedError
from agent_platform.ports.research_outputs import EDITABLE_WORKLOAD_RUNNER_REFERENCE, TRAINING_WORKLOAD_RUNNER_REFERENCE


SYNTHETIC_EVALUATION = {
    "schema": "synthetic_mse", "version": "1", "metric": "mse", "direction": "minimize",
    "dataset": "deterministic synthetic data", "split": "held-out synthetic point",
    "scope": "single-point smoke", "seed": 17,
    "synthetic_data_policy": "explicitly synthetic; not competition evidence",
}
# The admission pin identifies the synthetic declaration itself; it can never
# supply dataset bytes because no dataset path is allowed on this path.
SYNTHETIC_DATA = {
    "name": "synthetic deterministic CPU sample",
    "sha256": hashlib.sha256(SYNTHETIC_EVALUATION["synthetic_data_policy"].encode()).hexdigest(),
    "split": "held-out synthetic point",
}
# The reviewed Processing prompt contract must stay byte-for-byte identical.
ETC_REFERENCE_SHA256 = "4F6EA8D387ABFEB9D5F1C7E2BFED72C25912D23A9220A962D7F5BB3964BADEDF"


_TRAINING_WORKLOAD_TEMPLATE = textwrap.dedent(r'''
    import hashlib, json, os, time
    from pathlib import Path

    FAIL_AFTER = __FAIL_AFTER__


    def _atomic(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, path)


    def _telemetry(context, progress, metrics):
        payload = {"schema_version": 1, "run_id": context["run_id"],
                   "source_sha256": context["source_sha256"], "progress": progress,
                   "metrics": metrics, "observed_at": time.time()}
        with (Path(context["output_dir"]) / "telemetry.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=stream)


    def _state(context, config, step, weight, rate):
        return {"schema_version": 1, "step": step, "epoch": 0, "model": {"weight": weight},
                "optimizer": {"name": "SyntheticMomentum", "learning_rate": rate},
                "scheduler": None, "amp_scaler": None, "sampler_position": step, "config": config,
                "code_sha256": context["source_sha256"], "data_sha256": context["data_sha256"],
                "evaluation_sha256": context["evaluation_sha256"],
                "compatibility_sha256": context["compatibility_sha256"],
                "environment": context["environment"]}


    def preflight(context):
        config = context["config"]
        steps = max(1, int(config.get("steps", 40)))
        rate = float(config.get("learning_rate", 0.08))
        weight = 0.0
        for step in range(min(5, steps)):
            weight += rate * 0.5 * (2.0 - weight)
        state = _state(context, config, step + 1, weight, rate)
        raw = json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        _atomic(Path(context["output_dir"]) / "preflight-checkpoint.json", raw)
        restored = json.loads((Path(context["output_dir"]) / "preflight-checkpoint.json").read_text(encoding="utf-8"))
        passed = __PREFLIGHT_PASSED__
        return {"passed": passed, "scope": {"steps": step + 1, "device": "cpu", "data": "explicitly synthetic"}}


    MALFORMED_RECORD = {"schema_version": 1, "sha256": "0" * 64}


    def _write_checkpoint(context, config, step, weight, rate, path="checkpoint.json", malformed=False):
        state = _state(context, config, step, weight, rate)
        __CHECKPOINT_MUTATION__
        raw = json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        payload = MALFORMED_RECORD if malformed else __CHECKPOINT_RECORD__
        record = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        _atomic(Path(context["output_dir"]) / path, record)


    def run(context):
        __MAIN_MARKER__
        config = context["config"]
        steps = max(1, int(config.get("steps", 40)))
        rate = float(config.get("learning_rate", 0.08))
        delay = float(config.get("step_delay_seconds", 0))
        output = Path(context["output_dir"])
        target = 2.0
        weight = 0.0
        for step in range(steps):
            weight += rate * 0.5 * (target - weight)
            if delay:
                time.sleep(delay)
            if (step + 1) % max(1, steps // 10) == 0 or step + 1 == steps:
                _telemetry(context, (step + 1) / steps, {"mse": (weight - target) ** 2})
            if (step + 1) % 5 == 0 or step + 1 == steps:
                _write_checkpoint(context, config, step + 1, weight, rate, __CHECKPOINT_PATH__, __CHECKPOINT_MALFORMED__)
            if FAIL_AFTER is not None and step + 1 >= FAIL_AFTER:
                raise RuntimeError("synthetic proposal training failed after a verified checkpoint")
        __EXTRA_CHECKPOINTS__
        mse = (weight - target) ** 2
        (output / "report.json").write_text(json.dumps({"steps": steps, "final_weight": weight}, sort_keys=True), encoding="utf-8")
        return {"measurements": __MEASUREMENTS__, "payload": {"steps": steps, "seed": config.get("seed"), "final_weight": weight},
                "artifacts": __ARTIFACTS__}
''').lstrip()


def _training_source(*, fail_after=None, preflight_passed=None, measurements='{"mse": mse}',
                     artifacts='[{"kind": "checkpoint", "path": "checkpoint.json"}, {"kind": "report", "path": "report.json"}]',
                     main_marker=False, checkpoint_mode="valid"):
    mutation, record, malformed, extra = "", '{"state": state, "sha256": hashlib.sha256(raw).hexdigest()}', "False", "pass"
    if checkpoint_mode == "forged_pins":
        mutation = 'state["code_sha256"] = "0" * 64'
    elif checkpoint_mode == "runtime_mismatch":
        mutation = 'state["environment"] = {"python": "3.0.0", "device": "cpu", "amp": "not applicable"}'
    elif checkpoint_mode == "missing_state":
        record = '{"schema_version": 1, "sha256": "0" * 64}'
    elif checkpoint_mode == "malformed_then_valid":
        malformed = "True"
        extra = '_write_checkpoint(context, config, steps, weight, rate, "checkpoint-2.json")'
    elif checkpoint_mode == "valid_pair":
        extra = '_write_checkpoint(context, config, steps, weight, rate, "checkpoint-2.json")'
    else:
        assert checkpoint_mode == "valid", checkpoint_mode
    return (_TRAINING_WORKLOAD_TEMPLATE
            .replace("__FAIL_AFTER__", repr(fail_after))
            .replace("__PREFLIGHT_PASSED__", preflight_passed or
                     '(restored["sampler_position"] == step + 1 and restored["optimizer"]["name"] == "SyntheticMomentum")')
            .replace("__MEASUREMENTS__", measurements)
            .replace("__ARTIFACTS__", artifacts)
            .replace("__CHECKPOINT_MUTATION__", mutation or "pass")
            .replace("__CHECKPOINT_RECORD__", record)
            .replace("__CHECKPOINT_PATH__", '"checkpoint.json"')
            .replace("__CHECKPOINT_MALFORMED__", malformed)
            .replace("__EXTRA_CHECKPOINTS__", extra)
            .replace("__MAIN_MARKER__", 'Path(context["output_dir"], "main-started.marker").write_text("started", encoding="utf-8")'
                     if main_marker else "pass"))


class TrainingFixtureRuntime:
    """Deterministic offline stand-in for the three research roles."""

    def __init__(self, coder_source=None):
        self.prompts = {}
        source = coder_source if coder_source is not None else _training_source()
        self.coder_source = source.encode("utf-8") if isinstance(source, str) else source

    def run(self, request, progress, cancelled):
        self.prompts[request.role] = request.prompt
        assert not cancelled()
        progress(RuntimeProgress(request.role, "fixture stage completed"))
        if request.role == "planner":
            return RuntimeResult(json.dumps({"objective": "propose a bounded synthetic training change",
                                             "scope": "one explicit local CPU training request",
                                             "change_summary": "prepare a training proposal for owner review"}),
                                 session_id="training-plan")
        if request.role == "coder":
            return RuntimeResult("prepared", files={"workload.py": self.coder_source}, session_id="training-code")
        return RuntimeResult(json.dumps({"summary": "Code parses; no measured execution is available.",
                                         "metrics": {}, "recommendations": []}), session_id="training-analysis")


def _client(platform, base_url="http://127.0.0.1"):
    return TestClient(create_app(platform=platform), base_url=base_url, client=("127.0.0.1", 50000))


def _approve(client, workspace_id, request_id, key):
    return client.post(f"/v1/workspaces/{workspace_id}/requests/{request_id}/run",
                       json={"confirm": True}, headers={"Idempotency-Key": key})


def _prepare_training_proposal(platform, *, source=None, workspace=None, experiment=None, evaluation=None, data=None,
                               experiment_config=None, task_kind="TRAINING", steps=40, seed=17, expect_pending=True):
    """Submit a genuine Training request, run the deterministic proposal pipeline, return the pins."""
    platform.scheduler.stop()
    if workspace is None:
        workspace = platform.workspaces.create(name="Training proposal", slug=f"training-proposal-{uuid4().hex}",
                                               actor_id="local-user")
    runtime = platform.workspace(workspace.id)
    if experiment is None:
        config = {"recipe": "training.linear_synthetic", "run_config": {"steps": steps, "seed": seed}}
        config.update(experiment_config or {})
        experiment = runtime.experiments.create(workspace_id=workspace.id, name="Synthetic training baseline",
                                                objective="Explicitly synthetic local CPU training",
                                                actor_id="local-user", config=config)
        experiment = runtime.experiments.attach_code(experiment.id, code_ref="baseline:verified",
                                                     notebook_path="baseline.ipynb", actor_id="local-user")
    runtime.workbench.save_config({
        "baseline": {}, "data": dict(SYNTHETIC_DATA) if data is None else data,
        "evaluation": dict(SYNTHETIC_EVALUATION) if evaluation is None else evaluation,
    })
    agent = TrainingFixtureRuntime(source)
    service = ResearchService(workspace.id, runtime.workbench, platform.catalog.data_dir / "research", agent,
                              authorized_profile="fixture-acp")
    request = service.submit("local-user", "Propose a bounded synthetic training change", task_kind, "fixture-acp",
                             runtime_kind="cli", budget={"max_minutes": 5, "max_repair_attempts": 0},
                             autonomy="propose_only", baseline_id=experiment.id,
                             idempotency_key=f"training-request-{uuid4().hex}")
    if not expect_pending:
        assert request["status"] == "WAITING_USER" and "evaluation" in request["missing_items"], request
        return SimpleNamespace(workspace=workspace, runtime=runtime, experiment=experiment, request_id=request["id"],
                               service=service, agent=agent, evaluation=SYNTHETIC_EVALUATION)
    assert request["status"] == "PENDING" and request["missing_items"] == [], request
    done = service.run_fixture_or_authorized(request["id"])
    assert done["status"] == "SUCCEEDED" and done["report"]["evidence"]["source_executed"] is False, done
    return SimpleNamespace(workspace=workspace, runtime=runtime, experiment=experiment, request_id=request["id"],
                           service=service, agent=agent, evaluation=SYNTHETIC_EVALUATION)


def _run_queued(platform, runtime, run_id):
    job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    assert job and job.payload["run_id"] == run_id
    platform._process_submission(runtime, job)
    return runtime.runs.require(run_id)


def test_owner_approved_training_proposal_runs_real_local_cpu_training(platform):
    # A small real per-step delay makes intermediate telemetry observable through
    # the same monitor/telemetry path the direct training launch uses.
    prepared = _prepare_training_proposal(
        platform, experiment_config={"run_config": {"steps": 40, "seed": 17, "step_delay_seconds": 0.015}})
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "training-approval-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        replay = _approve(client, workspace.id, request_id, "training-approval-1")
        assert replay.status_code == 202 and replay.json()["id"] == run_id
        run = runtime.runs.require(run_id)
        spec = run.spec_snapshot["execution_spec"]
        assert spec["recipe"] == "training.linear_synthetic"
        assert spec["notebook_type"] == "TRAINING" and spec["task_subtype"] == "Training"
        assert spec["evaluation"] == SYNTHETIC_EVALUATION
        assert spec["data_path"] is None and spec["data_path_sha256"] is None and spec["data_spec"] == SYNTHETIC_DATA
        assert spec["data_spec"]["sha256"] == hashlib.sha256(SYNTHETIC_EVALUATION["synthetic_data_policy"].encode()).hexdigest()
        assert spec["source_files"] == [] and spec["source_hashes"] == {} and spec["dependencies"] == []
        assert spec["source_path"] == f"research-proposals/{request_id}/workload.py"
        assert spec["result_schema"] == {"kind": "registered-training-metric", "metric": "mse", "version": "1",
                                         "direction": "minimize", "required_artifact_kinds": ["checkpoint", "report"],
                                         "checkpoint_validation": "structured-record-v1"}
        assert execution_bundle.CHECKPOINT_VALIDATION_STRUCTURED == "structured-record-v1"
        assert spec["research_proposal"]["request_id"] == request_id
        assert spec["research_proposal"]["approved_by"] == "local-user"
        assert spec["research_proposal"]["data_sha256"] is None
        assert spec["preflight"] is True and spec["timeout_seconds"] == 60
        assert spec["config"] == {"steps": 40, "seed": 17, "learning_rate": 0.08, "step_delay_seconds": 0.015}
        assert run.provider == "local" and run.account_ref is None
        assert len(runtime.runs.list(workspace_id=workspace.id)) == 1

    run = _run_queued(platform, runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    assert run.progress == 1.0
    assert isinstance(run.metrics.get("mse"), float) and run.metrics["mse"] >= 0
    assert run.primary_metric_name == "mse"
    observations = [event for event in runtime.events.list(workspace.id) if event.event_type == "run.observed"]
    assert any(0 < event.payload["progress"] < 1 and "mse" in event.payload["metrics"] for event in observations)

    execution = runtime.workbench.execution(run_id)
    bundle = Path(execution.bundle_ref)
    verify_notebook(json.loads((bundle / "notebook.ipynb").read_text(encoding="utf-8")))
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["notebook_type"] == "TRAINING" and manifest["recipe"] == "training.linear_synthetic"
    assert manifest["inputs"]["kind"] == "synthetic" and manifest["inputs"]["files"] == []
    assert manifest["data_sha256"]
    assert manifest["research_proposal"]["request_id"] == request_id
    assert manifest["research_proposal"]["data_sha256"] is None
    assert manifest["research_proposal"]["source_sha256"] == manifest["source"]["sha256"]
    assert manifest["result_schema"]["checkpoint_validation"] == "structured-record-v1"
    preflight = json.loads((bundle / "output" / "preflight.json").read_text(encoding="utf-8"))
    assert preflight["status"] == "PASSED" and preflight["scope"] == "5 training steps or 3-row ETC check"
    assert preflight["measurements"]["scope"]["data"] == "explicitly synthetic"
    result = json.loads((bundle / "output" / "result.json").read_text(encoding="utf-8"))
    assert result["notebook_type"] == "TRAINING" and result["task_kind"] == "Training"
    assert set(result["measurements"]) == {"mse"} and result["measurements"]["mse"] == run.metrics["mse"]
    assert result["execution_evidence"] == {"source_executed": True, "runtime_verified": True, "measured_run_id": run_id,
                                           "metrics_available": True, "comparability": "UNVERIFIED", "official_score": False}
    artifacts = runtime.workbench.artifacts(run_id)
    kinds = {item["kind"] for item in artifacts}
    assert {"bundle", "notebook", "source", "config", "manifest", "report", "checkpoint"}.issubset(kinds)
    checkpoint = next(item for item in artifacts if item["kind"] == "checkpoint")
    assert checkpoint["relative_path"] == "output/checkpoint.json"
    assert checkpoint["sha256"] == hashlib.sha256((bundle / "output" / "checkpoint.json").read_bytes()).hexdigest()
    report = (bundle / "output" / "report.md").read_text(encoding="utf-8")
    assert "Metrics available: True" in report and "Official score: False" in report
    assert "Runtime and output contract verified: True" in report and "Comparability: UNVERIFIED" in report


def test_training_proposal_preflight_failure_stops_main_and_never_succeeds(platform):
    source = _training_source(preflight_passed="False", main_marker=True)
    prepared = _prepare_training_proposal(platform, source=source)
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "training-preflight-1")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, runtime, run_id)
    assert run.status == RunStatus.FAILED and run.metrics == {}
    execution = runtime.workbench.execution(run_id)
    bundle = Path(execution.bundle_ref)
    assert not (bundle / "output" / "main-started.marker").exists()
    assert not (bundle / "output" / "result.json").exists()
    assert not (bundle / "output" / "checkpoint.json").exists()
    assert not any(item["kind"] == "checkpoint" for item in runtime.workbench.artifacts(run_id))
    assert "Preflight failed" in run.error_message
    texts = [item["text"] for item in runtime.workbench.logs(run_id, limit=2000)["items"]]
    assert any("Preflight failed" in text for text in texts)
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0


def test_training_proposal_approval_rejects_tampered_or_unpinned_scope(platform):
    prepared = _prepare_training_proposal(platform)
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    source_file = platform.catalog.data_dir / "research" / request_id / "source" / "workload.py"
    source_file.write_bytes(source_file.read_bytes().replace(b"target = 2.0", b"target = 3.0"))
    with _client(platform) as client:
        tampered = _approve(client, workspace.id, request_id, "training-tampered-1")
    assert tampered.status_code == 400
    assert runtime.runs.list(workspace_id=workspace.id) == []
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0

    drifted = _prepare_training_proposal(platform)
    drifted.runtime.workbench.save_config({"evaluation": {**SYNTHETIC_EVALUATION, "metric": "rmse"}})
    with _client(platform) as client:
        changed = _approve(client, drifted.workspace.id, drifted.request_id, "training-drift-1")
    assert changed.status_code == 400
    assert "evaluation contract changed" in changed.json()["error"]
    assert drifted.runtime.runs.list(workspace_id=drifted.workspace.id) == []

    label_only = _prepare_training_proposal(platform)
    label_only.runtime.workbench.update_request_progress(
        label_only.workspace.id, label_only.request_id, status="SUCCEEDED", stage="analysis", state="SUCCEEDED",
        detail="Label-only Training request.", fields={"metrics_allowed": False, "evaluation": None},
    )
    with _client(platform) as client:
        refused = _approve(client, label_only.workspace.id, label_only.request_id, "training-label-only-1")
    assert refused.status_code == 400
    assert label_only.runtime.runs.list(workspace_id=label_only.workspace.id) == []
    assert label_only.runtime.jobs.counts_by_state().get("pending", 0) == 0

    foreign = _prepare_training_proposal(platform)
    with pytest.raises(PermissionDeniedError):
        foreign.runtime.research.build_proposal_execution_spec(foreign.request_id, "other-user", foreign.experiment)


@pytest.mark.parametrize("mutation,expected", [
    ("dataset_pin", "cannot pin a dataset path"),
    ("official_score", "cannot claim an official score"),
    ("evaluation_seed", "seed must be a bounded integer"),
    ("evaluation_incomplete", "Training evaluation schema is incomplete"),
    ("experiment_dependencies", "cannot pin dependency wheels"),
    ("experiment_source_files", "cannot pin additional source modules"),
    ("experiment_recipe", "requires the pinned training.linear_synthetic baseline recipe"),
])
def test_training_proposal_approval_rejects_real_data_score_and_unsupported_pins(platform, mutation, expected):
    kwargs = {}
    if mutation == "dataset_pin":
        kwargs["data"] = {**SYNTHETIC_DATA, "path": "agent_platform/data/proposal-fixture.csv"}
    elif mutation == "official_score":
        kwargs["data"] = {**SYNTHETIC_DATA, "official_score": True}
    elif mutation == "evaluation_seed":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "seed": "17"}
    elif mutation == "evaluation_incomplete":
        kwargs["evaluation"] = {key: value for key, value in SYNTHETIC_EVALUATION.items() if key != "synthetic_data_policy"}
    elif mutation == "experiment_dependencies":
        kwargs["experiment_config"] = {"dependencies": [{"name": "fixture-package", "version": "1.0.0",
                                                         "wheel_path": "agent_platform/wheelhouse/fixture.whl"}]}
    elif mutation == "experiment_source_files":
        kwargs["experiment_config"] = {"source_files": ["agent_platform/workloads/training_linear.py"]}
    elif mutation == "experiment_recipe":
        kwargs["experiment_config"] = {"recipe": "etc.processing_csv"}
    prepared = _prepare_training_proposal(platform, **kwargs)
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, f"training-{mutation}-1")
    assert response.status_code == 400, response.text
    assert expected in response.json()["error"]
    assert prepared.runtime.runs.list(workspace_id=prepared.workspace.id) == []
    assert prepared.runtime.jobs.counts_by_state().get("pending", 0) == 0


@pytest.mark.parametrize("mutation,expected", [
    ("schema_list", "Training evaluation schema is incomplete: schema"),
    ("version_boolean", "Training evaluation schema is incomplete: version"),
    ("dataset_boolean", "Training evaluation schema is incomplete: dataset"),
    ("split_number", "Training evaluation schema is incomplete: split"),
    ("metric_whitespace", "Training evaluation schema is incomplete: metric"),
    ("policy_whitespace", "Training evaluation schema is incomplete: synthetic_data_policy"),
    ("policy_boolean", "Training evaluation schema is incomplete: synthetic_data_policy"),
    ("metrics_text", "metric list must be a non-empty list of strings"),
    ("metrics_empty", "metric list must be a non-empty list of strings"),
    ("metrics_non_string", "metric list must be a non-empty list of strings"),
    ("metrics_without_primary", "metric list must be a non-empty list of strings"),
    ("data_notebook_type_etc", "must not declare another notebook type"),
    ("data_notebook_type_unknown", "must not declare another notebook type"),
])
def test_training_contract_fields_are_rejected_before_enqueue(platform, mutation, expected):
    kwargs = {}
    if mutation == "schema_list":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "schema": ["synthetic_mse"]}
    elif mutation == "version_boolean":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "version": True}
    elif mutation == "dataset_boolean":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "dataset": True}
    elif mutation == "split_number":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "split": 7}
    elif mutation == "metric_whitespace":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "metric": "  "}
    elif mutation == "policy_whitespace":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "synthetic_data_policy": "   "}
    elif mutation == "policy_boolean":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "synthetic_data_policy": True}
    elif mutation == "metrics_text":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "metrics": "mse"}
    elif mutation == "metrics_empty":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "metrics": []}
    elif mutation == "metrics_non_string":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "metrics": ["mse", 7]}
    elif mutation == "metrics_without_primary":
        kwargs["evaluation"] = {**SYNTHETIC_EVALUATION, "metrics": ["rmse"]}
    elif mutation == "data_notebook_type_etc":
        kwargs["data"] = {**SYNTHETIC_DATA, "notebook_type": "ETC"}
    else:
        kwargs["data"] = {**SYNTHETIC_DATA, "notebook_type": "Regression"}
    prepared = _prepare_training_proposal(platform, **kwargs)
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, f"training-contract-{mutation}")
    assert response.status_code == 400, response.text
    assert expected in response.json()["error"]
    assert prepared.runtime.runs.list(workspace_id=prepared.workspace.id) == []
    assert prepared.runtime.jobs.counts_by_state().get("pending", 0) == 0


@pytest.mark.parametrize("mutation", ["metric_list", "scope_number", "direction_number"])
def test_training_contract_wrong_types_are_refused_at_admission(platform, mutation):
    evaluation = {**SYNTHETIC_EVALUATION, **{
        "metric_list": {"metric": ["mse"]}, "scope_number": {"scope": 17}, "direction_number": {"direction": 5},
    }[mutation]}
    prepared = _prepare_training_proposal(platform, evaluation=evaluation, expect_pending=False)
    request = prepared.service.workbench.get_request(prepared.workspace.id, prepared.request_id)
    assert request["status"] == "WAITING_USER" and request["evaluation"] == evaluation
    assert "evaluation" in request["missing_items"]
    assert prepared.runtime.runs.list(workspace_id=prepared.workspace.id) == []
    assert prepared.runtime.jobs.counts_by_state().get("pending", 0) == 0


def test_training_data_may_declare_its_own_notebook_type(platform):
    prepared = _prepare_training_proposal(platform, data={**SYNTHETIC_DATA, "notebook_type": "TRAINING"})
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, "training-notebook-type-own")
    assert response.status_code == 202, response.text


def test_training_proposal_idempotency_and_restart_keep_one_durable_intent(platform, monkeypatch):
    prepared = _prepare_training_proposal(platform)
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    with _client(platform) as client:
        first = _approve(client, workspace.id, request_id, "training-restart-key")
        assert first.status_code == 202, first.text
    run_id = first.json()["id"]
    catalog_path = platform.catalog.path
    assert Path(catalog_path).is_file() and Path(catalog_path).stat().st_size > 0

    class EmptyInventory:
        def discover(self): return []
        def refresh(self, account_ref): raise AssertionError("unexpected account refresh")

    platform.close()
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory", lambda *args, **kwargs: EmptyInventory())
    restarted = Platform(Settings(catalog_path=catalog_path))
    restarted.initialize()
    try:
        restarted.scheduler.stop()
        runtime2 = restarted.workspace(workspace.id)
        other = _prepare_training_proposal(restarted, workspace=workspace, experiment=prepared.experiment)
        with _client(restarted) as client:
            replay = _approve(client, workspace.id, request_id, "training-restart-key")
            assert replay.status_code == 202 and replay.json()["id"] == run_id
            conflict = _approve(client, workspace.id, other.request_id, "training-restart-key")
            assert conflict.status_code == 409
        runs = runtime2.runs.list(workspace_id=workspace.id)
        assert [run.id for run in runs] == [run_id]
        assert runs[0].spec_snapshot["execution_spec"]["notebook_type"] == "TRAINING"
        assert runtime2.jobs.counts_by_state().get("pending", 0) == 1
    finally:
        restarted.close()


def test_failed_training_proposal_retains_verified_checkpoint_and_resume_is_refused(platform):
    source = _training_source(fail_after=5)
    prepared = _prepare_training_proposal(platform, source=source)
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id, "training-failed-1")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, runtime, run_id)
    assert run.status == RunStatus.FAILED
    execution = runtime.workbench.execution(run_id)
    bundle = Path(execution.bundle_ref)
    assert execution.state == "FAILED"
    assert not (bundle / "output" / "result.json").exists()
    logged = " ".join(item["text"] for item in runtime.workbench.logs(run_id, limit=2000)["items"])
    assert "synthetic proposal training failed after a verified checkpoint" in logged
    checkpoint = next(item for item in runtime.workbench.artifacts(run_id) if item["kind"] == "checkpoint")
    raw = (bundle / "output" / "checkpoint.json").read_bytes()
    assert checkpoint["sha256"] == hashlib.sha256(raw).hexdigest()
    record = json.loads(raw.decode("utf-8"))
    state = record["state"]
    assert record["sha256"] == hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":"),
                                                       allow_nan=False).encode()).hexdigest()
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert state["step"] == 5
    assert state["code_sha256"] == manifest["source"]["sha256"]
    assert state["data_sha256"] == manifest["data_sha256"]
    assert state["evaluation_sha256"] == manifest["evaluation_sha256"]
    assert state["compatibility_sha256"] == manifest["compatibility_sha256"]

    with _client(platform) as client:
        refused = client.post(f"/v1/workspaces/{workspace.id}/runs/{run_id}/resume", json={"additional_steps": 3},
                              headers={"Idempotency-Key": "training-resume-1"})
    assert refused.status_code == 409
    assert "not resumable in this checkpoint" in refused.json()["error"]
    assert len(runtime.runs.list(workspace_id=workspace.id)) == 1
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0

    stale = json.loads(raw.decode("utf-8"))
    stale["state"]["code_sha256"] = "0" * 64
    (bundle / "output" / "checkpoint.json").write_text(json.dumps(stale, sort_keys=True), encoding="utf-8")
    with pytest.raises(RuntimeError, match="state hash is invalid"):
        runtime.execution.notebook_env.collect_checkpoint(execution.handle)

    forged = json.loads(raw.decode("utf-8"))
    forged["state"]["code_sha256"] = "1" * 64
    forged["sha256"] = hashlib.sha256(json.dumps(forged["state"], sort_keys=True, separators=(",", ":"),
                                                 allow_nan=False).encode()).hexdigest()
    (bundle / "output" / "checkpoint.json").write_text(json.dumps(forged, sort_keys=True), encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs from its pinned"):
        runtime.execution.notebook_env.collect_checkpoint(execution.handle)
    (bundle / "output" / "checkpoint.json").write_bytes(raw)


@pytest.mark.parametrize("variant,expected", [
    ("unregistered", "outside its registered evaluation schema"),
    ("malformed", "missing its registered finite metric"),
    ("missing_checkpoint", "do not satisfy the declared artifact result schema"),
])
def test_training_proposal_result_cannot_fabricate_success(platform, variant, expected):
    if variant == "unregistered":
        source = _training_source(measurements='{"mse": mse, "accuracy": 0.9}')
    elif variant == "malformed":
        source = _training_source(measurements='{"mse": "not-a-number"}')
    else:
        source = _training_source(artifacts='[{"kind": "report", "path": "report.json"}]')
    prepared = _prepare_training_proposal(platform, source=source)
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, f"training-{variant}-1")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.FAILED, run.error_message
    execution = prepared.runtime.workbench.execution(run_id)
    assert execution.state == "FAILED"
    bundle = Path(execution.bundle_ref)
    assert not (bundle / "output" / "result.json").exists()
    logged = " ".join(item["text"] for item in prepared.runtime.workbench.logs(run_id, limit=2000)["items"])
    assert expected in (run.error_message or "") or expected in logged


@pytest.mark.parametrize("mode,expected", [
    ("missing_state", "Training checkpoint record is malformed"),
    ("forged_pins", "Training checkpoint differs from its pinned source, data or evaluation"),
    ("runtime_mismatch", "Training checkpoint Python environment differs from its pinned runtime"),
])
def test_success_checkpoint_record_must_be_structurally_valid(platform, mode, expected):
    # The workload genuinely returns a finite registered metric and declares a
    # checkpoint artifact, so only structural checkpoint acceptance can refuse it.
    prepared = _prepare_training_proposal(platform, source=_training_source(checkpoint_mode=mode))
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, f"training-checkpoint-{mode}")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.FAILED, f"{mode} checkpoint was accepted with status {run.status}"
    execution = prepared.runtime.workbench.execution(run_id)
    assert execution.state == "FAILED"
    bundle = Path(execution.bundle_ref)
    assert not (bundle / "output" / "result.json").exists()
    logged = " ".join(item["text"] for item in prepared.runtime.workbench.logs(run_id, limit=2000)["items"])
    assert expected in (run.error_message or "") or expected in logged
    assert not any(item["kind"] == "result" for item in prepared.runtime.workbench.artifacts(run_id))


def test_every_declared_checkpoint_record_must_be_structurally_valid(platform):
    # The malformed record is declared FIRST and a genuinely valid one LAST, so
    # no single "last" checkpoint may stand in for the unchecked earlier record.
    prepared = _prepare_training_proposal(platform, source=_training_source(
        checkpoint_mode="malformed_then_valid",
        artifacts='[{"kind": "checkpoint", "path": "checkpoint.json"},'
                  ' {"kind": "checkpoint", "path": "checkpoint-2.json"},'
                  ' {"kind": "report", "path": "report.json"}]'))
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, "training-checkpoint-history")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.FAILED, f"a malformed first checkpoint was accepted with status {run.status}"
    execution = prepared.runtime.workbench.execution(run_id)
    assert execution.state == "FAILED"
    bundle = Path(execution.bundle_ref)
    assert not (bundle / "output" / "result.json").exists()
    malformed = json.loads((bundle / "output" / "checkpoint.json").read_text(encoding="utf-8"))
    valid = json.loads((bundle / "output" / "checkpoint-2.json").read_text(encoding="utf-8"))
    assert "state" not in malformed
    assert valid["sha256"] == hashlib.sha256(json.dumps(valid["state"], sort_keys=True, separators=(",", ":"),
                                                       allow_nan=False).encode()).hexdigest()
    logged = " ".join(item["text"] for item in prepared.runtime.workbench.logs(run_id, limit=2000)["items"])
    assert "Training checkpoint record is malformed" in ((run.error_message or "") + " " + logged)


def test_multiple_valid_checkpoint_records_are_all_accepted(platform):
    prepared = _prepare_training_proposal(platform, source=_training_source(
        checkpoint_mode="valid_pair",
        artifacts='[{"kind": "checkpoint", "path": "checkpoint.json"},'
                  ' {"kind": "checkpoint", "path": "checkpoint-2.json"},'
                  ' {"kind": "report", "path": "report.json"}]'))
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, "training-checkpoint-pair-ok")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    bundle = Path(prepared.runtime.workbench.execution(run_id).bundle_ref)
    checkpoints = [item for item in prepared.runtime.workbench.artifacts(run_id) if item["kind"] == "checkpoint"]
    assert sorted(item["relative_path"] for item in checkpoints) == ["output/checkpoint-2.json", "output/checkpoint.json"]
    for item in checkpoints:
        assert item["sha256"] == hashlib.sha256((bundle / item["relative_path"]).read_bytes()).hexdigest()


def test_training_proposal_prompt_carries_training_contract_and_processing_reference_is_unchanged(platform):
    prepared = _prepare_training_proposal(platform)
    prompt = prepared.agent.prompts["coder"]
    coder_prompt = json.loads(prompt.split("\n\n")[-1])
    contract = coder_prompt["runner_contract"]
    assert contract == json.loads(json.dumps(TRAINING_WORKLOAD_RUNNER_REFERENCE))
    assert contract["checkpoint_record"]["required"] is True
    assert "checkpoint.json" in json.dumps(contract)
    assert "synthetic" in json.dumps(contract).lower()
    assert coder_prompt["pinned_context"]["notebook_type"] == "TRAINING"
    assert coder_prompt["pinned_context"]["evaluation"] == SYNTHETIC_EVALUATION
    assert coder_prompt["pinned_context"]["official_score"] is False
    assert "ETC Processing requires dataset, summary and report artifacts" not in prepared.agent.prompts["coder"]
    digest = hashlib.sha256(json.dumps(EDITABLE_WORKLOAD_RUNNER_REFERENCE, sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest().upper()
    assert digest == ETC_REFERENCE_SHA256


def test_synthetic_training_proposal_run_is_not_comparable_with_competition_data_baseline(platform):
    prepared = _prepare_training_proposal(platform)
    with _client(platform) as client:
        response = _approve(client, prepared.workspace.id, prepared.request_id, "training-compare-1")
        assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    competition_spec = dict(run.spec_snapshot["execution_spec"])
    competition_spec["data_path"] = "agent_platform/data/proposal-fixture.csv"
    competition_spec["data_path_sha256"] = "f" * 64
    competition_spec["data_spec"] = {"path": "agent_platform/data/proposal-fixture.csv", "version": "sha256:" + "f" * 64}
    baseline = SimpleNamespace(id="run_" + "f" * 32, status=run.status, primary_metric_name=run.primary_metric_name,
                               spec_snapshot={"execution_spec": competition_spec})
    verdict = compare_runs(run, baseline)
    assert verdict["comparable"] is False
    assert verdict["metric"] is None
    assert "Pinned input bytes or data interpretation differs" in verdict["reason"]
    assert verdict["data_identity_changed"] is True
