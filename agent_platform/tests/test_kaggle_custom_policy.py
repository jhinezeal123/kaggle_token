"""Focused acceptance for the owner-declared custom Kaggle CPU allowance.

Everything here is local: no vendor client, no network and no real credential. The
account fixture is an obviously fake KGAT value in a temporary account root, and the
project fixture is a temporary copy of the protected harness plus one owner template
and one pinned CSV, so no tracked file is edited by a test.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent_platform.execution.bundle import create_bundle, load_verified
from agent_platform.infrastructure.kaggle_gate import (
    CUSTOM_ACCELERATORS, CUSTOM_MAX_ARTIFACT_BYTES, CUSTOM_MAX_INPUT_BYTES,
    CUSTOM_MAX_OUTPUT_BYTES, CUSTOM_MAX_PACKAGE_BYTES, CUSTOM_MAX_RESULT_BYTES,
    CUSTOM_MAX_RUNTIME_SECONDS, CUSTOM_MAX_RUNS,
    CUSTOM_POLICY_KEYS, CUSTOM_POLICY_NAME, CUSTOM_RESERVATIONS_NAME, KaggleLaunchGate,
    custom_policy_digest, custom_policy_is_valid, policy_is_valid,
)
from agent_platform.ports.research_outputs import normalize_module_contract

REPO = Path(__file__).resolve().parents[2]
ACCOUNT = "custom-owner.txt"
USERNAME = "customowner"
TOKEN = "KGAT_fixture-custom-token-not-a-real-secret"
RUN_ID = "run_" + "c" * 32
OTHER_RUN_ID = "run_" + "d" * 32
PROBE_RUN_ID = "run_" + "e" * 32
REQUEST_ID = "req_" + "f" * 32
TEMPLATE = "agent_platform/workloads/owner_template.py"
DATA = "agent_platform/data/measurements.csv"
PROVEN_PYTHON = "3.12"
CSV_SOURCE = "row_id,value,group\n1,12.5,a\n2,15.0,a\n3,9.25,b\n4,11.75,b\n5,20.0,c\n6,7.5,c\n"

# The member's module: it reads only the pinned input, declares its own scope and
# returns the declared ETC payload. It never invents a metric or a synthetic file.
SOURCE = b'''from __future__ import annotations
import csv, json, math
from pathlib import Path

def _values(context):
    entry = context["inputs"]["files"][0]
    path = Path(context["input_dir"]) / Path(entry["path"]).name
    with path.open(encoding="utf-8", newline="") as handle:
        return [float(row["value"]) for row in csv.DictReader(handle)]

def preflight(context):
    values = _values(context)[:3]
    if not values or not all(math.isfinite(value) for value in values):
        return {"passed": False, "scope": {"rows_checked": len(values)}}
    return {"passed": True, "scope": {"rows_checked": len(values)}}

def run(context):
    values = _values(context)
    total = sum(values)
    if not values or not math.isfinite(total):
        raise ValueError("Pinned input has no finite values")
    out = Path(context["output_dir"]); out.mkdir(parents=True, exist_ok=True)
    (out / "processed.csv").write_text(
        "value\\n" + "\\n".join(f"{value:.6f}" for value in values) + "\\n", encoding="utf-8")
    summary = {"rows": len(values), "total": total}
    (out / "summary.json").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
    (out / "report.json").write_text(json.dumps({"task": "sum of the pinned column", **summary},
                                                sort_keys=True), encoding="utf-8")
    return {"measurements": {},
            "payload": {"rows": len(values), "synthetic": True, "column": "value", "transform": "sum"},
            "artifacts": [{"kind": "dataset", "path": "processed.csv"},
                          {"kind": "summary", "path": "summary.json"},
                          {"kind": "report", "path": "report.json"}]}
'''


def project(tmp_path: Path) -> Path:
    """A temporary project root: the protected harness plus the owner template and pinned CSV."""
    root = tmp_path / "project"
    execution = root / "agent_platform" / "execution"
    execution.mkdir(parents=True)
    (root / "agent_platform" / "__init__.py").write_bytes(b"")
    (execution / "__init__.py").write_bytes(b"")
    for name in ("bundle.py", "runner.py", "supervisor.py"):
        (execution / name).write_bytes((REPO / "agent_platform" / "execution" / name).read_bytes())
    workloads = root / "agent_platform" / "workloads"
    workloads.mkdir()
    (workloads / "owner_template.py").write_bytes(
        (REPO / "agent_platform" / "workloads" / "project_template.py").read_bytes())
    data = root / "agent_platform" / "data"
    data.mkdir()
    (data / "measurements.csv").write_text(CSV_SOURCE, encoding="utf-8")
    return root


def gate_for(tmp_path: Path, *, verify: bool = True, profile: bool = True,
             python: str = PROVEN_PYTHON) -> KaggleLaunchGate:
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    accounts = tmp_path / "accounts"
    accounts.mkdir(parents=True, exist_ok=True)
    (accounts / "accounts.json").write_text(
        json.dumps({"accounts": {ACCOUNT: {"username": USERNAME}}}), encoding="utf-8")
    (accounts / ACCOUNT).write_text(TOKEN, encoding="utf-8")
    if profile:
        (runtime / "kaggle-runtime-profile.json").write_text(json.dumps({
            "version": 1, "account_ref": ACCOUNT, "username": USERNAME, "python": python,
            "kernel_id": "136982660", "script_version_id": 216340773, "session_id": 355058895,
            "source_sha256": "a" * 64, "manifest_sha256": "b" * 64, "result_sha256": "c" * 64,
            "run_id": PROBE_RUN_ID, "requested_slug": f"{USERNAME}/ailab-{PROBE_RUN_ID[4:]}",
            "actual_ref": f"{USERNAME}/ailab-{PROBE_RUN_ID[4:]}",
            "kernel_slug": f"{USERNAME}/ailab-{PROBE_RUN_ID[4:]}",
        }), encoding="utf-8")
    gate = KaggleLaunchGate(runtime, project(tmp_path), accounts)
    if verify:
        gate.record_verified_identity(ACCOUNT, USERNAME, TOKEN, USERNAME, True)
    return gate


def custom_contract(project_root: Path, *, recipe: str = "project.measurements",
                    task_kind: str = "Processing", dependencies: list | None = None,
                    template: str = TEMPLATE, run_config: dict | None = None,
                    result_schema: dict | None = None) -> dict:
    schema = result_schema if result_schema is not None else (
        {"kind": "registered-training-metric"} if task_kind == "Training" else {
            "kind": "etc-task-output", "task_subtype": "Processing", "metrics_allowed": False,
            "required_artifact_kinds": ["dataset", "summary", "report"],
            "required_payload_fields": ["rows", "synthetic", "column", "transform"],
            "required_payload_types": {"rows": "integer", "synthetic": "boolean",
                                       "column": "string", "transform": "string"}})
    declared = {
        "version": 1, "recipe": recipe, "task_kind": task_kind,
        "template": {"path": template,
                     "sha256": hashlib.sha256((project_root / template).read_bytes()).hexdigest()},
        "editable_files": ["workload.py"], "max_file_bytes": 65_536, "max_total_bytes": 131_072,
        "run_config": run_config or {"task_subtype": "Processing", "column": "value",
                                     "transform": "sum", "synthetic_data": True},
        "preflight": {"enabled": True, "scope": "3-row bounded sample"},
        "result_schema": schema, "dependencies": dependencies or [],
    }
    # The port normalizes the declared kind to its canonical vocabulary, exactly as
    # the approval integration does, so the gate compares canonical values only.
    return normalize_module_contract(declared, task_kind="TRAINING" if task_kind == "Training" else "Processing")


def custom_bundle(project_root: Path, artifacts: Path, *, contract: dict, run_id: str = RUN_ID,
                  data_path: str = DATA, timeout: int = 60, max_output_bytes: int = 262_144,
                  preflight: bool = True, python: str = PROVEN_PYTHON,
                  evaluation: dict | None = None, notebook_type: str = "ETC",
                  task_subtype: str = "Processing", result_schema: dict | None = None,
                  device: str = "cpu", policy_pin: str | None = None):
    data_bytes = (project_root / data_path).read_bytes()
    source_sha256 = hashlib.sha256(SOURCE).hexdigest()
    spec = {"recipe": contract["recipe"], "provider": "kaggle",
            "target_runtime": {"provider": "kaggle", "python": python},
            "source_path": f"research-proposals/{REQUEST_ID}/workload.py",
            "source_sha256": source_sha256, "source_files": [], "source_hashes": {},
            "dependencies": [dict(item) for item in contract["dependencies"]],
            "workspace_id": "ws_fixture", "experiment_id": "exp_fixture",
            "notebook_type": notebook_type, "task_subtype": task_subtype,
            "config": dict(contract["run_config"]), "evaluation": evaluation if evaluation is not None else {},
            "data_spec": {"path": data_path}, "data_path": data_path,
            "data_path_sha256": hashlib.sha256(data_bytes).hexdigest(),
            "result_schema": result_schema if result_schema is not None else contract["result_schema"],
            "preflight": preflight, "timeout_seconds": timeout, "device": device,
            "max_output_bytes": max_output_bytes, "module_contract": contract,
            "research_proposal": {"request_id": REQUEST_ID, "context_sha256": "1" * 64,
                                  "diff_sha256": "2" * 64, "source_sha256": source_sha256,
                                  "data_sha256": hashlib.sha256(data_bytes).hexdigest()}}
    if policy_pin is not None:
        spec["custom_policy_sha256"] = policy_pin
    return create_bundle(artifacts, run_id, spec, project_root=project_root,
                         proposal_source=SOURCE, proposal_dataset=data_bytes)


def bundle_manifest(project_root: Path, artifacts_root: Path, *, contract_kwargs: dict | None = None,
                    **bundle_kwargs) -> tuple[Path, str, dict]:
    contract = custom_contract(project_root, **(contract_kwargs or {}))
    bundle, digest = custom_bundle(project_root, artifacts_root / "artifacts", contract=contract,
                                   **bundle_kwargs)
    return bundle, digest, load_verified(bundle, digest)


def smoke_policy(**more) -> dict:
    value = {"version": 1, "enabled": True, "launch_authorized": True, "account_ref": ACCOUNT,
             "username": USERNAME, "private": True, "target_python": PROVEN_PYTHON,
             "accelerator": "CPU", "data_scope": "synthetic-only", "max_runs": 1,
             "max_runtime_seconds": 60, "max_package_bytes": 1_000_000,
             "allowed_competitions": [], "allowed_datasets": []}
    value.update(more)
    assert policy_is_valid(value)
    return value


def custom_policy(**more) -> dict:
    """A custom document at the previous, smaller ceilings: an old file must stay valid."""
    value = {"version": 1, "enabled": True, "launch_authorized": True, "account_ref": ACCOUNT,
             "username": USERNAME, "private": True, "accelerator": "CPU",
             "data_scope": "embedded-pinned-file", "target_python": PROVEN_PYTHON,
             "allowed_recipes": ["project.measurements"], "max_runs": 3,
             "max_runtime_seconds": 1800, "max_package_bytes": 1_000_000,
             "max_input_bytes": 1_000_000, "max_output_bytes": 8_000_000,
             "allowed_competitions": [], "allowed_datasets": []}
    value.update(more)
    assert set(value) == set(CUSTOM_POLICY_KEYS)
    return value


def test_a_document_saved_under_the_previous_ceilings_still_validates(tmp_path):
    assert custom_policy_is_valid(custom_policy())
    assert custom_policy_is_valid(custom_policy(max_runs=CUSTOM_MAX_RUNS,
                                                max_runtime_seconds=CUSTOM_MAX_RUNTIME_SECONDS,
                                                max_output_bytes=CUSTOM_MAX_OUTPUT_BYTES))
    # The two real technical constraints of the private transfer are unchanged.
    assert custom_policy_is_valid(custom_policy(max_package_bytes=CUSTOM_MAX_PACKAGE_BYTES + 1)) is False
    assert custom_policy_is_valid(custom_policy(max_input_bytes=CUSTOM_MAX_INPUT_BYTES + 1)) is False
    # An accelerator the route cannot describe end to end is still refused; CPU and GPU
    # are the two the frozen manifest, the runner and the request can agree on.
    assert custom_policy_is_valid(custom_policy(accelerator="GPU"))
    assert custom_policy_is_valid(custom_policy(accelerator="CUDA")) is False
    assert custom_policy_is_valid(custom_policy(accelerator="TPU")) is False
    # G1's own validator keeps its exact smoke shape: a custom document is not one.
    assert policy_is_valid(custom_policy()) is False and policy_is_valid(smoke_policy())
    assert set(CUSTOM_ACCELERATORS) == {"CPU", "GPU"}


def test_an_owner_can_declare_a_budget_that_carries_real_training(tmp_path):
    gate = gate_for(tmp_path)
    saved = gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                                  enable=True, launch_authorized=True, max_runs=CUSTOM_MAX_RUNS,
                                  max_runtime_seconds=CUSTOM_MAX_RUNTIME_SECONDS,
                                  max_output_bytes=CUSTOM_MAX_OUTPUT_BYTES)
    assert saved["max_runs"] == 1_000 and saved["max_runtime_seconds"] == 43_200
    assert saved["max_output_bytes"] == 100_000_000
    status = gate.custom_status(ACCOUNT)
    assert status["ready"] is True
    # A client offers exactly what this gate would accept, so the two can never disagree.
    assert status["bounds"] == {"max_runs": CUSTOM_MAX_RUNS,
                                "max_runtime_seconds": CUSTOM_MAX_RUNTIME_SECONDS,
                                "max_package_bytes": CUSTOM_MAX_PACKAGE_BYTES,
                                "max_input_bytes": CUSTOM_MAX_INPUT_BYTES,
                                "max_output_bytes": CUSTOM_MAX_OUTPUT_BYTES,
                                "max_artifact_output_bytes": CUSTOM_MAX_ARTIFACT_BYTES,
                                "max_result_output_bytes": CUSTOM_MAX_RESULT_BYTES,
                                "accelerators": ["CPU", "GPU"]}
    for field, value in (("max_runs", CUSTOM_MAX_RUNS + 1),
                         ("max_runtime_seconds", CUSTOM_MAX_RUNTIME_SECONDS + 1),
                         ("max_output_bytes", CUSTOM_MAX_OUTPUT_BYTES + 1)):
        with pytest.raises(ValueError):
            gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                                  **{field: value})
    assert gate.custom_status(ACCOUNT)["used_runs"] == 0


def test_a_gpu_allowance_needs_a_cuda_pin_and_never_stamps_one_on_a_cpu_run(tmp_path):
    """A GPU allowance is a mapping, not a wish: policy, frozen pin and real device agree."""
    from agent_platform.execution.runner import _verified_environment
    gate = gate_for(tmp_path)
    with pytest.raises(ValueError, match="implemented accelerator"):
        gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                              accelerator="TPU")
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], accelerator="GPU",
                          enable=True, launch_authorized=True)
    assert gate.custom_status(ACCOUNT)["accelerator"] == "GPU"
    # A CPU bundle under a GPU allowance is refused, and a CUDA bundle under the default
    # CPU allowance is refused: the pin and the policy must name the same device.
    cpu_bundle, cpu_digest, cpu_manifest = bundle_manifest(
        gate_for(tmp_path / "cpu-root").project_root, tmp_path / "cpu-artifacts")
    assert cpu_manifest["resource_limits"]["device"] == "cpu"
    with pytest.raises(RuntimeError, match="does not match the accelerator"):
        gate.custom_context(ACCOUNT, USERNAME, cpu_manifest, cpu_digest)
    cuda_bundle, cuda_digest, cuda_manifest = bundle_manifest(
        gate_for(tmp_path / "gpu-root").project_root, tmp_path / "gpu-artifacts", device="cuda")
    assert cuda_manifest["resource_limits"]["device"] == "cuda"
    context = gate.custom_context(ACCOUNT, USERNAME, cuda_manifest, cuda_digest)
    assert context["accelerator"] == "GPU"
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], enable=True,
                          launch_authorized=True)
    with pytest.raises(RuntimeError, match="does not match the accelerator"):
        gate.custom_context(ACCOUNT, USERNAME, cuda_manifest, cuda_digest)
    # Fail closed on this physical CPU machine: the pinned bundle is refused instead of
    # producing a run that claims a device it never had.
    assert _verified_environment(cpu_manifest)["device"] == "cpu"
    with pytest.raises(RuntimeError, match="CUDA device"):
        _verified_environment(cuda_manifest)
    with pytest.raises(ValueError, match="unsupported device"):
        _verified_environment({"resource_limits": {"device": "gpu"}})
    assert cuda_bundle.is_dir()


def test_every_status_path_carries_the_bounds_a_configure_form_needs(tmp_path):
    """A first policy is configured from these bounds, and none of them means ready."""
    from agent_platform.infrastructure.kaggle_gate import custom_bounds
    expected = custom_bounds()
    assert expected == {"max_runs": CUSTOM_MAX_RUNS, "max_runtime_seconds": CUSTOM_MAX_RUNTIME_SECONDS,
                        "max_package_bytes": CUSTOM_MAX_PACKAGE_BYTES,
                        "max_input_bytes": CUSTOM_MAX_INPUT_BYTES,
                        "max_output_bytes": CUSTOM_MAX_OUTPUT_BYTES,
                        "max_artifact_output_bytes": CUSTOM_MAX_ARTIFACT_BYTES,
                        "max_result_output_bytes": CUSTOM_MAX_RESULT_BYTES,
                        "accelerators": ["CPU", "GPU"]}
    absent = gate_for(tmp_path / "absent").custom_status()
    assert absent["configured"] is False and absent["ready"] is False and absent["bounds"] == expected
    gate = gate_for(tmp_path / "present")
    # An invalid document reports the same choices and never claims readiness.
    gate.custom_path.write_text('{"version":1,"accelerator":"GPU"}', encoding="utf-8")
    invalid = gate.custom_status()
    assert invalid["configured"] is False and invalid["ready"] is False and invalid["bounds"] == expected
    gate.custom_path.unlink()
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], accelerator="GPU",
                          enable=True, launch_authorized=True)
    configured = gate.custom_status(ACCOUNT)
    assert configured["configured"] is True and configured["bounds"] == expected
    assert configured["accelerator"] == "GPU" and "private GPU owner-declared" in configured["reason"]
    # A wrong account sees the same bounds with readiness refused, never granted by them.
    wrong = gate.custom_status("other-owner.txt")
    assert wrong["bounds"] == expected and wrong["enabled"] is False and wrong["ready"] is False
    assert wrong["used_runs"] == 0 and wrong["max_runs"] == configured["max_runs"] == 1
    # Bounds are the ceilings a form may offer, never the value already saved.
    assert wrong["bounds"]["max_runs"] == CUSTOM_MAX_RUNS != wrong["max_runs"]


def test_a_queued_attempt_refuses_when_the_allowance_was_edited_while_it_waited(tmp_path):
    """The approved policy digest travels in the bundle, so a queued attempt cannot drift."""
    project_root = gate_for(tmp_path).project_root
    approved = gate_for(tmp_path / "owner")
    approved.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                              enable=True, launch_authorized=True)
    digest = approved.custom_status(ACCOUNT)["policy_sha256"]
    bundle, pinned, manifest = bundle_manifest(project_root, tmp_path / "pinned", policy_pin=digest)
    assert manifest["custom_policy_sha256"] == digest and load_verified(bundle, pinned)
    assert approved.custom_context(ACCOUNT, USERNAME, manifest, pinned)["policy_sha256"] == digest
    # The owner edits the allowance while the attempt is queued: the launch is refused
    # before anything is permitted, rather than being retargeted to the new document.
    approved.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                              enable=True, launch_authorized=True, max_runs=5)
    assert approved.custom_status(ACCOUNT)["policy_sha256"] != digest
    with pytest.raises(RuntimeError, match="packaged against a different custom Kaggle policy"):
        approved.custom_context(ACCOUNT, USERNAME, manifest, pinned)
    # A bundle with no pin is the direct path only, and a malformed pin is never packaged.
    _bundle, _digest, unpinned = bundle_manifest(project_root, tmp_path / "unpinned")
    assert "custom_policy_sha256" not in unpinned
    assert approved.custom_context(ACCOUNT, USERNAME, unpinned, _digest)["policy_sha256"] != digest
    with pytest.raises(ValueError, match="exact policy document digest"):
        bundle_manifest(project_root, tmp_path / "malformed", policy_pin="not-a-digest")


def test_custom_policy_is_absent_by_default_and_pins_only_a_proven_python(tmp_path):
    gate = gate_for(tmp_path)
    absent = gate.custom_status()
    assert absent["configured"] is False and absent["enabled"] is False and absent["ready"] is False
    assert "No local custom Kaggle workload policy" in absent["reason"]
    # No profile exists yet: the adapter refuses to invent a Python pin.
    unproven = gate_for(tmp_path / "later", profile=False)
    with pytest.raises(RuntimeError, match="verified runtime profile"):
        unproven.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], enable=True,
                                  launch_authorized=True)
    # One purpose, one exact key set, one private CPU account: everything else is refused.
    good = {"version": 1, "enabled": False, "launch_authorized": False, "account_ref": ACCOUNT,
            "username": USERNAME, "private": True, "accelerator": "CPU",
            "data_scope": "embedded-pinned-file", "target_python": PROVEN_PYTHON,
            "allowed_recipes": ["project.measurements"], "max_runs": 1, "max_runtime_seconds": 900,
            "max_package_bytes": 1_000_000, "max_input_bytes": 1_000_000, "max_output_bytes": 1_000_000,
            "allowed_competitions": [], "allowed_datasets": []}
    assert custom_policy_is_valid(good) is True
    assert custom_policy_is_valid({**good, "device": "gpu"}) is False
    assert custom_policy_is_valid({**good, "accelerator": "GPU"}) is True
    assert custom_policy_is_valid({**good, "accelerator": "TPU"}) is False
    assert custom_policy_is_valid({**good, "private": False}) is False
    assert custom_policy_is_valid({**good, "allowed_recipes": ["training.linear_synthetic"]}) is False
    assert custom_policy_is_valid({**good, "allowed_datasets": ["someone/data"]}) is False
    assert custom_policy_is_valid({**good, "max_runtime_seconds": CUSTOM_MAX_RUNTIME_SECONDS + 1}) is False
    assert custom_policy_is_valid({**good, "max_runs": CUSTOM_MAX_RUNS + 1}) is False
    assert custom_policy_is_valid({**good, "max_output_bytes": CUSTOM_MAX_OUTPUT_BYTES + 1}) is False
    assert custom_policy_is_valid({**good, "max_package_bytes": CUSTOM_MAX_PACKAGE_BYTES + 1}) is False
    assert custom_policy_is_valid({**good, "max_input_bytes": CUSTOM_MAX_INPUT_BYTES + 1}) is False
    assert custom_policy_is_valid({**good, "target_python": "discover"}) is False
    assert custom_policy_is_valid({key: value for key, value in good.items()
                                   if key != "max_input_bytes"}) is False


def test_custom_allowance_is_owned_by_one_document_and_never_spends_the_smoke_counter(tmp_path):
    gate = gate_for(tmp_path)
    saved = gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"])
    assert saved["enabled"] is False and saved["used_runs"] == 0
    assert gate.custom_status()["reason"].startswith("Policy saved")
    assert json.loads(gate.custom_path.read_text(encoding="utf-8"))["enabled"] is False

    # A spent G1 smoke reservation for the same account stays exact and unrelated.
    gate.path.write_text(json.dumps(smoke_policy()), encoding="utf-8")
    gate.reservations.mkdir()
    spent = gate.reservations / f"{gate._reservation_name(ACCOUNT)}.{PROBE_RUN_ID}.json"
    spent.write_text(json.dumps({"account_ref": ACCOUNT, "run_id": PROBE_RUN_ID}), encoding="utf-8")
    assert gate._used(ACCOUNT) == 1
    assert (gate.status()["used_runs"], gate.status()["remaining_runs"]) == (1, 0)

    enabled = gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                                    enable=True, launch_authorized=True)
    assert enabled["enabled"] is True and enabled["ready"] is True
    assert enabled["policy_sha256"] == custom_policy_digest(
        json.loads(gate.custom_path.read_text(encoding="utf-8")))
    # Asking about another account never reports this document as ready for it.
    other = gate.custom_status("other-owner.txt")
    assert other["ready"] is False and other["enabled"] is False
    assert "does not authorize this exact account identity" in other["reason"]

    _, digest, manifest = bundle_manifest(gate.project_root, tmp_path)
    context = gate.custom_context(ACCOUNT, USERNAME, manifest, digest)
    assert context["mode"] == "custom" and context["target_python"] == PROVEN_PYTHON
    reserved = gate.authorize_custom(ACCOUNT, USERNAME, RUN_ID, 4_096, manifest, digest,
                                     pinned_policy_sha256=context["policy_sha256"])
    assert reserved["policy_sha256"] == context["policy_sha256"]
    assert (gate.custom_reservations / f"{gate._reservation_name(ACCOUNT)}.{RUN_ID}.json").is_file()
    assert gate.custom_reservations.name == CUSTOM_RESERVATIONS_NAME
    assert gate.custom_path.name == CUSTOM_POLICY_NAME
    # The two allowances are counted in their own directories, for the same account.
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 1
    assert gate._used(ACCOUNT) == 1 and gate.status()["used_runs"] == 1
    assert gate.custom_status()["used_runs"] == 1
    # One use, and a second attempt is refused instead of silently re-reserving.
    with pytest.raises(RuntimeError, match="allowance is consumed"):
        gate.authorize_custom(ACCOUNT, USERNAME, OTHER_RUN_ID, 4_096, manifest, digest,
                              pinned_policy_sha256=context["policy_sha256"])
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 1
    # Only a matching record can be released, and only through the custom directory.
    assert gate.release_proven_unsent(ACCOUNT, RUN_ID) is False
    assert gate.release_proven_unsent_custom(ACCOUNT, OTHER_RUN_ID) is False
    assert gate.release_proven_unsent_custom(ACCOUNT, RUN_ID) is True
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0
    assert gate._used(ACCOUNT) == 1


def test_custom_authorization_binds_the_intent_policy_digest(tmp_path):
    gate = gate_for(tmp_path)
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                          enable=True, launch_authorized=True)
    _, digest, manifest = bundle_manifest(gate.project_root, tmp_path)
    pinned = gate.custom_status()["policy_sha256"]
    with pytest.raises(RuntimeError, match="exact document"):
        gate.authorize_custom(ACCOUNT, USERNAME, RUN_ID, 4_096, manifest, digest,
                              pinned_policy_sha256="9" * 64)
    with pytest.raises(RuntimeError, match="exact document"):
        gate.authorize_custom(ACCOUNT, USERNAME, RUN_ID, 4_096, manifest, digest, pinned_policy_sha256=None)
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0
    # The owner widens the recipe list after approval: the approved attempt refuses
    # rather than being retargeted onto the new document.
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements", "project.other"],
                          enable=True, launch_authorized=True)
    assert gate.custom_status()["policy_sha256"] != pinned
    with pytest.raises(RuntimeError, match="exact document"):
        gate.authorize_custom(ACCOUNT, USERNAME, RUN_ID, 4_096, manifest, digest,
                              pinned_policy_sha256=pinned)
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0


def test_custom_context_refuses_identity_recipe_runtime_probe_and_bounds(tmp_path):
    gate = gate_for(tmp_path)
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                          enable=True, launch_authorized=True)
    _, digest, manifest = bundle_manifest(gate.project_root, tmp_path)
    assert gate.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    # Another account/username, or a name the policy does not own, never authorizes.
    with pytest.raises(RuntimeError, match="exact account identity"):
        gate.custom_context("other-owner.txt", USERNAME, manifest, digest)
    with pytest.raises(RuntimeError, match="exact account identity"):
        gate.custom_context(ACCOUNT, "otheruser", manifest, digest)
    # A policy that does not list this exact recipe refuses it.
    narrow = gate_for(tmp_path / "narrow")
    narrow.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.other"],
                            enable=True, launch_authorized=True)
    with pytest.raises(RuntimeError, match="does not allow this exact recipe"):
        narrow.custom_context(ACCOUNT, USERNAME, manifest, digest)
    # A built-in/probe bundle is not a custom contract at all, so the custom policy
    # is never the thing that authorizes it.
    probe_manifest = {"recipe": "training.linear_synthetic", "notebook_type": "TRAINING",
                      "target_runtime": {"provider": "kaggle", "python": "discover",
                                         "mode": "runtime_probe"}}
    assert gate.custom_context(ACCOUNT, USERNAME, probe_manifest, digest) is None
    # A tampered custom manifest cannot borrow probe mode or another runtime pin.
    tampered = json.loads(json.dumps(manifest))
    tampered["target_runtime"] = {"provider": "kaggle", "python": "discover", "mode": "runtime_probe"}
    with pytest.raises(RuntimeError, match="target runtime differs"):
        gate.custom_context(ACCOUNT, USERNAME, tampered, digest)
    tampered = json.loads(json.dumps(manifest))
    tampered["target_runtime"] = {"provider": "kaggle", "python": "3.11"}
    with pytest.raises(RuntimeError, match="target runtime differs"):
        gate.custom_context(ACCOUNT, USERNAME, tampered, digest)
    # Resource bounds are the policy's, not the caller's.
    _, _, slow = bundle_manifest(gate.project_root, tmp_path / "slow", timeout=120)
    gate_idle = gate_for(tmp_path / "bounds")
    gate_idle.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                               enable=True, launch_authorized=True, max_runtime_seconds=60,
                               max_output_bytes=262_144)
    with pytest.raises(RuntimeError, match="runtime exceeds"):
        gate_idle.custom_context(ACCOUNT, USERNAME, slow, digest)
    assert gate_idle.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    with pytest.raises(RuntimeError, match="package limit"):
        gate_idle.authorize_custom(ACCOUNT, USERNAME, RUN_ID, 10_000_000, manifest, digest,
                                   pinned_policy_sha256=gate_idle.custom_status()["policy_sha256"])
    with pytest.raises(RuntimeError, match="output bound exceeds"):
        slow_output = json.loads(json.dumps(manifest))
        slow_output["resource_limits"] = {**manifest["resource_limits"], "max_output_bytes": 8_000_000}
        gate_idle.custom_context(ACCOUNT, USERNAME, slow_output, digest)
    with pytest.raises(ValueError, match="Invalid custom execution attempt identity"):
        gate_idle.authorize_custom(ACCOUNT, USERNAME, "run_not-hex", 4_096, manifest, digest,
                                   pinned_policy_sha256=gate_idle.custom_status()["policy_sha256"])


def test_custom_refuses_code_data_dependency_and_traversal_drift(tmp_path):
    gate = gate_for(tmp_path)
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"],
                          enable=True, launch_authorized=True)
    project_root = gate.project_root
    contract = custom_contract(project_root)
    bundle, digest = custom_bundle(project_root, tmp_path / "artifacts", contract=contract)
    manifest = load_verified(bundle, digest)
    assert gate.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    # The owner template bytes changed after the contract was pinned.
    template = project_root / TEMPLATE
    template.write_text(template.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="owner template differs"):
        gate.custom_context(ACCOUNT, USERNAME, manifest, digest)
    (project_root / TEMPLATE).write_bytes((REPO / "agent_platform" / "workloads" / "project_template.py").read_bytes())
    assert gate.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    # The pinned input bytes changed after approval.
    csv_path = project_root / DATA
    csv_path.write_text(CSV_SOURCE.replace("12.5", "99.5"), encoding="utf-8")
    with pytest.raises(RuntimeError, match="pinned input file differs"):
        gate.custom_context(ACCOUNT, USERNAME, manifest, digest)
    csv_path.write_text(CSV_SOURCE, encoding="utf-8")
    assert gate.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    # A contract digest that no longer covers its own declared bytes.
    stale = json.loads(json.dumps(manifest))
    stale["module_contract"] = {**stale["module_contract"], "max_file_bytes": 65_537}
    with pytest.raises(RuntimeError, match="module contract digest differs"):
        gate.custom_context(ACCOUNT, USERNAME, stale, digest)
    # Declared wheels must be flat, hash-pinned and inside the wheelhouse.
    for broken in ({"name": "demo", "version": "1.0", "path": "wheelhouse/../evil.whl", "sha256": "a" * 64},
                   {"name": "demo", "version": "1.0", "path": "wheelhouse/demo-1.0-py3-none-any.whl",
                    "sha256": "not-a-digest"}):
        tampered = json.loads(json.dumps(manifest))
        tampered["dependencies"] = {"lock_version": 1, "packages": [broken]}
        with pytest.raises(RuntimeError, match="dependency wheels are malformed"):
            gate.custom_context(ACCOUNT, USERNAME, tampered, digest)
    # A data entry declared outside the data directory can never be read.
    outside = json.loads(json.dumps(manifest))
    outside["inputs"] = {**manifest["inputs"], "files": [
        {**manifest["inputs"]["files"][0], "source_path": "agent_platform/workloads/owner_template.py",
         "path": "input/owner_template.py"}]}
    with pytest.raises(RuntimeError, match="outside its allowed project directory"):
        gate.custom_context(ACCOUNT, USERNAME, outside, digest)
    traversal = json.loads(json.dumps(manifest))
    traversal["inputs"] = {**manifest["inputs"], "files": [
        {**manifest["inputs"]["files"][0], "source_path": "../../etc/passwd", "path": "input/passwd"}]}
    with pytest.raises(RuntimeError, match="outside its allowed project directory"):
        gate.custom_context(ACCOUNT, USERNAME, traversal, digest)
    # Only one pinned input file, exactly as the policy declares.
    extra = json.loads(json.dumps(manifest))
    extra["inputs"] = {**manifest["inputs"],
                       "files": manifest["inputs"]["files"] + [manifest["inputs"]["files"][0]]}
    with pytest.raises(RuntimeError, match="exactly one pinned input file"):
        gate.custom_context(ACCOUNT, USERNAME, extra, digest)
    # Preflight, task kind, device and the result/evaluation contract are all re-checked.
    for mutation, message in (
            (lambda value: value.__setitem__("preflight", {"enabled": False}), "preflight to be enabled"),
            (lambda value: value.__setitem__("notebook_type", "TRAINING"), "task kind"),
            (lambda value: value.__setitem__("resource_limits", {**value["resource_limits"], "device": "gpu"}),
             "does not match the accelerator"),
            (lambda value: value.__setitem__("resource_limits", {**value["resource_limits"], "device": "cuda"}),
             "does not match the accelerator"),
            (lambda value: value.__setitem__("result_schema", {**value["result_schema"], "metrics_allowed": True}),
             "ETC output contract"),
            (lambda value: value.__setitem__("evaluation", {"metric": "mse"}), "ETC output contract"),
            (lambda value: value.__setitem__("parent_run_id", OTHER_RUN_ID), "does not resume"),
            (lambda value: value.__setitem__("config", {"column": "other"}), "owner run configuration"),
            (lambda value: value.__setitem__("inputs", {"kind": "synthetic", "files": []}),
             "exactly one pinned input file")):
        tampered = json.loads(json.dumps(manifest))
        mutation(tampered)
        with pytest.raises(RuntimeError, match=message):
            gate.custom_context(ACCOUNT, USERNAME, tampered, digest)
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0


def test_custom_training_contract_binds_its_evaluation_and_declared_artifacts(tmp_path):
    gate = gate_for(tmp_path)
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.training"], enable=True,
                          launch_authorized=True)
    run_config = {"task_subtype": "Training", "synthetic_data": True}
    contract = custom_contract(gate.project_root, recipe="project.training", task_kind="Training",
                               run_config=run_config)
    # Without a declared checkpoint the contract requires only the report artifact,
    # exactly as the port normalizes it; a checkpoint stays optional by contract.
    assert contract["result_schema"] == {"kind": "registered-training-metric",
                                         "required_artifact_kinds": ["report"]}
    evaluation = {"schema": "custom_rmse", "version": "1", "metric": "rmse", "direction": "minimize",
                  "dataset": "pinned-csv", "split": "held-out", "scope": "fixture", "seed": 17,
                  "synthetic_data_policy": "owner-declared sample"}
    schema = {**contract["result_schema"], "metric": "rmse", "version": "1", "direction": "minimize"}
    _, digest, manifest = bundle_manifest(
        gate.project_root, tmp_path, contract_kwargs={"recipe": "project.training",
            "task_kind": "Training", "run_config": run_config},
        evaluation=evaluation, notebook_type="TRAINING", task_subtype="Training",
        result_schema=schema)
    assert manifest["notebook_type"] == "TRAINING" and manifest["task_subtype"] == "Training"
    assert gate.custom_context(ACCOUNT, USERNAME, manifest, digest)["mode"] == "custom"
    # Each mutation below stands for a differently built deployment whose own digest
    # would differ; the adapter must refuse the shape, not re-pin it.
    disagreed = json.loads(json.dumps(manifest))
    disagreed["result_schema"] = {**schema, "metric": "mae"}
    with pytest.raises(RuntimeError, match="evaluation contract"):
        gate.custom_context(ACCOUNT, USERNAME, disagreed, digest)
    bare = json.loads(json.dumps(manifest))
    bare["evaluation"] = {}
    with pytest.raises(RuntimeError, match="evaluation contract"):
        gate.custom_context(ACCOUNT, USERNAME, bare, digest)
    # A contract that does declare a checkpoint must see it in the pinned schema.
    declared = {"kind": "registered-training-metric", "checkpoint_validation": "structured-record-v1"}
    checkpoint_contract = custom_contract(gate.project_root, recipe="project.training",
                                          task_kind="Training", run_config=run_config,
                                          result_schema=declared)
    assert checkpoint_contract["result_schema"]["required_artifact_kinds"] == ["checkpoint", "report"]
    checkpoint_schema = {**checkpoint_contract["result_schema"], "metric": "rmse", "version": "1",
                         "direction": "minimize"}
    _, checkpoint_digest, checkpoint_manifest = bundle_manifest(
        gate.project_root, tmp_path / "checkpoint", contract_kwargs={"recipe": "project.training",
            "task_kind": "Training", "run_config": run_config, "result_schema": declared},
        evaluation=evaluation, notebook_type="TRAINING", task_subtype="Training",
        result_schema=checkpoint_schema)
    assert gate.custom_context(ACCOUNT, USERNAME, checkpoint_manifest,
                               checkpoint_digest)["mode"] == "custom"
    dropped = json.loads(json.dumps(checkpoint_manifest))
    dropped["result_schema"] = {**checkpoint_schema, "required_artifact_kinds": ["report"]}
    with pytest.raises(RuntimeError, match="evaluation contract"):
        gate.custom_context(ACCOUNT, USERNAME, dropped, checkpoint_digest)
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0
