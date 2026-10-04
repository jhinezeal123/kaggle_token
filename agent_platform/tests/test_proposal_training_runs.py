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
import shutil
from types import SimpleNamespace
import textwrap
import threading
import time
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
from agent_platform.execution.bundle import load_verified, verify_notebook
from agent_platform.ports.agent_runtime import RuntimeProgress, RuntimeResult
from agent_platform.ports.errors import ConflictError, PermissionDeniedError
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
        resume = context.get("resume_state")
        if resume is None:
            weight, start = 0.0, 0
        else:
            # A resumed attempt continues the exact frozen state it was handed:
            # same pins, same seed/rate, same single step counter.
            for state_key, context_key in (("code_sha256", "source_sha256"), ("data_sha256", "data_sha256"),
                                           ("evaluation_sha256", "evaluation_sha256"),
                                           ("compatibility_sha256", "compatibility_sha256")):
                if resume[state_key] != context[context_key]:
                    raise ValueError("resume state does not match the pinned " + state_key)
            if resume["config"]["seed"] != config.get("seed") or float(resume["optimizer"]["learning_rate"]) != rate:
                raise ValueError("resume state does not match the pinned configuration")
            weight, start = float(resume["model"]["weight"]), int(resume["step"])
            if int(resume["sampler_position"]) != start:
                raise ValueError("resume state is not a consistent step")
        executed = 0
        for step in range(start, steps):
            executed += 1
            weight += rate * 0.5 * (target - weight)
            if delay:
                time.sleep(delay)
            if (step + 1) % max(1, steps // 10) == 0 or step + 1 == steps:
                _telemetry(context, (step + 1) / steps, {"mse": (weight - target) ** 2})
            if (step + 1) % 5 == 0 or step + 1 == steps:
                _write_checkpoint(context, config, step + 1, weight, rate, __CHECKPOINT_PATH__, __CHECKPOINT_MALFORMED__)
            if FAIL_AFTER is not None and step + 1 >= FAIL_AFTER and start < FAIL_AFTER:
                raise RuntimeError("synthetic proposal training failed after a verified checkpoint")
        __EXTRA_CHECKPOINTS__
        mse = (weight - target) ** 2
        observed = {"steps": steps, "start_step": start, "executed_steps": executed, "final_weight": weight}
        (output / "report.json").write_text(json.dumps(observed, sort_keys=True), encoding="utf-8")
        return {"measurements": __MEASUREMENTS__, "payload": dict(observed, seed=config.get("seed")),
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


class _ConsumedAllowance:
    """A labelled stub for the saved allowance: ready once, then consumed, counting every read."""

    def __init__(self, accelerator="CPU"):
        self.accelerator = accelerator
        self.reads = 0

    def custom_status(self, account_ref=None):
        self.reads += 1
        if self.reads > 1:
            return {"configured": True, "enabled": True, "ready": False,
                    "reason": "The declared run budget for this account is spent"}
        return {"configured": True, "enabled": True, "ready": True, "reason": "ready",
                "account_ref": account_ref or "fixture-account", "username": "fixture-user",
                "accelerator": self.accelerator, "target_python": "3.11.9",
                "policy_sha256": "b" * 64, "max_runtime_seconds": 3600, "max_output_bytes": 4096}


def test_a_lost_approval_response_replays_before_the_allowance_is_read_again(platform, monkeypatch):
    """One accepted spend must replay its own run, and a different selector must conflict first."""
    prepared = _prepare_training_proposal(platform)
    allowance = _ConsumedAllowance()
    monkeypatch.setattr(platform, "kaggle_gate", allowance, raising=False)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    with _client(platform) as client:
        body = {"confirm": True, "provider": "kaggle", "account_ref": "fixture-account"}
        first = client.post(f"/v1/workspaces/{workspace_id}/requests/{prepared.request_id}/run", json=body,
                            headers={"Idempotency-Key": "approval-replay-fixture"})
        assert first.status_code == 202, first.text
        run_id = first.json()["id"]
        assert allowance.reads == 1
        assert first.json()["accelerator"] == "CPU" and first.json()["account_ref"] == "fixture-account"

        # The allowance is now consumed and reports itself unready. The same key must still replay the
        # run it already produced: no second read, no new run, no new job.
        again = client.post(f"/v1/workspaces/{workspace_id}/requests/{prepared.request_id}/run", json=body,
                            headers={"Idempotency-Key": "approval-replay-fixture"})
        assert again.status_code == 202, again.text
        assert again.json()["id"] == run_id
        assert allowance.reads == 1, "a replay must not consult the allowance again"
        stored = runtime.run_repository.find_by_request_key("approval-replay-fixture")
        assert stored is not None and stored.id == run_id
        # Exactly one job was queued for this key in total, and the replay added none.
        job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        assert job is not None and job.payload["run_id"] == run_id
        assert runtime.jobs.dequeue(kind="run.submit", require_execution=True) is None

        # A different selector on the same key conflicts before any allowance read.
        for wrong in ({"confirm": True, "provider": "kaggle", "account_ref": "other-account"},
                      {"confirm": True, "provider": "local"},
                      {"confirm": True, "provider": "kaggle", "account_ref": "fixture-account",
                       "accelerator": "GPU"}):
            conflict = client.post(f"/v1/workspaces/{workspace_id}/requests/{prepared.request_id}/run",
                                   json=wrong, headers={"Idempotency-Key": "approval-replay-fixture"})
            assert conflict.status_code == 409, (wrong, conflict.status_code, conflict.text)
            assert allowance.reads == 1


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


def _promoted_checkpoint(runtime, run_id):
    """The single durable checkpoint row a stopped attempt promoted."""
    rows = [item for item in runtime.workbench.artifacts(run_id) if item["kind"] == "checkpoint"]
    assert len(rows) == 1, rows
    assert json.loads(rows[0]["metadata"])["resume_state"] == "verified-after-process-tree-termination", rows[0]
    return rows[0]


def _resume(client, workspace_id, run_id, *, steps, key):
    return client.post(f"/v1/workspaces/{workspace_id}/runs/{run_id}/resume",
                       json={"additional_steps": steps}, headers={"Idempotency-Key": key})


def _stopped_failed_proposal(platform, *, key="training-resume-parent-failed"):
    """One approved proposal attempt run to a real CPU stop that keeps a pinned checkpoint."""
    prepared = _prepare_training_proposal(platform, source=_training_source(fail_after=5))
    with _client(platform) as client:
        approved = _approve(client, prepared.workspace.id, prepared.request_id, key)
        assert approved.status_code == 202, approved.text
    run_id = approved.json()["id"]
    run = _run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.FAILED, run.error_message
    return prepared, run_id, run


def _checkpoint_bytes(bundle, row):
    return (Path(bundle) / row["relative_path"]).read_bytes()


def _copy(state):
    return json.loads(json.dumps(state))


def _record_bytes(state):
    return json.dumps({"state": state, "sha256": hashlib.sha256(
        json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()},
        sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _declare_fixture_checkpoint(runtime, run_id, bundle, name, state, *, declared_size=None, raw=None):
    """Declare one extra promoted checkpoint row.

    The shipped producer only ever promotes output/checkpoint.json, so these rows
    are labelled fixtures used to exercise the deterministic selection contract.
    A ``declared_size`` that differs from the bytes really written is a labelled
    malformed-row fixture.
    """
    relative = f"output/{name}"
    raw = _record_bytes(state) if raw is None else raw
    (Path(bundle) / relative).write_bytes(raw)
    runtime.workbench.add_artifact(run_id, "checkpoint", relative, hashlib.sha256(raw).hexdigest(),
                                   len(raw) if declared_size is None else declared_size,
                                   {"resume_state": "verified-after-process-tree-termination"})
    return relative


def test_failed_training_proposal_resumes_into_a_linked_child_attempt(platform):
    """A stopped attempt continues from its frozen checkpoint, never from live resources."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform)
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    bundle = Path(execution.bundle_ref)
    assert execution.state == "FAILED" and not (bundle / "output" / "result.json").exists()
    row = _promoted_checkpoint(runtime, parent_id)
    parent_state = json.loads(_checkpoint_bytes(bundle, row).decode("utf-8"))["state"]
    assert parent_state["step"] == 5
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert parent_state["code_sha256"] == manifest["source"]["sha256"]
    parent_spec = parent.spec_snapshot["execution_spec"]
    frozen_source = (bundle / "workload.py").read_bytes()

    # Everything the parent was approved from is replaced afterwards: the resumed
    # attempt must still run the frozen source, data and evaluation contract.
    live = platform.catalog.data_dir / "research" / prepared.request_id / "source" / "workload.py"
    assert live.is_file()
    live.write_bytes(live.read_bytes().replace(b"target = 2.0", b"target = 9.0"))
    runtime.workbench.save_config({"evaluation": {**SYNTHETIC_EVALUATION, "dataset": "replaced dataset",
                                                  "scope": "replaced scope"},
                                   "data": {"name": "replaced dataset", "sha256": "0" * 64, "split": "replaced"}})
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-child-failed")
        assert resumed.status_code == 202, resumed.text
        replay = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-child-failed")
        assert replay.status_code == 202 and replay.json()["id"] == resumed.json()["id"]
        collision = _resume(client, workspace.id, parent_id, steps=6, key="training-resume-child-failed")
        assert collision.status_code == 409
    child_id = resumed.json()["id"]
    assert child_id != parent_id
    assert len([run for run in runtime.runs.list(workspace_id=workspace.id) if run.id == child_id]) == 1

    # The live proposal source disappears before the queued child is executed.
    live.unlink()
    child = _run_queued(platform, runtime, child_id)
    assert child.status == RunStatus.SUCCEEDED, child.error_message

    child_execution = runtime.workbench.execution(child_id)
    child_bundle = Path(child_execution.bundle_ref)
    child_manifest = load_verified(child_bundle, child_execution.manifest_sha256)
    assert child_manifest["parent_run_id"] == parent_id
    assert child_manifest["logical_run_id"] == manifest["logical_run_id"] == parent_id
    assert child_manifest["source"]["sha256"] == manifest["source"]["sha256"]
    assert (child_bundle / "workload.py").read_bytes() == frozen_source
    assert child_manifest["data_sha256"] == manifest["data_sha256"]
    assert child_manifest["evaluation_sha256"] == manifest["evaluation_sha256"]
    assert child_manifest["compatibility_sha256"] == manifest["compatibility_sha256"]
    assert child_manifest["research_proposal"] == manifest["research_proposal"]
    assert child_manifest["harness_files"] == manifest["harness_files"]
    assert child_manifest["dependencies"] == manifest["dependencies"]
    assert child_manifest["inputs"]["declared"] == manifest["inputs"]["declared"]
    assert child_manifest["resume_checkpoint"]["parent_run_id"] == parent_id
    assert (child_bundle / "input" / "resume-state.json").read_bytes() == json.dumps(
        parent_state, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

    child_spec = child.spec_snapshot["execution_spec"]
    envelope = {"resume_state", "parent_run_id", "resume_bundle_ref", "resume_manifest_sha256", "logical_run_id", "config"}
    assert {key: value for key, value in child_spec.items() if key not in envelope} == \
           {key: value for key, value in parent_spec.items() if key not in envelope}
    assert child_spec["resume_state"] == parent_state
    assert child_spec["parent_run_id"] == parent_id and child_spec["resume_bundle_ref"] == execution.bundle_ref
    assert child_spec["resume_manifest_sha256"] == execution.manifest_sha256
    assert child_spec["config"] == {**parent_spec["config"], "steps": 10}
    assert child_manifest["config"] == child_spec["config"]

    # Numerical control: the resumed attempt must land exactly where the same
    # synthetic recipe would after ten uninterrupted steps from the same seed.
    control = _prepare_training_proposal(platform, steps=10)
    with _client(platform) as client:
        approved = _approve(client, control.workspace.id, control.request_id, "training-resume-control")
        assert approved.status_code == 202, approved.text
    control_run = _run_queued(platform, control.runtime, approved.json()["id"])
    assert control_run.status == RunStatus.SUCCEEDED, control_run.error_message
    control_bundle = Path(control.runtime.workbench.execution(control_run.id).bundle_ref)
    control_result = json.loads((control_bundle / "output" / "result.json").read_text(encoding="utf-8"))
    child_result = json.loads((child_bundle / "output" / "result.json").read_text(encoding="utf-8"))
    assert child_result["measurements"] == control_result["measurements"] == {"mse": child.metrics["mse"]}
    assert control_run.metrics["mse"] == child.metrics["mse"]
    assert child_result["payload"]["final_weight"] == control_result["payload"]["final_weight"]
    assert (child_result["payload"]["steps"], control_result["payload"]["steps"]) == (10, 10)
    # Continuation, not a re-run: the child starts exactly at the promoted parent
    # step and executes only the additional steps, while the control runs all ten
    # from scratch. Equality above alone could also hold if the workload ignored
    # the continuation, so the loop counts are asserted from the real result and
    # the written report.
    assert child_result["payload"]["start_step"] == parent_state["step"] == 5
    assert child_result["payload"]["executed_steps"] == 5
    assert control_result["payload"]["start_step"] == 0
    assert control_result["payload"]["executed_steps"] == 10
    child_report = json.loads((child_bundle / "output" / "report.json").read_text(encoding="utf-8"))
    assert (child_report["start_step"], child_report["executed_steps"]) == (5, 5)
    assert child_report["final_weight"] == child_result["payload"]["final_weight"]


def test_cancelled_training_proposal_resumes_from_its_promoted_checkpoint(platform):
    """A cancelled proposal attempt resumes once its checkpoint promotion is proven."""
    prepared = _prepare_training_proposal(
        platform, source=_training_source(),
        experiment_config={"run_config": {"steps": 40, "seed": 17, "step_delay_seconds": 0.15}})
    workspace, runtime, request_id = prepared.workspace, prepared.runtime, prepared.request_id
    with _client(platform) as client:
        approved = _approve(client, workspace.id, request_id, "training-resume-parent-cancelled")
        assert approved.status_code == 202, approved.text
        parent_id = approved.json()["id"]
        job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        assert job and job.payload["run_id"] == parent_id
        worker = threading.Thread(target=platform._process_submission, args=(runtime, job), daemon=True)
        worker.start()
        cancel_worker = None
        try:
            deadline = time.monotonic() + 30
            saved = None
            while time.monotonic() < deadline:
                saved = runtime.workbench.execution(parent_id)
                if saved and (Path(saved.bundle_ref) / "output" / "checkpoint.json").is_file():
                    break
                time.sleep(0.02)
            assert saved and (Path(saved.bundle_ref) / "output" / "checkpoint.json").is_file()
            cancelled = client.post(f"/v1/workspaces/{workspace.id}/runs/{parent_id}/cancel")
            assert cancelled.status_code == 202, cancelled.text
            # Cancellation travels on its own coordinator lane: drain it explicitly.
            cancel_job = runtime.jobs.dequeue(kind="run.cancel")
            assert cancel_job and cancel_job.payload["run_id"] == parent_id
            cancel_worker = threading.Thread(target=runtime.execution.process_cancel,
                                            args=(cancel_job,), daemon=True)
            cancel_worker.start()
        finally:
            worker.join(timeout=60)
            if cancel_worker is not None:
                cancel_worker.join(timeout=60)
    parent = runtime.runs.require(parent_id)
    assert parent.status == RunStatus.CANCELLED, parent.error_message
    execution = runtime.workbench.execution(parent_id)
    assert execution.state == "CANCELLED"
    row = _promoted_checkpoint(runtime, parent_id)
    state = json.loads(_checkpoint_bytes(execution.bundle_ref, row).decode("utf-8"))["state"]
    assert state["step"] % 5 == 0 and 5 <= state["step"] < 40
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-child-cancelled")
        assert resumed.status_code == 202, resumed.text
    child = _run_queued(platform, runtime, resumed.json()["id"])
    assert child.status == RunStatus.SUCCEEDED, child.error_message
    assert child.spec_snapshot["execution_spec"]["resume_state"] == state
    # The cancelled parent's promoted step is only known after the fact, so the
    # child's own result must show that it continued from exactly that step and
    # executed only its five additional steps.
    child_bundle = Path(runtime.workbench.execution(child.id).bundle_ref)
    child_result = json.loads((child_bundle / "output" / "result.json").read_text(encoding="utf-8"))
    assert child_result["payload"]["start_step"] == state["step"]
    assert child_result["payload"]["executed_steps"] == 5
    assert child_result["payload"]["steps"] == state["step"] + 5


def test_queued_proposal_resume_survives_a_platform_restart_with_one_durable_intent(platform, monkeypatch):
    """A queued resume keeps exactly one child across a real restart of the platform.

    The child is admitted, then the whole platform is closed while the child is
    still queued. A second platform opens the same temporary SQLite catalog and
    the same artifact paths, the same idempotency key and body are replayed
    through the API, and the durable child must be returned unchanged with no
    second run, job or event. The live proposal and workspace resources are
    destroyed before the restart, so the child that finally runs on the new
    runtime can only come from the frozen parent bundle.
    """
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-restart-parent")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    frozen = Path(execution.bundle_ref)
    row = _promoted_checkpoint(runtime, parent_id)
    parent_state = json.loads(_checkpoint_bytes(frozen, row).decode("utf-8"))["state"]
    frozen_workload = (frozen / "workload.py").read_bytes()
    parent_spec = parent.spec_snapshot["execution_spec"]

    with _client(platform) as client:
        admitted = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-restart-child")
        assert admitted.status_code == 202, admitted.text
    child_id = admitted.json()["id"]
    child_spec = runtime.runs.require(child_id).spec_snapshot["execution_spec"]
    assert runtime.runs.require(child_id).status == RunStatus.QUEUED
    assert child_spec["resume_state"] == parent_state and child_spec["parent_run_id"] == parent_id
    child_execution_before = runtime.workbench.execution(child_id)
    assert child_execution_before is None or child_execution_before.bundle_ref is None

    def child_events(runtime_under_test):
        return [event.event_type for event in runtime_under_test.events.list(workspace.id)
                if event.aggregate_id == child_id]

    counts = runtime.jobs.counts_by_state()
    # Exactly two durable jobs exist: the parent's (already drained) and this one
    # pending child submission, which _run_queued dequeues by its run id below.
    assert counts["pending"] == 1 and counts["running"] == 0 and sum(counts.values()) == 2, counts
    events_before = child_events(runtime)
    assert events_before == ["run.queued"]
    catalog_path = platform.catalog.path
    artifacts_root = platform.catalog.data_dir / "artifacts"
    assert Path(catalog_path).is_file() and artifacts_root.is_dir()

    # The live proposal source and the workspace data/evaluation contract are
    # mutated and then destroyed before the restart: nothing but the frozen
    # parent bundle can feed the child that finally runs on the new runtime.
    live = platform.catalog.data_dir / "research" / prepared.request_id / "source" / "workload.py"
    assert live.is_file()
    live.write_bytes(live.read_bytes().replace(b"target = 2.0", b"target = 9.0"))
    runtime.workbench.save_config({"evaluation": {**SYNTHETIC_EVALUATION, "dataset": "replaced dataset",
                                                  "scope": "replaced scope"},
                                   "data": {"name": "replaced dataset", "sha256": "0" * 64,
                                            "split": "replaced"}})
    live.unlink()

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
        # Same real catalog and same artifact paths after the restart.
        assert Path(restarted.catalog.path) == Path(catalog_path)
        assert restarted.catalog.data_dir / "artifacts" == artifacts_root

        with _client(restarted) as client:
            replay = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-restart-child")
            assert replay.status_code == 202, replay.text
            assert replay.json()["id"] == child_id
            # The same key with a different body is still a collision.
            conflict = _resume(client, workspace.id, parent_id, steps=6, key="training-resume-restart-child")
            assert conflict.status_code == 409, conflict.text
            assert "different launch intent" in conflict.json()["error"], conflict.json()

        # Exactly one child, one submit job and one admission event survived the restart.
        runs2 = runtime2.runs.list(workspace_id=workspace.id)
        assert len(runs2) == 2 and {run.id for run in runs2} == {parent_id, child_id}
        counts2 = runtime2.jobs.counts_by_state()
        assert counts2["pending"] == 1 and counts2["running"] == 0 and sum(counts2.values()) == 2, counts2
        assert child_events(runtime2) == events_before == ["run.queued"]
        assert runtime2.runs.require(child_id).spec_snapshot["execution_spec"] == child_spec

        # The frozen parent provenance is untouched by the restart and the replay.
        parent2 = runtime2.runs.require(parent_id)
        assert parent2.status == RunStatus.FAILED
        execution2 = runtime2.workbench.execution(parent_id)
        assert (execution2.state, execution2.bundle_ref, execution2.manifest_sha256) == \
               (execution.state, execution.bundle_ref, execution.manifest_sha256)
        assert parent2.spec_snapshot["execution_spec"] == parent_spec
        assert (frozen / "workload.py").read_bytes() == frozen_workload
        assert _promoted_checkpoint(runtime2, parent_id) == row

        # The child completes on the new runtime, from the frozen parent only.
        child = _run_queued(restarted, runtime2, child_id)
        assert child.status == RunStatus.SUCCEEDED, child.error_message
        child_bundle = Path(runtime2.workbench.execution(child_id).bundle_ref)
        assert (child_bundle / "workload.py").read_bytes() == frozen_workload
        assert json.loads((child_bundle / "input" / "resume-state.json").read_text(encoding="utf-8")) == parent_state
        child_result = json.loads((child_bundle / "output" / "result.json").read_text(encoding="utf-8"))
        assert child_result["payload"]["start_step"] == parent_state["step"] == 5
        assert child_result["payload"]["executed_steps"] == 5
        assert child_result["payload"]["steps"] == 10
        assert child_result["payload"]["seed"] == parent_spec["config"]["seed"]
        assert runtime2.runs.require(child_id).status == RunStatus.SUCCEEDED
    finally:
        restarted.close()


@pytest.mark.parametrize("case,expected", [
    ("stale_bytes", "failed its stored hash or size"),
    ("forged_pins", "differs from its pinned source, data or evaluation"),
    ("runtime_mismatch", "Python environment differs from its pinned runtime"),
    ("unbounded_step", "progress step must be a bounded integer"),
    ("edited_manifest", "Bundle manifest does not match the durable run-intent hash"),
    ("unpromoted_row", "not promoted by verified process-tree termination"),
    ("result_envelope", "uncollected result envelope"),
    ("conflicting_tie", "Conflicting checkpoints share the highest step"),
    ("earlier_invalid", "failed its stored hash or size"),
    ("same_size_forged_bytes", "failed its stored hash or size"),
])
def test_proposal_resume_refuses_tampered_or_unverified_parent_state(platform, tmp_path, case, expected):
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key=f"training-resume-tamper-{case}")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    frozen = Path(execution.bundle_ref)
    row = _promoted_checkpoint(runtime, parent_id)
    state = json.loads(_checkpoint_bytes(frozen, row).decode("utf-8"))["state"]
    assert state["step"] == 5

    # Each case works on its own byte-identical copy of the frozen parent bundle
    # so no case can leak into the next one.
    bundle = tmp_path / case
    shutil.copytree(frozen, bundle)
    runtime.workbench.save_execution(parent_id, execution.state, execution.handle,
                                     manifest_sha256=execution.manifest_sha256, bundle_ref=str(bundle))
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if case == "stale_bytes":
        (bundle / row["relative_path"]).write_bytes(_checkpoint_bytes(bundle, row) + b"\n")
    elif case in {"forged_pins", "runtime_mismatch", "unbounded_step"}:
        # The forged record is promoted under its own declared path, so the stored
        # hash and size match and the structural validation is what must refuse it.
        forged = _copy(state)
        forged["step"], forged["sampler_position"] = 20, 20
        if case == "forged_pins":
            forged["code_sha256"] = "1" * 64
        elif case == "runtime_mismatch":
            forged["environment"] = {"python": "3.0.0", "device": "cpu", "amp": "not applicable"}
        else:
            forged["step"] = manifest["config"]["steps"] + 1
            forged["sampler_position"] = forged["step"]
        _declare_fixture_checkpoint(runtime, parent_id, bundle, "checkpoint-forged.json", forged)
    elif case == "same_size_forged_bytes":
        # Same declared and real size, different bytes: only the post-read hash
        # recheck can refuse this, which is exactly what it is for.
        raw = bytearray(_checkpoint_bytes(bundle, row))
        raw[5] = ord("9") if raw[5] != ord("9") else ord("8")
        (bundle / row["relative_path"]).write_bytes(bytes(raw))
        assert len(raw) == row["size_bytes"]
    elif case == "edited_manifest":
        (bundle / "manifest.json").write_text("{}\n", encoding="utf-8")
    elif case == "unpromoted_row":
        extra = _copy(state)
        extra["step"], extra["sampler_position"] = 20, 20
        raw = _record_bytes(extra)
        (bundle / "output" / "checkpoint-2.json").write_bytes(raw)
        runtime.workbench.add_artifact(parent_id, "checkpoint", "output/checkpoint-2.json",
                                       hashlib.sha256(raw).hexdigest(), len(raw), {"pinned_before_launch": True})
    elif case == "result_envelope":
        (bundle / "output" / "result.json").write_text("{}\n", encoding="utf-8")
    elif case in {"conflicting_tie", "earlier_invalid"}:
        highest = _copy(state)
        highest["step"], highest["sampler_position"] = 20, 20
        _declare_fixture_checkpoint(runtime, parent_id, bundle, "checkpoint-10.json", highest)
        if case == "conflicting_tie":
            other = _copy(highest)
            other["model"]["weight"] = float(highest["model"]["weight"]) + 1.0
            _declare_fixture_checkpoint(runtime, parent_id, bundle, "checkpoint-11.json", other)
        else:
            (bundle / row["relative_path"]).write_bytes(_checkpoint_bytes(bundle, row) + b"\n")
    runs_before = len(runtime.runs.list(workspace_id=workspace.id))
    with _client(platform) as client:
        refused = _resume(client, workspace.id, parent_id, steps=5, key=f"training-resume-refused-{case}")
    assert refused.status_code in {400, 409}, (refused.status_code, refused.text)
    assert expected in refused.json()["error"], refused.json()
    assert len(runtime.runs.list(workspace_id=workspace.id)) == runs_before
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0
    assert runtime.runs.require(parent_id).status == RunStatus.FAILED


def test_oversized_or_mismatched_declared_checkpoint_is_refused_before_any_read(platform, tmp_path, monkeypatch):
    """A replaced checkpoint is refused from its stored size and real size, never by reading it.

    Each labelled malformed row sits on its own stopped parent, because declared
    rows are durable catalog records and would otherwise all be candidates at
    once. The monkeypatched read hook is a tripwire proving the bytes were never
    requested: a replaced oversized record cannot exhaust the coordinator before
    validation. No large file exists anywhere in this test.
    """
    not_read = []
    original = Path.read_bytes

    def guarded(self):
        if self.name in {"checkpoint-huge.json", "checkpoint-short.json"}:
            not_read.append(self.name)
            raise AssertionError("declared parent checkpoint bytes must not be read")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", guarded)

    # Phase one: a declared size far above the bound, while the real file stays tiny.
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-bounded-read-huge")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    oversized = tmp_path / "oversized"
    shutil.copytree(execution.bundle_ref, oversized)
    state = json.loads(_checkpoint_bytes(oversized, _promoted_checkpoint(runtime, parent_id)).decode("utf-8"))["state"]
    huge = _declare_fixture_checkpoint(runtime, parent_id, oversized, "checkpoint-huge.json",
                                       _copy(state), declared_size=20_000_001)
    assert (oversized / huge).stat().st_size < 1024
    runtime.workbench.save_execution(parent_id, execution.state, execution.handle,
                                     manifest_sha256=execution.manifest_sha256, bundle_ref=str(oversized))
    with _client(platform) as client:
        refused = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-bounded-read-huge")
    assert refused.status_code in {400, 409}, (refused.status_code, refused.text)
    assert "size is outside the 20 MB local limit" in refused.json()["error"], refused.json()
    assert not_read == [], not_read
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0
    assert runtime.runs.require(parent_id).status == RunStatus.FAILED

    # Phase two: a declared size that disagrees with the real file size is refused
    # from stat alone, again with no read of that checkpoint.
    prepared2, parent2, parent_run2 = _stopped_failed_proposal(
        platform, key="training-resume-bounded-read-short")
    workspace2, runtime2 = prepared2.workspace, prepared2.runtime
    execution2 = runtime2.workbench.execution(parent2)
    mismatch = tmp_path / "mismatch"
    shutil.copytree(execution2.bundle_ref, mismatch)
    state2 = json.loads(_checkpoint_bytes(mismatch, _promoted_checkpoint(runtime2, parent2)).decode("utf-8"))["state"]
    short_raw = _record_bytes(_copy(state2))
    short = _declare_fixture_checkpoint(runtime2, parent2, mismatch, "checkpoint-short.json",
                                        _copy(state2), declared_size=len(short_raw) - 1, raw=short_raw)
    assert (mismatch / short).stat().st_size == len(short_raw)
    runtime2.workbench.save_execution(parent2, execution2.state, execution2.handle,
                                      manifest_sha256=execution2.manifest_sha256, bundle_ref=str(mismatch))
    with _client(platform) as client:
        mismatched = _resume(client, workspace2.id, parent2, steps=5, key="training-resume-bounded-read-short")
    assert mismatched.status_code in {400, 409}, (mismatched.status_code, mismatched.text)
    assert "failed its stored hash or size" in mismatched.json()["error"], mismatched.json()
    assert not_read == [], not_read
    assert len(runtime2.runs.list(workspace_id=workspace2.id)) == 1
    assert runtime2.runs.require(parent2).status == RunStatus.FAILED
    assert parent_run2.status == RunStatus.FAILED and parent.status == RunStatus.FAILED
    assert len(runtime.runs.list(workspace_id=workspace.id)) == 1


def test_proposal_resume_ignores_undeclared_higher_step_outputs(platform, tmp_path):
    """Only declared, promoted rows are candidates: a stray output file is never a resume point."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-stray")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    bundle = tmp_path / "stray"
    shutil.copytree(execution.bundle_ref, bundle)
    runtime.workbench.save_execution(parent_id, execution.state, execution.handle,
                                     manifest_sha256=execution.manifest_sha256, bundle_ref=str(bundle))
    row = _promoted_checkpoint(runtime, parent_id)
    state = json.loads(_checkpoint_bytes(bundle, row).decode("utf-8"))["state"]
    stray = _copy(state)
    stray["step"], stray["sampler_position"] = 20, 20
    (bundle / "output" / "checkpoint-undeclared.json").write_bytes(_record_bytes(stray))
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-stray-child")
        assert resumed.status_code == 202, resumed.text
    child = _run_queued(platform, runtime, resumed.json()["id"])
    assert child.status == RunStatus.SUCCEEDED, child.error_message
    assert child.spec_snapshot["execution_spec"]["resume_state"]["step"] == 5


def test_proposal_resume_accepts_an_identical_declared_tie_at_the_highest_step(platform, tmp_path):
    """Identical canonical states at the highest step choose deterministically."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-tie")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    bundle = tmp_path / "tie"
    shutil.copytree(execution.bundle_ref, bundle)
    runtime.workbench.save_execution(parent_id, execution.state, execution.handle,
                                     manifest_sha256=execution.manifest_sha256, bundle_ref=str(bundle))
    row = _promoted_checkpoint(runtime, parent_id)
    state = json.loads(_checkpoint_bytes(bundle, row).decode("utf-8"))["state"]
    highest = _copy(state)
    highest["step"], highest["sampler_position"] = 20, 20
    _declare_fixture_checkpoint(runtime, parent_id, bundle, "checkpoint-20.json", highest)
    _declare_fixture_checkpoint(runtime, parent_id, bundle, "checkpoint-21.json", _copy(highest))
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-tie-child")
        assert resumed.status_code == 202, resumed.text
    child = _run_queued(platform, runtime, resumed.json()["id"])
    assert child.status == RunStatus.SUCCEEDED, child.error_message
    resumed_state = child.spec_snapshot["execution_spec"]["resume_state"]
    assert resumed_state["step"] == 20 and resumed_state == highest


def test_checkpoint_selection_is_deterministic_over_validated_records():
    """Labelled fixture states exercise the pure selection contract."""
    from agent_platform.application.run_execution_service import RunExecutionService

    def record(step, state_hash, weight=0.0):
        return {"state": {"step": step, "model": {"weight": weight}}, "state_sha256": state_hash}

    selected = RunExecutionService._select_parent_checkpoint([record(5, "a"), record(20, "b"), record(10, "c")])
    assert selected == {"step": 20, "model": {"weight": 0.0}}
    assert RunExecutionService._select_parent_checkpoint([record(7, "a"), record(7, "a")])["step"] == 7
    with pytest.raises(ConflictError, match="Conflicting checkpoints"):
        RunExecutionService._select_parent_checkpoint([record(7, "a"), record(7, "b")])
    with pytest.raises(ConflictError, match="no verified training checkpoint"):
        RunExecutionService._select_parent_checkpoint([])


def test_proposal_resume_refuses_ineligible_parents_without_new_intent(platform):
    # A completed attempt has nothing to continue.
    done = _prepare_training_proposal(platform)
    with _client(platform) as client:
        approved = _approve(client, done.workspace.id, done.request_id, "training-resume-done")
        assert approved.status_code == 202, approved.text
    done_run = _run_queued(platform, done.runtime, approved.json()["id"])
    assert done_run.status == RunStatus.SUCCEEDED, done_run.error_message
    with _client(platform) as client:
        refused = _resume(client, done.workspace.id, done_run.id, steps=5, key="training-resume-done-child")
    assert refused.status_code == 409 and "FAILED or CANCELLED" in refused.json()["error"], refused.json()
    assert len(done.runtime.runs.list(workspace_id=done.workspace.id)) == 1
    assert done.runtime.jobs.counts_by_state().get("pending", 0) == 0

    # A live attempt must stop before any resume, and an acknowledged cancellation
    # that never produced a promoted checkpoint is not resumable either.
    live = _prepare_training_proposal(
        platform, source=_training_source(),
        experiment_config={"run_config": {"steps": 40, "seed": 17, "step_delay_seconds": 0.4}})
    with _client(platform) as client:
        approved = _approve(client, live.workspace.id, live.request_id, "training-resume-running")
        assert approved.status_code == 202, approved.text
        running_id = approved.json()["id"]
        job = live.runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        assert job and job.payload["run_id"] == running_id
        worker = threading.Thread(target=platform._process_submission, args=(live.runtime, job), daemon=True)
        worker.start()
        cancel_worker = None
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and live.runtime.runs.require(running_id).status != RunStatus.RUNNING:
                time.sleep(0.02)
            assert live.runtime.runs.require(running_id).status == RunStatus.RUNNING
            refused = _resume(client, live.workspace.id, running_id, steps=5, key="training-resume-running-child")
            assert refused.status_code == 409 and "FAILED or CANCELLED" in refused.json()["error"], refused.json()
            assert live.runtime.workbench.execution(running_id) is not None
            assert client.post(f"/v1/workspaces/{live.workspace.id}/runs/{running_id}/cancel").status_code == 202
            # The coordinator runs cancellation on its own lane: drain it here.
            cancel_job = live.runtime.jobs.dequeue(kind="run.cancel")
            assert cancel_job and cancel_job.payload["run_id"] == running_id
            cancel_worker = threading.Thread(target=live.runtime.execution.process_cancel,
                                             args=(cancel_job,), daemon=True)
            cancel_worker.start()
        finally:
            worker.join(timeout=60)
            if cancel_worker is not None:
                cancel_worker.join(timeout=60)
    assert live.runtime.runs.require(running_id).status == RunStatus.CANCELLED
    assert len(live.runtime.runs.list(workspace_id=live.workspace.id)) == 1

    acked = _prepare_training_proposal(platform)
    with _client(platform) as client:
        approved = _approve(client, acked.workspace.id, acked.request_id, "training-resume-acked")
        assert approved.status_code == 202, approved.text
        acked_id = approved.json()["id"]
        assert client.post(f"/v1/workspaces/{acked.workspace.id}/runs/{acked_id}/cancel").status_code == 202
    acked_run = _run_queued(platform, acked.runtime, acked_id)
    assert acked_run.status == RunStatus.CANCELLED and acked_run.metrics == {}
    assert not [item for item in acked.runtime.workbench.artifacts(acked_id) if item["kind"] == "checkpoint"]
    with _client(platform) as client:
        refused = _resume(client, acked.workspace.id, acked_id, steps=5, key="training-resume-acked-child")
    # An acknowledged cancellation that never reached the environment has no
    # bundle at all, so it is refused even earlier than a missing checkpoint.
    assert refused.status_code == 409 and "Source run has no" in refused.json()["error"], refused.json()
    assert len(acked.runtime.runs.list(workspace_id=acked.workspace.id)) == 1

    # Only the owner of the source attempt may resume it: the workspace role alone
    # is not enough, and the refusal creates no intent.
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-owner")
    with pytest.raises(PermissionDeniedError, match="owner of the source attempt"):
        prepared.runtime.execution.prepare_proposal_resume(parent, actor_id="other-member", additional_steps=5)
    assert len(prepared.runtime.runs.list(workspace_id=prepared.workspace.id)) == 1

    # Labelled boundary fixtures: a non-training proposal contract and a remote
    # provider are refused before any checkpoint or bundle read.
    for name, provider, mutation in (("etc", "local", {"notebook_type": "ETC"}),
                                     ("remote", "kaggle", {})):
        spec = dict(parent.spec_snapshot["execution_spec"])
        spec.update(mutation)
        fixture = prepared.runtime.runs.launch(prepared.experiment.id, provider=provider,
                                              account_ref="acct-fixture" if provider == "kaggle" else None,
                                              actor_id="local-user", request_key=f"training-resume-boundary-{name}",
                                              execution_spec=spec)
        fixture.transition(RunStatus.FAILED, error="boundary fixture")
        prepared.runtime.run_repository.save(fixture)
        with pytest.raises(ConflictError, match="training contract|local provider"):
            prepared.runtime.execution.prepare_proposal_resume(fixture, actor_id="local-user", additional_steps=5)


def test_queued_proposal_resume_revalidates_its_frozen_parent_before_any_environment_work(platform, tmp_path):
    """A queued resume re-derives its parent before a bundle or process exists."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-queued")
    workspace, runtime = prepared.workspace, prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-queued-child")
        assert resumed.status_code == 202, resumed.text
    child_id = resumed.json()["id"]
    assert runtime.runs.require(child_id).status == RunStatus.QUEUED
    assert runtime.jobs.counts_by_state().get("pending", 0) == 1

    # The frozen parent changes after admission: the queued attempt must be refused
    # before any bundle, environment or process work.
    row = _promoted_checkpoint(runtime, parent_id)
    (Path(execution.bundle_ref) / row["relative_path"]).write_bytes(_checkpoint_bytes(execution.bundle_ref, row) + b"\n")
    child = _run_queued(platform, runtime, child_id)
    assert child.status == RunStatus.FAILED, child.error_message
    assert "stored hash or size" in (child.error_message or ""), child.error_message
    assert runtime.workbench.execution(child_id) is None
    assert not list(Path(execution.bundle_ref).parent.glob(f"{child_id}*"))
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0
    assert runtime.runs.require(parent_id).status == RunStatus.FAILED


def test_queued_proposal_resume_denies_a_revoked_launch_permission(platform):
    """Permission revoked between admission and drain denies the actual start."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-revoked")
    workspace, runtime = prepared.workspace, prepared.runtime
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=5, key="training-resume-revoked-child")
        assert resumed.status_code == 202, resumed.text
    child_id = resumed.json()["id"]

    class Revoked:
        def require_launch(self, *args, **kwargs):
            raise PermissionDeniedError("launch permission was revoked before the queue was drained")

    runtime.execution.launch_access = Revoked()
    child = _run_queued(platform, runtime, child_id)
    assert child.status != RunStatus.SUCCEEDED, child.error_message
    assert runtime.workbench.execution(child_id) is None
    assert runtime.runs.require(parent_id).status == RunStatus.FAILED


def test_promoted_checkpoint_tamper_is_still_refused_at_collection(platform):
    """Promotion keeps refusing a stale or forged record even after the stop."""
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-collect")
    runtime = prepared.runtime
    execution = runtime.workbench.execution(parent_id)
    bundle = Path(execution.bundle_ref)
    row = _promoted_checkpoint(runtime, parent_id)
    raw = _checkpoint_bytes(bundle, row)
    record = json.loads(raw.decode("utf-8"))
    assert record["sha256"] == hashlib.sha256(json.dumps(record["state"], sort_keys=True, separators=(",", ":"),
                                                       allow_nan=False).encode()).hexdigest()
    stale = json.loads(raw.decode("utf-8"))
    stale["state"]["code_sha256"] = "0" * 64
    (bundle / row["relative_path"]).write_text(json.dumps(stale, sort_keys=True), encoding="utf-8")
    with pytest.raises(RuntimeError, match="state hash is invalid"):
        runtime.execution.notebook_env.collect_checkpoint(execution.handle)

    forged = json.loads(raw.decode("utf-8"))
    forged["state"]["code_sha256"] = "1" * 64
    (bundle / row["relative_path"]).write_bytes(_record_bytes(forged["state"]))
    with pytest.raises(RuntimeError, match="differs from its pinned"):
        runtime.execution.notebook_env.collect_checkpoint(execution.handle)
    (bundle / row["relative_path"]).write_bytes(raw)


def test_proposal_resume_step_budget_stays_bounded_and_integral(platform):
    prepared, parent_id, parent = _stopped_failed_proposal(platform, key="training-resume-budget")
    workspace, runtime = prepared.workspace, prepared.runtime
    with _client(platform) as client:
        for body in ({"additional_steps": True}, {"additional_steps": 0}, {"additional_steps": -1},
                     {"additional_steps": "5"}):
            invalid = client.post(f"/v1/workspaces/{workspace.id}/runs/{parent_id}/resume",
                                  json=body, headers={"Idempotency-Key": f"training-resume-budget-{body}"})
            assert invalid.status_code == 422, (body, invalid.status_code, invalid.text)
        beyond = _resume(client, workspace.id, parent_id, steps=200, key="training-resume-budget-beyond")
        assert beyond.status_code == 400 and "bounded local CPU limit of 200" in beyond.json()["error"], beyond.json()
    assert len(runtime.runs.list(workspace_id=workspace.id)) == 1
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0

    # The declared bound itself is still usable: progress is bounded in total, not per request.
    with _client(platform) as client:
        resumed = _resume(client, workspace.id, parent_id, steps=195, key="training-resume-budget-edge")
        assert resumed.status_code == 202, resumed.text
    child = _run_queued(platform, runtime, resumed.json()["id"])
    assert child.status == RunStatus.SUCCEEDED, child.error_message
    assert child.spec_snapshot["execution_spec"]["config"]["steps"] == 200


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
