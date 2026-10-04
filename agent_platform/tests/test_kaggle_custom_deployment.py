"""Focused acceptance for one owner-declared custom CPU attempt through the real adapter.

The provider client here is a local fixture: it records the exact request the adapter
would send and returns a fixed acknowledged version. No network, no vendor SDK and no
real credential are used, and the account fixture is an obviously fake KGAT value.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
from agent_platform.tests import test_kaggle_custom_policy as policy

ACCOUNT = policy.ACCOUNT
USERNAME = policy.USERNAME
TOKEN = policy.TOKEN
RUN_ID = policy.RUN_ID
SECOND_RUN_ID = "run_" + "b" * 32
PROVEN_PYTHON = policy.PROVEN_PYTHON


class FixtureKaggleApi:
    """A local stand-in for the pinned provider client: records, never transmits."""

    def __init__(self, username, token):
        self.username = username
        self.token = token
        self.requests = []
        self.closed = False
        created.append(self)

    def identity(self):
        return {"active": True, "username": self.username}

    def save_kernel(self, request):  # exactly the one mutating provider request
        self.requests.append(request)
        return {"ref": request["slug"], "version_number": 1,
                "kernel_id": 136982660, "session_id": 355058895}

    def close(self):
        self.closed = True


created: list[FixtureKaggleApi] = []


def environment(tmp_path: Path, gate) -> KaggleNotebookEnv:
    created.clear()
    return KaggleNotebookEnv(
        tmp_path / "packages",
        lambda ref: ({"account_ref": ACCOUNT, "provider": "kaggle", "username": USERNAME,
                      "identity_verified": True} if ref == ACCOUNT else None),
        lambda ref: gate.credential(ref, USERNAME),
        client_factory=FixtureKaggleApi, launch_gate=gate)


def enabled_gate(tmp_path: Path, **policy_kwargs):
    gate = policy.gate_for(tmp_path)
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], enable=True,
                          launch_authorized=True, **policy_kwargs)
    return gate


def notebook_config(text: str) -> dict:
    """Read back the pinned configuration the generated CONFIG cell embeds."""
    source = "".join(json.loads(text)["cells"][0]["source"])
    line = next(item for item in source.splitlines() if item.startswith("_CONFIG = json.loads("))
    return json.loads(ast.literal_eval(line[len("_CONFIG = json.loads("):].rsplit(")", 1)[0]))


class OwnerCancelled(BaseException):
    """Stands in for an owner cancellation at the final durable guard."""


def test_custom_attempt_needs_the_enabled_policy_before_any_provider_client(tmp_path):
    gate = policy.gate_for(tmp_path)
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract)
    env = environment(tmp_path, gate)
    assert env.remote_launch_enabled is False
    pinned = {"account_ref": ACCOUNT, "account_username": USERNAME}
    with pytest.raises(RuntimeError, match="custom Kaggle workload policy first"):
        env.prepare(str(bundle), RUN_ID, digest, pinned)
    assert list(env.package_root.iterdir()) == [] and created == []
    # A saved but disabled allowance is still not a permission.
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"])
    with pytest.raises(RuntimeError, match="not enabled and launch-authorized"):
        env.prepare(str(bundle), RUN_ID, digest, pinned)
    assert list(env.package_root.iterdir()) == [] and created == []
    # An enabled allowance, on another account's identity, authorizes nothing.
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], enable=True,
                          launch_authorized=True)
    with pytest.raises(RuntimeError, match="verify its exact token identity"):
        env.prepare(str(bundle), RUN_ID, digest, {"account_ref": ACCOUNT, "account_username": "otheruser"})
    assert list(env.package_root.iterdir()) == [] and created == []
    # The enabled document authorizes this exact attempt and is pinned into the intent.
    handle = env.prepare(str(bundle), RUN_ID, digest, pinned)
    intent = json.loads(handle)
    assert intent["custom_policy_sha256"] == gate.custom_status()["policy_sha256"]
    assert intent["account_ref"] == ACCOUNT and intent["username"] == USERNAME
    assert TOKEN not in handle and "token" not in json.dumps(intent).lower()
    assert created == [] and gate._used_in(gate.custom_reservations, ACCOUNT) == 0
    assert (Path(intent["package_path"]).parent / "intent.json").is_file()


def test_custom_submission_refuses_after_policy_edit_and_records_one_private_cpu_attempt(tmp_path):
    gate = enabled_gate(tmp_path)
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract)
    env = environment(tmp_path, gate)
    pinned = {"account_ref": ACCOUNT, "account_username": USERNAME}
    handle = env.prepare(str(bundle), RUN_ID, digest, pinned)
    approved = json.loads(handle)["custom_policy_sha256"]
    # The owner edits the allowance after approval: the approved attempt refuses
    # before the one mutating request instead of being retargeted.
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements", "project.other"],
                          enable=True, launch_authorized=True)
    assert gate.custom_status()["policy_sha256"] != approved
    with pytest.raises(RuntimeError, match="exact document this attempt was approved under"):
        env.submit(handle)
    assert created[-1].requests == [] and created[-1].closed is True
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0
    # Restoring the approved document lets the same attempt proceed exactly once.
    gate.configure_custom(ACCOUNT, USERNAME, allowed_recipes=["project.measurements"], enable=True,
                          launch_authorized=True)
    assert gate.custom_status()["policy_sha256"] == approved
    receipt = env.submit(handle)
    assert receipt.run_id == RUN_ID and len(created[-1].requests) == 1
    request = created[-1].requests[0]
    assert created[-1].token == TOKEN and created[-1].username == USERNAME
    assert request["slug"] == f"{USERNAME}/ailab-{RUN_ID[4:]}"
    assert request["is_private"] is True and request["kernel_type"] == "notebook"
    assert request["enable_internet"] is False
    assert request["enable_gpu"] is False and request["enable_tpu"] is False
    assert request["session_timeout_seconds"] == gate.custom_status()["max_runtime_seconds"]
    assert request["kernel_execution_type"] == "SAVE_AND_RUN_ALL"
    assert request["dataset_data_sources"] == [] and request["competition_data_sources"] == []
    assert request["kernel_data_sources"] == [] and request["model_data_sources"] == []
    # The one reservation is the only thing this attempt consumed.
    reservations = sorted(gate.custom_reservations.glob("*.json"))
    assert len(reservations) == 1
    record = json.loads(reservations[0].read_text(encoding="utf-8"))
    assert record["kind"] == "custom" and record["policy_version"] == 1
    assert record["account_ref"] == ACCOUNT and record["username"] == USERNAME
    assert record["run_id"] == RUN_ID and record["policy_sha256"] == approved
    assert record["recipe"] == contract["recipe"] and record["manifest_sha256"] == digest
    assert record["source_sha256"] == hashlib.sha256(policy.SOURCE).hexdigest()
    # The record carries the manifest's data-identity pin, and that pin still covers
    # the exact bytes of the one input file the deployment ships.
    manifest = policy.load_verified(bundle, digest)
    assert record["data_sha256"] == manifest["data_sha256"]
    assert manifest["inputs"]["files"][0]["sha256"] == hashlib.sha256(
        (gate.project_root / policy.DATA).read_bytes()).hexdigest()
    assert record["kernel_slug"] == f"{USERNAME}/ailab-{RUN_ID[4:]}"
    assert gate._used(ACCOUNT) == 0 and not gate.reservations.exists()
    # A recorded attempt is never saved twice, even when submit is repeated.
    env.submit(handle)
    assert len(created[-1].requests) == 1
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 1


def test_a_gpu_allowance_asks_the_provider_and_still_refuses_a_cpu_machine(tmp_path):
    """The only truthful GPU claim: policy, frozen pin and the request all say cuda."""
    from agent_platform.execution.runner import _verified_environment
    gate = enabled_gate(tmp_path, accelerator="GPU")
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract,
                                          device="cuda")
    env = environment(tmp_path, gate)
    handle = env.prepare(str(bundle), RUN_ID, digest, {"account_ref": ACCOUNT, "account_username": USERNAME})
    env.submit(handle)
    request = created[-1].requests[0]
    assert request["enable_gpu"] is True and request["enable_tpu"] is False
    assert request["is_private"] is True and request["enable_internet"] is False
    manifest = policy.load_verified(bundle, digest)
    assert manifest["resource_limits"]["device"] == "cuda"
    assert gate.custom_status()["accelerator"] == "GPU"
    # This machine has no CUDA device: the pinned bundle is refused before preflight and
    # before main, so no CPU run is ever stamped as a GPU one.
    with pytest.raises(RuntimeError, match="CUDA device"):
        _verified_environment(manifest)


def test_custom_notebook_is_four_protected_cells_over_the_pinned_csv_archive(tmp_path):
    gate = enabled_gate(tmp_path)
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract)
    env = environment(tmp_path, gate)
    handle = env.prepare(str(bundle), RUN_ID, digest,
                         {"account_ref": ACCOUNT, "account_username": USERNAME})
    env.submit(handle)
    request = created[-1].requests[0]
    notebook = json.loads(request["text"])
    assert len(notebook["cells"]) == 4
    assert [cell["metadata"]["tags"] for cell in notebook["cells"]] == [
        ["protected", name] for name in ("config", "install", "run", "result")]
    assert notebook["metadata"]["ailab_manifest_sha256"] == digest
    assert all("KGAT_" not in "".join(cell["source"]) for cell in notebook["cells"])
    assert all("token" not in "".join(cell["source"]).lower() for cell in notebook["cells"])
    # The embedded archive is the digest-verified deployment, carrying the owner
    # declaration, the pinned CSV and the protected harness.
    config = notebook_config(request["text"])
    assert config["manifest_sha256"] == digest and config["run_id"] == RUN_ID
    assert config["target_python"] == PROVEN_PYTHON and config["archive_sha256"] == hashlib.sha256(
        __import__("base64").b64decode(config["archive_base64"])).hexdigest()
    assert notebook["metadata"]["ailab_archive_sha256"] == config["archive_sha256"]
    with zipfile.ZipFile(io.BytesIO(__import__("base64").b64decode(config["archive_base64"]))) as archive:
        names = set(archive.namelist())
        assert {"manifest.json", "workload.py", "run_bundle.py", "input/measurements.csv"}.issubset(names)
        assert all(not name.startswith("/") and ".." not in Path(name).parts for name in names)
        remote_manifest = json.loads(archive.read("manifest.json"))
        assert remote_manifest["module_contract"] == contract
        assert remote_manifest["module_contract_sha256"] == contract["contract_sha256"]
        assert remote_manifest["inputs"]["files"][0]["source_path"] == policy.DATA
        assert archive.read("input/measurements.csv") == (gate.project_root / policy.DATA).read_bytes()
        assert not any(any(token in name.casefold() for token in ("token", "cookie", "accounts.json"))
                       for name in names)


def test_custom_archive_runs_the_pinned_csv_through_the_protected_cells(tmp_path):
    gate = enabled_gate(tmp_path)
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract)
    env = environment(tmp_path, gate)
    handle = env.prepare(str(bundle), RUN_ID, digest,
                         {"account_ref": ACCOUNT, "account_username": USERNAME})
    env.submit(handle)
    notebook = json.loads(created[-1].requests[0]["text"])
    # Run the generated cells from an extracted deployment copy, exactly as the
    # remote machine does, with the repository only reachable as the pinned harness.
    namespace: dict = {}
    remote = tmp_path / "remote-workspace"
    for cell in notebook["cells"]:
        code = "".join(cell["source"]).replace("/kaggle/working/ailab_bundle",
                                              str(remote).replace("\\", "/"))
        exec(compile(code, f"<protected-{cell['id']}>", "exec"), namespace)
    result = namespace["RESULT"]
    assert result["terminal_outcome"] == "SUCCEEDED" and result["run_id"] == RUN_ID
    assert result["measurements"] == {}
    assert result["payload"] == {"rows": 6, "synthetic": True, "column": "value", "transform": "sum"}
    assert (remote / "output" / "processed.csv").read_text(encoding="utf-8").startswith("value\n")
    assert len((remote / "output" / "processed.csv").read_text(encoding="utf-8").split()) == 7
    assert json.loads((remote / "output" / "summary.json").read_text(encoding="utf-8")) == {
        "rows": 6, "total": 76.0}
    preflight = json.loads((remote / "output" / "preflight.json").read_text(encoding="utf-8"))
    assert preflight["schema_version"] == 1 and preflight["status"] == "PASSED"
    # The declared preflight scope is the pinned one, and the module's own bounded
    # check ran against the same pinned input.
    assert preflight["scope"] == contract["preflight"]["scope"]
    assert preflight["measurements"] == {"passed": True, "scope": {"rows_checked": 3}}
    assert result["preflight"] == "PASSED"
    assert (remote / "output" / "completion.json").is_file()
    # The extracted copy still verifies against the immutable manifest it carried.
    assert hashlib.sha256((remote / "manifest.json").read_bytes()).hexdigest() == digest


def test_custom_final_guard_releases_only_this_attempts_reservation(tmp_path):
    gate = enabled_gate(tmp_path)
    contract = policy.custom_contract(gate.project_root)
    bundle, digest = policy.custom_bundle(gate.project_root, tmp_path / "artifacts", contract=contract,
                                          run_id=SECOND_RUN_ID)
    env = environment(tmp_path, gate)
    handle = env.prepare(str(bundle), SECOND_RUN_ID, digest,
                         {"account_ref": ACCOUNT, "account_username": USERNAME})

    def refuse():
        raise OwnerCancelled("owner cancelled at the final local guard")

    with pytest.raises(OwnerCancelled):
        env.submit(handle, before_submit=refuse)
    assert gate._used_in(gate.custom_reservations, ACCOUNT) == 0
    assert created[-1].requests == [] and created[-1].closed is True
