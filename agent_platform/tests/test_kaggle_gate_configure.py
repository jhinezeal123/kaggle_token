"""Re-configuring the public gate keeps a verified runtime pin for its own exact context.

Each case drives the real public bootstrap function and the real gate on temp files; no
network, SDK or provider call is involved. The pin is only ever read back from the
validated policy, so these tests also show that no caller can supply one.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent_platform.apps.bootstrap import configure_kaggle_gate
from agent_platform.execution.bundle import create_bundle
from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate

OWNER = "owner.txt"
USERNAME = "owner"
OTHER = "other.txt"
PINNED_PYTHON = "3.11.9"
RUN_ID = "run_" + "e" * 32
DIGEST = "a" * 64
PROFILE_NAME = "kaggle-runtime-profile.json"
POLICY_NAME = "kaggle-smoke-policy.json"
RESERVATIONS = "kaggle-smoke-reservations"


def _project(root: Path) -> Path:
    """A project root carrying the recipe and runner sources a bundle pins."""
    project = root / "project"
    workload = project / "agent_platform" / "workloads"
    workload.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "workloads" / "training_linear.py"
    (workload / "training_linear.py").write_bytes(source.read_bytes())
    execution = project / "agent_platform" / "execution"
    execution.mkdir()
    for name in ("__init__.py", "bundle.py", "runner.py", "supervisor.py"):
        original = Path(__file__).resolve().parents[1] / "execution" / name
        (execution / name).write_bytes(b"" if name == "__init__.py" else original.read_bytes())
    return project


def _register(accounts: Path, account_ref: str, username: str, token: str) -> None:
    registry = accounts / "accounts.json"
    rows = json.loads(registry.read_text(encoding="utf-8")) if registry.is_file() else {"accounts": {}}
    rows["accounts"][account_ref] = {"username": username}
    registry.write_text(json.dumps(rows), encoding="utf-8")
    (accounts / account_ref).write_text(token, encoding="utf-8")


def _pinned_owner(root: Path) -> dict:
    """A verified owner with one spent probe allowance and the pin that exact probe recorded."""
    root.mkdir(parents=True, exist_ok=True)
    project = _project(root)
    accounts = root / "accounts"
    accounts.mkdir()
    token = "KGAT_" + "x" * 32
    _register(accounts, OWNER, USERNAME, token)
    catalog = root / "state" / "catalog.sqlite3"
    gate = KaggleLaunchGate(catalog.parent, project, accounts)
    gate.record_verified_identity(OWNER, USERNAME, token, USERNAME, True)
    opened = configure_kaggle_gate(project, catalog, OWNER, max_runs=1, max_runtime_seconds=60,
                                   max_package_bytes=1_000_000, target_python="discover",
                                   enable=True, launch_authorized=True, account_root=accounts)
    assert opened["ready"] is True and opened["remaining_runs"] == 1

    source = Path(__file__).resolve().parents[1] / "workloads" / "training_linear.py"
    spec = {"recipe": "training.linear_synthetic", "provider": "kaggle",
            "target_runtime": {"provider": "kaggle", "python": "discover", "mode": "runtime_probe"},
            "source_path": "agent_platform/workloads/training_linear.py",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "workspace_id": "ws_test", "experiment_id": "exp_test", "notebook_type": "TRAINING",
            "task_subtype": "Training", "config": {"steps": 20, "seed": 17},
            "evaluation": {"schema": "synthetic_mse", "version": "1", "metric": "mse",
                           "direction": "minimize", "dataset": "synthetic", "split": "held-out",
                           "scope": "one point", "seed": 17,
                           "synthetic_data_policy": "synthetic only"},
            "timeout_seconds": 60, "preflight": True, "max_output_bytes": 1_000_000}
    bundle, digest = create_bundle(root / "bundle", RUN_ID, spec, project_root=project)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    gate.authorize(OWNER, USERNAME, RUN_ID, 900_000, manifest, digest)
    assert gate.status(OWNER)["used_runs"] == 1

    result = {"run_id": RUN_ID, "terminal_outcome": "SUCCEEDED",
              "source_ref": manifest["source"]["sha256"], "evaluation": manifest["evaluation"],
              "evaluation_ref": manifest["evaluation_sha256"],
              "result_schema": manifest["result_schema"], "preflight": "PASSED",
              "measurements": {"mse": 1.25}, "environment": {"python": PINNED_PYTHON, "device": "cpu"}}
    handle = {"account_ref": OWNER, "username": USERNAME, "slug": f"{USERNAME}/ailab-{RUN_ID[4:]}",
              "actual_ref": f"{USERNAME}/ailab-{RUN_ID[-8:]}", "version": 1, "kernel_id": 123,
              "script_version_id": 124, "session_id": 125, "receipt_source_sha256": "d" * 64}
    gate.record_runtime_probe(OWNER, USERNAME, RUN_ID, manifest, digest, result, handle, DIGEST)
    return {"project": project, "accounts": accounts, "catalog": catalog, "digest": digest,
            "state": catalog.parent, "profile": json.loads((catalog.parent / PROFILE_NAME).read_text(encoding="utf-8"))}


def _configure(state: dict, **overrides) -> dict:
    arguments = {"max_runs": 2, "max_runtime_seconds": 60, "max_package_bytes": 1_000_000,
                 "target_python": PINNED_PYTHON, "enable": True, "launch_authorized": True}
    arguments.update(overrides)
    account_ref = arguments.pop("account_ref", OWNER)
    return configure_kaggle_gate(state["project"], state["catalog"], account_ref,
                                 account_root=state["accounts"], **arguments)


def _policy(state: dict) -> dict:
    return json.loads((state["state"] / POLICY_NAME).read_text(encoding="utf-8"))


def test_public_configure_keeps_the_verified_probe_pin_and_reports_the_remaining_allowance(tmp_path):
    state = _pinned_owner(tmp_path / "raised")
    result = _configure(state, max_runs=2)
    stored = _policy(state)
    assert stored["runtime_probe_run_id"] == state["profile"]["run_id"] == RUN_ID
    assert stored["runtime_probe_manifest_sha256"] == state["profile"]["manifest_sha256"] == state["digest"]
    assert stored["target_python"] == state["profile"]["python"] == PINNED_PYTHON
    assert (result["enabled"], result["ready"]) == (True, True)
    assert (result["used_runs"], result["remaining_runs"], result["max_runs"]) == (1, 1, 2)


def test_public_configure_with_an_unchanged_cap_keeps_the_allowance_spent(tmp_path):
    state = _pinned_owner(tmp_path / "same")
    result = _configure(state, max_runs=1)
    assert _policy(state)["runtime_probe_run_id"] == RUN_ID
    assert (result["enabled"], result["ready"]) == (True, False)
    assert (result["used_runs"], result["remaining_runs"], result["max_runs"]) == (1, 0, 1)
    assert result["reason"] == "Configured smoke run allowance is used"


def test_public_configure_drops_the_pin_when_the_account_target_or_profile_changes(tmp_path):
    # A different target Python cannot reuse the pin that proved the previous one.
    changed_target = _pinned_owner(tmp_path / "target")
    result = _configure(changed_target, target_python="3.12.9")
    assert "runtime_probe_run_id" not in _policy(changed_target)
    assert (result["enabled"], result["ready"]) == (False, False)
    assert result["reason"] == "Target Kaggle Python must be pinned from a verified runtime diagnostic"

    # A different verified account cannot inherit the previous account's probe.
    changed_account = _pinned_owner(tmp_path / "account")
    other_token = "KGAT_" + "y" * 32
    _register(changed_account["accounts"], OTHER, "other", other_token)
    gate = KaggleLaunchGate(changed_account["state"], changed_account["project"], changed_account["accounts"])
    gate.record_verified_identity(OTHER, "other", other_token, "other", True)
    result = _configure(changed_account, account_ref=OTHER)
    assert "runtime_probe_run_id" not in _policy(changed_account)
    assert (result["enabled"], result["ready"]) == (False, False)
    assert result["reason"] == "Target Kaggle Python must be pinned from a verified runtime diagnostic"

    # A runtime profile that no longer matches the policy cannot keep the pin alive.
    changed_profile = _pinned_owner(tmp_path / "profile")
    profile = dict(changed_profile["profile"])
    profile["manifest_sha256"] = "f" * 64
    (changed_profile["state"] / PROFILE_NAME).write_text(json.dumps(profile, sort_keys=True), encoding="utf-8")
    result = _configure(changed_profile)
    assert "runtime_probe_run_id" not in _policy(changed_profile)
    assert (result["enabled"], result["ready"]) == (False, False)
    assert result["reason"] == "Target Kaggle Python must be pinned from a verified runtime diagnostic"


def test_public_configure_leaves_the_spent_reservation_byte_identical(tmp_path):
    state = _pinned_owner(tmp_path / "kept")
    reservations = state["state"] / RESERVATIONS
    before = {path.name: path.read_bytes() for path in reservations.iterdir()}
    assert len(before) == 1 and next(iter(before)).endswith(f".{RUN_ID}.json")
    _configure(state, max_runs=3, max_runtime_seconds=600, max_package_bytes=900_000)
    _configure(state, max_runs=1)
    _configure(state, target_python="3.12.9")
    _configure(state, enable=False, launch_authorized=False)
    assert {path.name: path.read_bytes() for path in reservations.iterdir()} == before
    assert state["state"].joinpath(RESERVATIONS).is_dir()
    assert KaggleLaunchGate(state["state"], state["project"], state["accounts"]).status(OWNER)["used_runs"] == 1
