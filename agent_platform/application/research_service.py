"""Durable request admission and isolated, policy-gated research coordination."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from agent_platform.domain.text_safety import SECRET_TEXT as _SECRET_TEXT
from agent_platform.ports.agent_runtime import AgentRuntime, RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress, RuntimeRequest
from agent_platform.ports.research_outputs import (EDITABLE_WORKLOAD_RUNNER_REFERENCE, TRAINING_WORKLOAD_RUNNER_REFERENCE,
    ResearchOutputValidationError, module_contract_findings, module_contract_sha256, normalize_module_contract,
    parse_research_output, proposal_helper_names, research_role_instruction,
    validate_editable_workload_files)
from agent_platform.ports.research_proposals import ResearchProposalInputs, canonical_proposal_diff
from agent_platform.ports.member_jobs import MEMBER_LOCAL_PROFILE, MEMBER_WORKER_ENABLE, MEMBER_WORKER_HINT
from agent_platform.ports.errors import PermissionDeniedError

_ID=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_TASKS={"TRAINING","EDA","Processing","Testing","Other"}
# Who may approve a saved proposal, pinned into its frozen execution spec. The author always may;
# an owner override is only reachable from the approval route, which already proves workspace
# ownership and the shared machine credential before it asks for the spec, and it never rewrites
# the recorded author of the request.
_APPROVAL_SCOPES=("author","owner")


def _approval_scope(request, actor_id, *, authorized_owner):
    """The frozen approval role of this actor for this request, or a refusal."""
    if request.get("created_by") == actor_id:
        return "author"
    if authorized_owner:
        return "owner"
    raise PermissionDeniedError(
        "Only the request's author or an authorized workspace and machine owner may approve its saved proposal")


_REMOTE_ACCELERATORS = {"CPU": "cpu", "GPU": "cuda"}
_REMOTE_TARGET_KEYS = ("accelerator", "account_ref", "account_username", "device", "max_output_bytes",
                       "policy_sha256", "provider", "python", "timeout_seconds")


def _remote_target(value):
    """One approved remote activation, validated exactly, or a refusal.

    The policy decides these values; nothing here widens them. The device the runner understands is
    mapped from the accelerator the policy declared -- CPU to cpu, GPU to cuda -- instead of being
    guessed from its spelling, an accelerator this coordinator cannot run on is refused, and the
    policy digest is part of the pin so an edited allowance is visible rather than adopted.
    """
    if not isinstance(value, dict):
        raise ValueError("An approved remote activation must carry exactly its declared fields")
    keys = tuple(sorted(value))
    if keys not in (_REMOTE_TARGET_KEYS, tuple(key for key in _REMOTE_TARGET_KEYS if key != "device")):
        raise ValueError("An approved remote activation must carry exactly its declared fields")
    text = {key: value[key] for key in ("account_ref", "account_username", "policy_sha256", "provider", "python")}
    if any(not isinstance(item, str) or not item.strip() or len(item) > 128 for item in text.values()):
        raise ValueError("An approved remote activation carries an invalid identity or runtime field")
    if text["provider"] != "kaggle":
        raise ValueError("Only the declared private Kaggle runtime can be an approved remote activation")
    digest = text["policy_sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("An approved remote activation must pin the policy digest it was approved against")
    accelerator = value["accelerator"]
    if not isinstance(accelerator, str) or accelerator not in _REMOTE_ACCELERATORS:
        raise ValueError("The allowance declares an accelerator this coordinator cannot run on")
    device = _REMOTE_ACCELERATORS[accelerator]
    if "device" in value and value["device"] != device:
        raise ValueError("An approved remote activation declares a device its accelerator cannot use")
    bounds = {key: value[key] for key in ("max_output_bytes", "timeout_seconds")}
    if any(type(item) is not int or item <= 0 for item in bounds.values()):
        raise ValueError("An approved remote activation must declare positive runtime and output bounds")
    return {**value, "device": device}
# An approved Training proposal reuses the existing built-in synthetic CPU recipe
# and the existing pinned evaluation contract; it declares no new recipe,
# provider, dependency or dataset.
_TRAINING_RECIPE="training.linear_synthetic"
_TRAINING_EVALUATION_KEYS=("schema","version","metric","direction","dataset","split","scope","seed","synthetic_data_policy")
_TRAINING_CONFIG_KEYS={"steps","seed","learning_rate","step_delay_seconds"}
# Only these data keys can bind a real local dataset file or an ETC-style output
# contract; the admission-required synthetic identity name/hash stays allowed
# because it can never supply dataset bytes.
_TRAINING_DATA_REJECT_KEYS=("path","expected_outputs")
# Opt-in structural checkpoint validation required by the Training proposal
# result schema; the manifest pins it and execution/runner.py enforces it.
# Must match agent_platform.execution.bundle.CHECKPOINT_VALIDATION_STRUCTURED.
_TRAINING_CHECKPOINT_VALIDATION="structured-record-v1"

def _contract_text(value:Any)->bool:
    """A declared text contract field: a string with real (non-whitespace) content."""
    return isinstance(value,str) and bool(value.strip())

_CREDENTIAL_URL=re.compile(r"(?i)\b(?:https?|ftp)://[^\s\"'<>]+")
_SENSITIVE_URL_PARAMETER={"key","apikey","token","accesstoken","refreshtoken","password","secret","credential","authorization","cookie"}
_SENSITIVE_FIELD_NAMES={"token","accesstoken","refreshtoken","password","secret","credential","credentials","cookie","cookies","apikey","authorization","authheader","authcookie"}


def _has_sensitive_field(value):
    if isinstance(value,dict):
        for key,item in value.items():
            normalized=re.sub(r"[^a-z0-9]","",str(key).casefold())
            if normalized in _SENSITIVE_FIELD_NAMES or normalized.endswith(("token","password","secret","credential","credentials","cookie","cookies","apikey","authorization")):
                return True
            if _has_sensitive_field(item):return True
        return False
    if isinstance(value,list):return any(_has_sensitive_field(item) for item in value)
    if isinstance(value,str):
        if _SECRET_TEXT.search(value):return True
        for match in _CREDENTIAL_URL.finditer(value):
            parsed=urlsplit(match.group(0))
            if parsed.username or parsed.password:return True
            if any(re.sub(r"[^a-z0-9]","",name.casefold()) in _SENSITIVE_URL_PARAMETER
                   for name,_ in parse_qsl(parsed.query,keep_blank_values=True)):
                return True
    return False


class ResearchService:
    def __init__(self, workspace_id: str, workbench, artifact_root: Path, runtime: AgentRuntime | None = None,
                 *, authorized_profile: str | None = None, max_minutes_cap: int | None = None, max_repair_cap: int = 3,
                 proposal_inputs: ResearchProposalInputs | None = None):
        self.workspace_id=workspace_id
        self.workbench=workbench
        self.artifact_root=Path(artifact_root).resolve()
        self.runtime=runtime
        self.authorized_profile=authorized_profile
        self.max_minutes_cap=max_minutes_cap
        self.max_repair_cap=max_repair_cap
        self.proposal_inputs=proposal_inputs

    def build_processing_execution_spec(self, request_id: str, actor_id: str, experiment, *,
                                        authorized_owner: bool = False) -> dict[str, Any]:
        """Validate an explicit owner approval and return a pinned local ETC run spec."""
        return self._processing_execution_spec(
            request_id, actor_id, experiment.id, experiment.workspace_id, experiment.config,
            authorized_owner=authorized_owner,
        )

    def validate_processing_execution_spec(self, spec: dict[str, Any], *, actor_id: str,
                                           experiment_id: str, workspace_id: str,
                                           experiment_snapshot: dict[str, Any]) -> None:
        """Revalidate persisted proposal, pins and source before queued bundle creation."""
        proposal = spec.get("research_proposal") if isinstance(spec, dict) else None
        if not isinstance(proposal, dict) or not isinstance(proposal.get("request_id"), str):
            raise ValueError("Queued research proposal provenance is missing")
        scope = proposal.get("approval_scope")
        if scope not in _APPROVAL_SCOPES:
            raise ValueError("Queued research proposal approval scope is missing or unknown")
        rebuilt = self._processing_execution_spec(
            proposal["request_id"], actor_id, experiment_id, workspace_id,
            experiment_snapshot.get("config"), authorized_owner=(scope == "owner"),
        )
        rebuilt = self.apply_remote_target(rebuilt, proposal.get("remote_target"))
        if rebuilt != spec:
            raise ValueError("Queued proposal or pinned scope changed after owner approval")

    def build_proposal_execution_spec(self, request_id: str, actor_id: str, experiment, *,
                                      authorized_owner: bool = False) -> dict[str, Any]:
        """Validate an explicit owner approval and return the pinned local spec for the request's task."""
        request = self.workbench.get_request(self.workspace_id, request_id)
        if request.get("task_kind") == "TRAINING":
            return self._training_execution_spec(
                request_id, actor_id, experiment.id, experiment.workspace_id, experiment.config,
                authorized_owner=authorized_owner,
            )
        return self.build_processing_execution_spec(
            request_id, actor_id, experiment, authorized_owner=authorized_owner,
        )

    def validate_proposal_execution_spec(self, spec: dict[str, Any], *, actor_id: str,
                                         experiment_id: str, workspace_id: str,
                                         experiment_snapshot: dict[str, Any]) -> None:
        """Revalidate the persisted proposal, pins and source before queued bundle creation."""
        proposal = spec.get("research_proposal") if isinstance(spec, dict) else None
        if not isinstance(proposal, dict) or not isinstance(proposal.get("request_id"), str):
            raise ValueError("Queued research proposal provenance is missing")
        scope = proposal.get("approval_scope")
        if scope not in _APPROVAL_SCOPES:
            raise ValueError("Queued research proposal approval scope is missing or unknown")
        if spec.get("notebook_type") == "TRAINING":
            rebuilt = self._training_execution_spec(
                proposal["request_id"], actor_id, experiment_id, workspace_id,
                experiment_snapshot.get("config"), authorized_owner=(scope == "owner"),
            )
            rebuilt = self.apply_remote_target(rebuilt, proposal.get("remote_target"))
            if rebuilt != spec:
                raise ValueError("Queued proposal or pinned scope changed after owner approval")
            return
        self.validate_processing_execution_spec(
            spec, actor_id=actor_id, experiment_id=experiment_id, workspace_id=workspace_id,
            experiment_snapshot=experiment_snapshot,
        )

    def _processing_execution_spec(self, request_id: str, actor_id: str, experiment_id: str,
                                   workspace_id: str, experiment_config: Any, *,
                                   authorized_owner: bool = False) -> dict[str, Any]:
        if self.proposal_inputs is None:
            raise ValueError("Research proposal execution is unavailable")
        if workspace_id != self.workspace_id or not isinstance(experiment_config, dict):
            raise ValueError("Research proposal workspace or baseline snapshot is invalid")
        request = self.workbench.get_request(self.workspace_id, request_id)
        approval_scope = _approval_scope(request, actor_id, authorized_owner=authorized_owner)
        if (request.get("status") != "SUCCEEDED" or request.get("task_kind") != "Processing"
                or request.get("autonomy") != "propose_only" or request.get("baseline_id") != experiment_id
                or request.get("evaluation") is not None or request.get("metrics_allowed") is not False):
            raise ValueError("Only a completed propose-only Processing request with no score contract can be launched")
        data_spec = request.get("data_spec")
        if (not isinstance(data_spec, dict) or data_spec.get("notebook_type") != "ETC"
                or data_spec.get("official_score") is not False):
            raise ValueError("Processing proposal is missing its ETC and no-official-score pins")
        digest = data_spec.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Processing proposal is missing its pinned dataset hash")
        dataset_id = data_spec.get("dataset_id")
        if dataset_id not in {digest, "sha256:" + digest}:
            raise ValueError("Processing proposal dataset identity does not match its hash pin")
        expected_outputs = data_spec.get("expected_outputs")
        if (not isinstance(expected_outputs, list)
                or not {"output/processed.csv", "output/report.json"}.issubset(set(expected_outputs))):
            raise ValueError("Processing proposal is missing its pinned output contract")
        current = self.workbench.config()
        current_data = current.get("data")
        if not isinstance(current_data, dict) or not isinstance(current_data.get("path"), str):
            raise ValueError("Workspace has no pinned local dataset path")
        if current.get("evaluation") not in ({}, None):
            raise ValueError("Processing proposal cannot run with an evaluation score contract")
        data_bytes = self.proposal_inputs.read_dataset(current_data["path"])
        if hashlib.sha256(data_bytes).hexdigest() != digest:
            raise ValueError("Workspace dataset bytes differ from the approved Processing data pin")
        current_version = current_data.get("version")
        if current_version not in {digest, "sha256:" + digest, data_spec.get("version")}:
            raise ValueError("Workspace dataset version differs from the approved Processing data pin")
        if request.get("context_sha256") != self._processing_context_hash(request):
            raise ValueError("Research request context pins are inconsistent")
        report = request.get("report")
        evidence = report.get("evidence") if isinstance(report, dict) else None
        if (not isinstance(evidence, dict) or evidence.get("code_check") != "passed"
                or evidence.get("source_validation") != "static_syntax_and_ast_only"
                or evidence.get("source_executed") is not False
                or evidence.get("runtime_verified") is not False
                or evidence.get("measured_run_id") is not None
                or evidence.get("metrics_available") is not False
                or report.get("comparability") != "UNVERIFIED"):
            raise ValueError("Saved proposal report is not an unexecuted Processing proposal")
        if report.get("official_score") not in (None, False):
            raise ValueError("Processing proposal report cannot claim an official score")
        contract=request.get("module_contract") if isinstance(request.get("module_contract"),dict) else None
        if contract is not None:
            self._assert_custom_contract_current(request,contract,current,"Processing")
            drifted=self._custom_scope_drift(current_data,data_spec,current.get("evaluation"),request.get("evaluation"))
            if drifted:
                raise ValueError("Owner-declared Processing scope changed after the proposal was pinned: "
                                 +", ".join(drifted[:5]))
        declared_files=list(contract["editable_files"]) if contract is not None else ["workload.py"]
        if sorted(request.get("files") or []) != sorted(declared_files):
            raise ValueError("Processing proposal must contain exactly its declared editable files")
        if contract is None:
            files = self.proposal_inputs.read_proposal(request_id)
            declared = {"workload.py": files.source}
        else:
            helper_paths=tuple(proposal_helper_names(contract))
            files=(self.proposal_inputs.read_proposal(request_id, helper_paths=helper_paths)
                   if helper_paths else self.proposal_inputs.read_proposal(request_id))
            declared = {"workload.py": files.source}
            declared.update(files.helpers)
            if set(declared) != set(contract["editable_files"]):
                raise ValueError("Saved proposal files do not match the declared editable files")
            if any(len(content) > contract["max_file_bytes"] for content in declared.values()):
                raise ValueError("Saved proposal file exceeds its declared per-file byte cap")
            if sum(len(content) for content in declared.values()) > contract["max_total_bytes"]:
                raise ValueError("Saved proposal files exceed their declared total byte cap")
        if hashlib.sha256(files.diff).hexdigest() != report.get("diff_sha256"):
            raise ValueError("Saved proposal diff changed after validation")
        if files.diff != canonical_proposal_diff(declared):
            raise ValueError("Saved proposal diff is not the canonical source snapshot")
        if (hashlib.sha256(files.diff).hexdigest() != report.get("diff_sha256")
                or report.get("diff_sha256") != request.get("diff_sha256")):
            raise ValueError("Saved proposal diff hash does not match the request record")
        try:
            validate_editable_workload_files(declared, contract)
            for relative, content in declared.items():
                compile(content, relative, "exec")
        except (ResearchOutputValidationError, SyntaxError, UnicodeDecodeError) as exc:
            raise ValueError("Saved proposal source no longer passes the bounded static workload checks") from exc
        source_digest = hashlib.sha256(files.source).hexdigest()
        run_config = experiment_config.get("run_config", {})
        if not isinstance(run_config, dict):
            raise ValueError("Baseline run configuration is invalid")
        config_bytes = json.dumps(run_config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        result_schema = contract["result_schema"] if contract is not None else {
            "kind": "etc-task-output", "task_subtype": "Processing",
            "required_artifact_kinds": ["dataset", "summary", "report"],
            "required_payload_fields": ["rows", "synthetic"],
            "required_payload_types": {"rows": "integer", "synthetic": "boolean"},
            "metrics_allowed": False,
        }
        custom_spec = {} if contract is None else {
            "module_contract": contract, "module_contract_sha256": contract["contract_sha256"],
        }
        return {
            "recipe": contract["recipe"] if contract is not None else "etc.processing_csv",
            "source_path": f"research-proposals/{request_id}/workload.py",
            "source_sha256": source_digest,
            "source_files": [],
            "source_hashes": ({} if contract is None else {
                name: hashlib.sha256(content).hexdigest()
                for name, content in declared.items() if name != "workload.py"}),
            "dependencies": ([] if contract is None else
                             [dict(item) for item in contract["dependencies"]]),
            "workspace_id": self.workspace_id, "experiment_id": experiment_id,
            "notebook_type": "ETC", "task_subtype": "Processing",
            "config": (run_config if contract is None else {**run_config, **contract["run_config"]}),
            "evaluation": {}, "baseline": current.get("baseline", {}),
            "data_spec": data_spec, "data_path": current_data["path"], "data_path_sha256": digest,
            "result_schema": result_schema, "preflight": True,
            "timeout_seconds": 60, "max_output_bytes": 262_144,
            "target_runtime": None,
            "baseline_experiment_config_sha256": hashlib.sha256(
                json.dumps(experiment_config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
            "research_proposal": {
                "request_id": request_id, "approved_by": actor_id, "approval_scope": approval_scope,
                "context_sha256": request["context_sha256"],
                "diff_sha256": report["diff_sha256"], "source_sha256": source_digest,
                "data_sha256": digest,
            },
            **custom_spec,
        }

    @staticmethod
    def _processing_context_hash(request: dict[str, Any]) -> str:
        pin = {"baseline_id": request.get("baseline_id"), "data": request.get("data_spec"),
               "evaluation": None, "task_kind": "Processing", "mode": "processing_only",
               "autonomy": request.get("autonomy"), "budget": request.get("budget") or {}}
        if request.get("module_contract") is not None:
            pin["module_contract"] = request["module_contract"]
        return hashlib.sha256(json.dumps(pin, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    @staticmethod
    def apply_remote_target(spec: dict[str, Any], remote_target: Any) -> dict[str, Any]:
        """Pin one approved remote activation onto a built spec, or return it unchanged.

        The frozen source, data, evaluation and module-contract pins are never touched: only the
        runtime the attempt may use, the device it declared, and the bounds that come from the ready
        allowance. Every value is re-validated here, and the approval pins the result, so a queued
        attempt rebuilds exactly the same spec or is refused as changed.
        """
        if remote_target is None:
            return spec
        target = _remote_target(remote_target)
        timeout = int(spec.get("timeout_seconds") or 0) or target["timeout_seconds"]
        output = int(spec.get("max_output_bytes") or 0) or target["max_output_bytes"]
        return {**spec,
                "target_runtime": {"provider": target["provider"], "python": target["python"]},
                "device": target["device"],
                # The digest sits beside the device so a bundling or prepare helper can compare the
                # policy the attempt was approved against without walking into the frozen proposal.
                # This is the exact field name the bundling helper reads.
                "custom_policy_sha256": target["policy_sha256"],
                "timeout_seconds": min(timeout, target["timeout_seconds"]),
                "max_output_bytes": min(output, target["max_output_bytes"]),
                "account_ref": target["account_ref"], "account_username": target["account_username"],
                "research_proposal": {**spec["research_proposal"], "remote_target": target}}

    def _training_execution_spec(self, request_id: str, actor_id: str, experiment_id: str,
                                 workspace_id: str, experiment_config: Any, *,
                                 authorized_owner: bool = False) -> dict[str, Any]:
        """Validate an owner approval and return a pinned, explicitly synthetic local Training spec."""
        if self.proposal_inputs is None:
            raise ValueError("Research proposal execution is unavailable")
        if workspace_id != self.workspace_id or not isinstance(experiment_config, dict):
            raise ValueError("Research proposal workspace or baseline snapshot is invalid")
        request = self.workbench.get_request(self.workspace_id, request_id)
        approval_scope = _approval_scope(request, actor_id, authorized_owner=authorized_owner)
        evaluation = request.get("evaluation")
        if (request.get("status") != "SUCCEEDED" or request.get("task_kind") != "TRAINING"
                or request.get("autonomy") != "propose_only" or request.get("baseline_id") != experiment_id
                or request.get("metrics_allowed") is not True
                or not isinstance(evaluation, dict) or not evaluation):
            raise ValueError("Only a completed propose-only Training request with a pinned evaluation contract can be launched")
        contract=request.get("module_contract") if isinstance(request.get("module_contract"),dict) else None
        declared_files=list(contract["editable_files"]) if contract is not None else ["workload.py"]
        if sorted(request.get("files") or []) != sorted(declared_files):
            raise ValueError("Training proposal must contain exactly its declared editable files")
        data_spec = request.get("data_spec")
        if not isinstance(data_spec, dict):
            raise ValueError("Training proposal data scope is invalid")
        if data_spec.get("official_score") not in (None, False):
            raise ValueError("Training proposal cannot claim an official score")
        if data_spec.get("notebook_type") not in (None, "TRAINING"):
            raise ValueError("Training proposal data declaration must not declare another notebook type: " + repr(data_spec.get("notebook_type")))
        requested_pins = sorted(key for key in _TRAINING_DATA_REJECT_KEYS if data_spec.get(key) not in (None, "", [], {}))
        if requested_pins and contract is None:
            raise ValueError("Training proposal execution is explicitly synthetic and cannot pin a dataset path or expected outputs: " + ", ".join(requested_pins))
        if contract is not None and not (isinstance(data_spec.get("sha256"),str)
                and re.fullmatch(r"[a-f0-9]{64}",data_spec["sha256"])):
            raise ValueError("Custom Training proposal requires its own pinned dataset hash")
        if contract is None:
            if experiment_config.get("recipe") != _TRAINING_RECIPE:
                raise ValueError("Training proposal requires the pinned " + _TRAINING_RECIPE + " baseline recipe")
            if experiment_config.get("source_files") or experiment_config.get("source_hashes"):
                raise ValueError("Training proposal execution cannot pin additional source modules")
            if experiment_config.get("dependencies"):
                raise ValueError("Training proposal execution cannot pin dependency wheels")
        current = self.workbench.config()
        current_evaluation = current.get("evaluation")
        if not isinstance(current_evaluation, dict) or not current_evaluation:
            raise ValueError("Training proposal requires a pinned workspace evaluation contract")
        missing = [key for key in _TRAINING_EVALUATION_KEYS
                   if current_evaluation.get(key) is None or (key != "seed" and not _contract_text(current_evaluation.get(key)))]
        if missing:
            raise ValueError("Training evaluation schema is incomplete: " + ", ".join(missing))
        if current_evaluation["direction"] not in {"minimize", "maximize"}:
            raise ValueError("Training evaluation must declare a minimize/maximize direction")
        if type(current_evaluation.get("seed")) is not int or not 0 <= current_evaluation["seed"] <= 2_147_483_647:
            raise ValueError("Training evaluation seed must be a bounded integer")
        registered_metrics = current_evaluation.get("metrics")
        if registered_metrics is not None and (not isinstance(registered_metrics, list) or not registered_metrics
                or any(not _contract_text(name) for name in registered_metrics)
                or current_evaluation["metric"] not in registered_metrics):
            raise ValueError("Training evaluation metric list must be a non-empty list of strings containing its registered metric")
        if current_evaluation != evaluation:
            raise ValueError("Workspace evaluation contract changed after the Training proposal was pinned")
        current_data = current.get("data")
        if not isinstance(current_data, dict):
            raise ValueError("Workspace data scope is invalid")
        if current_data.get("notebook_type") not in (None, "TRAINING"):
            raise ValueError("Workspace data declaration must not declare another notebook type: " + repr(current_data.get("notebook_type")))
        current_pins = sorted(key for key in _TRAINING_DATA_REJECT_KEYS if current_data.get(key) not in (None, "", [], {}))
        if current_pins and contract is None:
            raise ValueError("Training proposal execution is explicitly synthetic; the workspace cannot pin a dataset path or expected outputs: " + ", ".join(current_pins))
        if contract is not None:
            if not isinstance(current_data.get("path"),str) or not current_data["path"]:
                raise ValueError("Custom Training proposal requires a pinned workspace dataset path")
            data_bytes = self.proposal_inputs.read_dataset(current_data["path"])
            if hashlib.sha256(data_bytes).hexdigest() != data_spec["sha256"]:
                raise ValueError("Workspace dataset bytes differ from the approved Training data pin")
            version = current_data.get("version")
            if version is not None and version not in {data_spec["sha256"], "sha256:" + data_spec["sha256"]}:
                raise ValueError("Custom Training proposal dataset version is not pinned")
            self._assert_custom_contract_current(request,contract,current,"TRAINING")
            drifted=self._custom_scope_drift(current_data,data_spec,current.get("evaluation"),
                                             request.get("evaluation"))
            if drifted:
                raise ValueError("Owner-declared Training scope changed after the proposal was pinned: "
                                 +", ".join(drifted[:5]))
        if contract is None and current_data != data_spec:
            raise ValueError("Workspace data scope changed after the Training proposal was pinned")
        if request.get("context_sha256") != self._training_context_hash(request):
            raise ValueError("Research request context pins are inconsistent")
        report = request.get("report")
        evidence = report.get("evidence") if isinstance(report, dict) else None
        if (not isinstance(evidence, dict) or evidence.get("code_check") != "passed"
                or evidence.get("source_validation") != "static_syntax_and_ast_only"
                or evidence.get("source_executed") is not False
                or evidence.get("runtime_verified") is not False
                or evidence.get("measured_run_id") is not None
                or evidence.get("metrics_available") is not False
                or report.get("comparability") != "UNVERIFIED"):
            raise ValueError("Saved proposal report is not an unexecuted Training proposal")
        if report.get("official_score") not in (None, False):
            raise ValueError("Training proposal report cannot claim an official score")
        if contract is None:
            files = self.proposal_inputs.read_proposal(request_id)
            declared = {"workload.py": files.source}
        else:
            helper_paths=tuple(proposal_helper_names(contract))
            files=(self.proposal_inputs.read_proposal(request_id, helper_paths=helper_paths)
                   if helper_paths else self.proposal_inputs.read_proposal(request_id))
            declared = {"workload.py": files.source}
            declared.update(files.helpers)
            if set(declared) != set(contract["editable_files"]):
                raise ValueError("Saved proposal files do not match the declared editable files")
            if any(len(content) > contract["max_file_bytes"] for content in declared.values()):
                raise ValueError("Saved proposal file exceeds its declared per-file byte cap")
            if sum(len(content) for content in declared.values()) > contract["max_total_bytes"]:
                raise ValueError("Saved proposal files exceed their declared total byte cap")
        if (hashlib.sha256(files.diff).hexdigest() != report.get("diff_sha256")
                or report.get("diff_sha256") != request.get("diff_sha256")):
            raise ValueError("Saved proposal diff hash does not match the request record")
        if files.diff != canonical_proposal_diff(declared):
            raise ValueError("Saved proposal diff is not the canonical source snapshot")
        try:
            validate_editable_workload_files(declared, contract)
            for relative, content in declared.items():
                compile(content, relative, "exec")
        except (ResearchOutputValidationError, SyntaxError, UnicodeDecodeError) as exc:
            raise ValueError("Saved proposal source no longer passes the bounded static workload checks") from exc
        run_config = experiment_config.get("run_config", {})
        if not isinstance(run_config, dict):
            raise ValueError("Baseline run configuration is invalid")
        if contract is None:
            unsupported = sorted(set(run_config) - _TRAINING_CONFIG_KEYS)
            if unsupported:
                raise ValueError("Baseline run configuration has unsupported Training options: " + ", ".join(unsupported))
            steps = run_config.get("steps", 40)
            seed = run_config.get("seed", current_evaluation["seed"])
            rate = run_config.get("learning_rate", 0.08)
            delay = run_config.get("step_delay_seconds", 0)
            if type(steps) is not int or not 1 <= steps <= 200:
                raise ValueError("Training steps must be an integer between 1 and 200 for this bounded local CPU checkpoint")
            if type(seed) is not int or not 0 <= seed <= 2_147_483_647:
                raise ValueError("Training seed must be a bounded integer")
            if type(rate) not in (int, float) or not math.isfinite(float(rate)) or not 0 < float(rate) <= 1:
                raise ValueError("Training learning_rate must be a finite number above 0 and at most 1")
            if type(delay) not in (int, float) or not math.isfinite(float(delay)) or not 0 <= float(delay) <= 0.5:
                raise ValueError("Training step_delay_seconds must be a number between 0 and 0.5")
        else:
            # The declared custom Training contract replaces the built-in synthetic
            # step configuration; the owner's run_config is part of the frozen digest.
            run_config = {**run_config, **contract["run_config"]}
        source_digest = hashlib.sha256(files.source).hexdigest()
        custom = contract is not None
        data_digest = data_spec["sha256"] if custom else None
        custom_schema = {} if not custom else {
            "kind": "registered-training-metric",
            "required_artifact_kinds": list(contract["result_schema"]["required_artifact_kinds"]),
            **({"checkpoint_validation": contract["result_schema"]["checkpoint_validation"]}
               if contract["result_schema"].get("checkpoint_validation") else {}),
        }
        return {
            "recipe": contract["recipe"] if custom else _TRAINING_RECIPE,
            "source_path": f"research-proposals/{request_id}/workload.py",
            "source_sha256": source_digest,
            "source_files": [],
            "source_hashes": ({} if not custom else {
                name: hashlib.sha256(content).hexdigest()
                for name, content in declared.items() if name != "workload.py"}),
            "dependencies": ([] if not custom else [dict(item) for item in contract["dependencies"]]),
            "workspace_id": self.workspace_id, "experiment_id": experiment_id,
            "notebook_type": "TRAINING", "task_subtype": "Training",
            "config": ({"steps": steps, "seed": seed, "learning_rate": float(rate),
                        "step_delay_seconds": float(delay)} if not custom else dict(run_config)),
            "evaluation": current_evaluation, "baseline": current.get("baseline", {}),
            "data_spec": data_spec,
            "data_path": (current_data["path"] if custom else None), "data_path_sha256": data_digest,
            "result_schema": ({"kind": "registered-training-metric", "metric": current_evaluation["metric"],
                               "version": current_evaluation["version"], "direction": current_evaluation["direction"],
                               "required_artifact_kinds": ["checkpoint", "report"],
                               "checkpoint_validation": _TRAINING_CHECKPOINT_VALIDATION} if not custom else
                              {**custom_schema, "metric": current_evaluation["metric"],
                               "version": current_evaluation["version"],
                               "direction": current_evaluation["direction"]}),
            "preflight": True, "timeout_seconds": 60, "max_output_bytes": 262_144,
            "target_runtime": None,
            "baseline_experiment_config_sha256": hashlib.sha256(
                json.dumps(experiment_config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
            "research_proposal": {
                "request_id": request_id, "approved_by": actor_id, "approval_scope": approval_scope,
                "context_sha256": request["context_sha256"],
                "diff_sha256": report["diff_sha256"], "source_sha256": source_digest,
                "data_sha256": data_digest,
            },
            **({} if not custom else {"module_contract": contract,
                                      "module_contract_sha256": contract["contract_sha256"]}),
        }

    @staticmethod
    def _training_context_hash(request: dict[str, Any]) -> str:
        pin = {"baseline_id": request.get("baseline_id"), "data": request.get("data_spec"),
               "evaluation": request.get("evaluation"), "task_kind": "TRAINING",
               "mode": "measured_evaluation", "autonomy": request.get("autonomy"),
               "budget": request.get("budget") or {}}
        if request.get("module_contract") is not None:
            pin["module_contract"] = request["module_contract"]
        return hashlib.sha256(json.dumps(pin, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def selects_authorized_runtime(self, agent_profile, runtime_kind):
        """True when a submission would launch the configured local agent CLI."""
        return agent_profile==self.authorized_profile and self.runtime is not None and runtime_kind=="cli"

    def _assert_custom_contract_current(self, request, contract, current, task_kind):
        """Refuse owner drift between the approved request and the live workspace.

        The saved contract is re-digested from its own bytes, the live baseline contract
        is re-validated and re-normalized, and the declared owner template is re-read
        through the same port. Any difference refuses the launch instead of silently
        re-pinning a changed owner intent.
        """
        digest=module_contract_sha256(contract)
        if digest!=contract.get("contract_sha256") or digest!=request.get("module_contract_sha256"):
            raise ValueError("Saved module contract digest no longer matches its own declared bytes")
        baseline=current.get("baseline") if isinstance(current.get("baseline"),dict) else {}
        if "module_contract" not in baseline:
            raise ValueError("Workspace baseline no longer declares the approved module contract")
        live_findings=module_contract_findings(baseline.get("module_contract"),task_kind=task_kind)
        if live_findings:
            raise ValueError("Workspace module contract is no longer valid: "+live_findings[0])
        live=normalize_module_contract(baseline["module_contract"],task_kind=task_kind)
        if module_contract_sha256(live)!=digest:
            raise ValueError("Workspace module contract changed after the proposal was approved")
        reader=getattr(self.proposal_inputs,"read_workload_module",None)
        if not callable(reader):
            raise ValueError("The configured proposal input port cannot read the declared owner template")
        try:
            template_bytes=reader(contract["template"]["path"])
        except (ValueError,OSError) as exc:
            raise ValueError("Declared owner template is not readable") from exc
        if hashlib.sha256(template_bytes).hexdigest()!=contract["template"]["sha256"]:
            raise ValueError("Declared owner template changed after the proposal was approved")

    @staticmethod
    def _custom_scope_drift(current_data, data_spec, current_evaluation, approved_evaluation):
        """Owner-declared scope keys that changed after approval, as refusal names.

        The whole declared snapshot is compared over the union of both sides, so a
        removed key, a newly added key, a ``null`` that became a value (or the reverse)
        and a changed type are all drift, exactly as the immutable JSON context pins
        distinguish them. Restoring the approved object verbatim is not drift.
        """
        drifted: list[str] = []
        absent = object()
        for key in sorted(set(current_data) | set(data_spec)):
            live, approved = current_data.get(key, absent), data_spec.get(key, absent)
            if live is absent or approved is absent or type(live) is not type(approved) or live != approved:
                drifted.append(str(key))
        live = current_evaluation if isinstance(current_evaluation, dict) else {}
        approved = approved_evaluation if isinstance(approved_evaluation, dict) else {}
        for key in sorted(set(live) | set(approved)):
            current_value = live.get(key, absent)
            approved_value = approved.get(key, absent)
            if (current_value is absent or approved_value is absent
                    or type(current_value) is not type(approved_value) or current_value != approved_value):
                drifted.append("evaluation." + str(key))
        return drifted

    def submit(self, actor_id: str, text: str, task_kind: str, agent_profile: str = "", *,
               runtime_kind: str = "", endpoint: str = "", credential_env: str = "",
               budget: dict[str, Any] | None = None, autonomy: str = "",
               baseline_id: str = "", data_spec: dict[str, Any] | None = None,
               evaluation: dict[str, Any] | None = None, idempotency_key: str | None = None,
               member_worker_connected: bool | None = None):
        """Admit one request. ``member_worker_connected`` is the caller's own live presence read for
        the member-local profile: when the member's connector is not running, the request parks in
        WAITING_USER before any stage job exists, instead of queuing work nothing would consume."""
        if not isinstance(text,str) or not text.strip() or len(text)>16000:raise ValueError("Request text is invalid")
        if _has_sensitive_field(text):raise ValueError("Remove credentials or private keys from the request text")
        if task_kind not in _TASKS:raise ValueError("Unsupported research task type")
        if any(not isinstance(item,str) for item in (actor_id,agent_profile,runtime_kind,endpoint,credential_env,autonomy,baseline_id)):
            raise ValueError("Research selection fields must be strings")
        if idempotency_key is not None and (not isinstance(idempotency_key,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}",idempotency_key)):
            raise ValueError("Research request idempotency key is invalid")
        if budget is not None and (not isinstance(budget,dict) or len(json.dumps(budget))>4000):raise ValueError("Budget policy is invalid")
        if budget and set(budget)-{"max_minutes","max_repair_attempts"}:
            raise ValueError("Budget policy contains unsupported fields")
        if budget and (type(budget.get("max_minutes")) is not int or not 1<=budget["max_minutes"]<=120):
            raise ValueError("Budget must specify max_minutes from 1 to 120")
        repairs=(budget or {}).get("max_repair_attempts",0)
        if type(repairs) is not int or not 0<=repairs<=3:raise ValueError("Repair policy must be bounded from 0 to 3 attempts")
        if self.max_minutes_cap is not None and budget and budget["max_minutes"]>self.max_minutes_cap:
            raise ValueError("Research request exceeds the owner-configured time budget cap")
        if repairs>self.max_repair_cap:raise ValueError("Research request exceeds the owner-configured repair cap")
        if autonomy and autonomy not in {"propose_only","bounded_repairs"}:
            raise ValueError("Autonomy must be propose_only or bounded_repairs")
        if runtime_kind=="api" and endpoint:
            parsed=urlsplit(endpoint)
            if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("Model endpoint must be an HTTPS URL without embedded credentials or query parameters")
        elif endpoint or credential_env:
            raise ValueError("An API endpoint or credential variable may only be set for an API runtime")
        config=self.workbench.config()
        baseline=baseline_id or config.get("baseline",{}).get("experiment_id","")
        data=data_spec or config.get("data",{})
        eval_spec=evaluation or config.get("evaluation",{})
        # One owner-declared custom module contract, selected deterministically from
        # the existing baseline JSON section. An absent key changes nothing; a
        # present but incomplete/invalid key selects custom mode and parks the
        # request in WAITING_USER before any agent runtime, bundle, run or job.
        baseline_section=config.get("baseline") if isinstance(config.get("baseline"),dict) else {}
        contract=None;contract_findings=[]
        if "module_contract" in baseline_section:
            contract_findings=module_contract_findings(baseline_section.get("module_contract"),task_kind=task_kind)
            if not contract_findings:
                contract=normalize_module_contract(baseline_section["module_contract"],task_kind=task_kind)
        if contract is not None:
            # The declared contract is only usable when the owner template bytes can be
            # read from the managed workloads tree of this checkout and match the pinned
            # digest. A port that cannot provide them parks the request instead of
            # falling back to any other concrete filesystem path.
            reader=getattr(self.proposal_inputs,"read_workload_module",None)
            template_bytes=None
            if not callable(reader):
                contract_findings=["baseline.module_contract.template is not readable: the configured proposal input port provides no read_workload_module"]
            else:
                try:
                    template_bytes=reader(contract["template"]["path"])
                except (ValueError,OSError) as exc:
                    contract_findings=["baseline.module_contract.template is not readable from the managed workloads tree: "+type(exc).__name__]
                if template_bytes is not None and hashlib.sha256(template_bytes).hexdigest()!=contract["template"]["sha256"]:
                    contract_findings=["baseline.module_contract.template.sha256 does not match the managed template bytes"]
            if contract_findings:
                contract=None
        for spec in (data,eval_spec):
            serialized=json.dumps(spec,allow_nan=False) if isinstance(spec,dict) else ""
            if not isinstance(spec,dict) or len(serialized)>100_000 or _has_sensitive_field(spec) or _SECRET_TEXT.search(serialized):
                raise ValueError("Pinned data/evaluation contract is invalid or too large")
        if agent_profile and not _ID.fullmatch(agent_profile):raise ValueError("Agent profile identifier is invalid")
        if baseline and not _ID.fullmatch(str(baseline)):raise ValueError("Baseline identifier is invalid")
        if runtime_kind=="api" and credential_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}",credential_env):
            raise ValueError("API credential environment variable name is invalid")
        if repairs and autonomy!="bounded_repairs":raise ValueError("Nonzero repair attempts require bounded_repairs autonomy")
        processing=task_kind=="Processing"
        pinned_dataset=(isinstance(data,dict) and bool(data.get("dataset_id") or data.get("name") or data.get("version"))
                        and isinstance(data.get("sha256"),str) and re.fullmatch(r"[a-fA-F0-9]{64}",data["sha256"]))
        pinned_evaluation=(isinstance(eval_spec,dict) and all(isinstance(eval_spec.get(key),str) and eval_spec[key]
                           for key in ("metric","direction","scope")))
        outputs=(data.get("expected_outputs") if isinstance(data,dict) else None)
        output_contract=(isinstance(outputs,list) and 1<=len(outputs)<=50 and all(isinstance(path,str) and path.strip() and len(path)<=240 for path in outputs))
        required={"agent_profile":bool(agent_profile),"runtime_kind":bool(runtime_kind),
                  "model_endpoint":bool(endpoint) if runtime_kind=="api" else True,
                  "credential_env_name":bool(credential_env) if runtime_kind=="api" else True,
                  "budget_and_autonomy":bool(budget) and bool(autonomy),
                  "baseline":bool(baseline),"dataset":pinned_dataset,
                  "evaluation":True if processing else pinned_evaluation,
                  "processing_output_contract":output_contract if processing else True}
        selected=self.selects_authorized_runtime(agent_profile,runtime_kind)
        if not selected:required["installed_cli_or_runtime_authorization"]=False
        missing=[name for name,ok in required.items() if not ok]
        if member_worker_connected is False and selected:
            # The member-local profile is spent on the member's own machine: with no connector
            # polling for this workspace there is nothing to run the stage, so the request parks
            # before any stage job, bundle or run exists.
            missing=missing+["member_worker_connected"]
        if contract_findings:
            # An owner contract that is incomplete, invalid or uncorroborated is a
            # missing owner action: it parks this request durably before the planner,
            # the bundle, the run or any job exists.
            missing=missing+list(contract_findings)
        mode="processing_only" if processing else "measured_evaluation"
        pin={"baseline_id":baseline,"data":data,"evaluation":None if processing else eval_spec,
             "task_kind":task_kind,"mode":mode,"autonomy":autonomy,"budget":budget or {}}
        if contract is not None:
            pin["module_contract"]=contract
        context_sha=hashlib.sha256(json.dumps(pin,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        details={"runtime_kind":runtime_kind,"model_endpoint":endpoint,"credential_env_name":credential_env,
                 "budget":budget or {},"autonomy":autonomy,"baseline_id":baseline,"data_spec":data,
                 "evaluation":None if processing else eval_spec,"metrics_allowed":not processing,
                 "context_sha256":context_sha,"missing_items":list(missing),
                 "module_contract":contract,
                 "module_contract_sha256":(contract or {}).get("contract_sha256"),
                 "comparability":"UNVERIFIED","report":None}
        stage_rows=[("validate_request","SUCCEEDED","Task contract validated"),
                    ("pin_context","SUCCEEDED",f"Baseline/data/evaluation scope pinned ({context_sha[:12]})"),
                    ("resolve_agent","WAITING_USER" if missing else "PENDING",
                     "Owner selections required: "+", ".join(missing) if missing else "Authorized runtime selected")]
        created=self.workbench.create_request(self.workspace_id,actor_id,text,task_kind,agent_profile,stage_rows,details=details,idempotency_key=idempotency_key)
        if created.get("_idempotent_replay"):
            return created
        if missing:
            if contract_findings:
                owner_action=("Owner must complete or remove baseline.module_contract in the workspace baseline JSON "
                              "before any agent run: "+"; ".join(contract_findings))
            elif agent_profile==MEMBER_LOCAL_PROFILE and ("member_worker_connected" in missing or self.runtime is None):
                # Either no connector is polling, or the owner has not enabled one at all: both end
                # in the same honest resubmit action, and neither promises an old stage will run.
                owner_action=MEMBER_WORKER_HINT if "member_worker_connected" in missing else MEMBER_WORKER_ENABLE
            elif agent_profile=="codex-local":
                owner_action=("Owner must opt in to the local Codex profile in .env.platform with AGENT_CODEX_CLI_ENABLED=true, AGENT_CODEX_MODEL=gpt-6-luna and AGENT_CODEX_REASONING_EFFORT=max, then restart the coordinator. "
                              "The local default cap is 5 minutes and 0 repairs; pin baseline/data/evaluation and resubmit explicitly.")
            else:
                owner_action=("Owner must configure and authorize a local agent CLI profile or API runtime; select the profile and model endpoint; set budget/autonomy; pin baseline, dataset and evaluation. For Processing, define expected outputs instead of a score.")
            return self.workbench.update_request_progress(self.workspace_id,created["id"],status="WAITING_USER",
                stage="resolve_agent",state="WAITING_USER",detail="Complete G2 selections: "+", ".join(missing),
                fields={"waiting_reason":"G2 policy, source and evaluation inputs are incomplete.",
                        "required_action":owner_action})
        return self.workbench.update_request_progress(self.workspace_id,created["id"],status="PENDING",
            stage="resolve_agent",state="SUCCEEDED",detail="G2 policy and context pins are complete",
            fields={"waiting_reason":"","required_action":"","missing_items":[]})

    def run_fixture_or_authorized(self, request_id: str, *, cancelled=lambda:False):
        """Run planner/coder/checker/analyst via injected runtime in request-owned storage."""
        req=self.workbench.get_request(self.workspace_id,request_id)
        if req["status"]!="PENDING" or self.runtime is None or req["agent_profile"]!=self.authorized_profile:
            return req
        if not self.workbench.claim_request(self.workspace_id,request_id):return self.workbench.get_request(self.workspace_id,request_id)
        root=(self.artifact_root/request_id).resolve()
        if root.parent!=self.artifact_root:raise ValueError("Request artifact path escaped the platform root")
        source=root/"source";source.mkdir(parents=True,exist_ok=False)
        spec={"text":req["text"],"task_kind":req["task_kind"],"context_sha256":req["context_sha256"],
              "baseline_id":req["baseline_id"],"data_spec":req["data_spec"],"evaluation":req["evaluation"]}
        deadline=time.monotonic()+int(req.get("budget",{}).get("max_minutes",5))*60
        try:
            plan=self._invoke(req,"planner",json.dumps(spec,sort_keys=True),source,cancelled,deadline)
            plan_obj=parse_research_output("planner",plan.text)
            if set(plan_obj)-{"objective","scope","change_summary"} or not isinstance(plan_obj.get("objective"),str) or not isinstance(plan_obj.get("scope"),str):
                raise ValueError("Agent plan must include objective and scope")
            if len(json.dumps(plan_obj))>8000 or _SECRET_TEXT.search(json.dumps(plan_obj)):
                raise ValueError("Agent plan is too large or contains a credential")
            self._record(req,"plan","SUCCEEDED","Validated structured plan",{"plan":plan_obj})
            repair_limit=req.get("budget",{}).get("max_repair_attempts",0) if req.get("autonomy")=="bounded_repairs" else 0
            check_error=""
            for attempt in range(repair_limit+1):
                code_prompt={"plan":plan_obj,"allowed_root":str(source),"attempt":attempt+1,
                             "repair_feedback":check_error,"files_to_return":"complete bounded proposed file set",
                             "pinned_context":{"baseline_id":req["baseline_id"],"data_spec":req["data_spec"],
                                 "evaluation":req["evaluation"],
                                 "expected_outputs":req["data_spec"].get("expected_outputs",[]),
                                 "notebook_type":"TRAINING" if req["task_kind"]=="TRAINING" else "ETC",
                                 "official_score":False},
                             "editable_workload":{"path":"workload.py",
                                 "entrypoints":["preflight(context)","run(context)"],
                                 "helper_python_modules":"source/*.py",
                                 "run_result":{"measurements":"empty for ETC; only registered values for TRAINING",
                                     "artifacts":"list of required output files under context['output_dir']"}}}
                contract=req.get("module_contract") if isinstance(req.get("module_contract"),dict) else None
                if contract is not None:
                    if self.proposal_inputs is None:
                        raise ValueError("Research proposal inputs are unavailable")
                    template_bytes=self.proposal_inputs.read_workload_module(contract["template"]["path"])
                    if hashlib.sha256(template_bytes).hexdigest()!=contract["template"]["sha256"]:
                        raise ValueError("Declared template bytes do not match the pinned owner contract")
                    code_prompt["editable_workload"]={"path":"workload.py",
                        "declared_files":list(contract["editable_files"]),
                        "entrypoints":["preflight(context)","run(context)"],
                        "template_source_utf8":template_bytes.decode("utf-8")}
                    code_prompt["module_contract"]={"recipe":contract["recipe"],
                        "task_kind":contract["task_kind"],
                        "editable_files":list(contract["editable_files"]),
                        "max_file_bytes":contract["max_file_bytes"],
                        "max_total_bytes":contract["max_total_bytes"],
                        "run_config":dict(contract["run_config"]),
                        "preflight":dict(contract["preflight"]),
                        "result_schema":dict(contract["result_schema"]),
                        "dependencies":[item["name"] for item in contract["dependencies"]],
                        "contract_sha256":contract["contract_sha256"]}
                if req["task_kind"]=="Processing":
                    code_prompt["runner_contract"]=EDITABLE_WORKLOAD_RUNNER_REFERENCE
                elif req["task_kind"]=="TRAINING":
                    code_prompt["runner_contract"]=TRAINING_WORKLOAD_RUNNER_REFERENCE
                code=self._invoke(req,"coder",json.dumps(code_prompt,sort_keys=True),source,cancelled,deadline)
                changes=self._files(code)
                for relative,content in changes.items():
                    if _SECRET_TEXT.search(content.decode("utf-8",errors="ignore")):
                        raise ValueError("Proposed code appears to contain a credential or private key")
                    target=(source/relative).resolve()
                    if source not in target.parents or target.is_symlink() or not target.parent.resolve().is_relative_to(source):raise ValueError("Agent diff contains an unsafe path")
                try:
                    validate_editable_workload_files(changes,contract)
                    for relative,content in changes.items():
                        compile(content,relative,"exec")
                except ResearchOutputValidationError as exc:
                    check_error=(f"Required workload validation failed ({exc.code}). Return a complete workload.py "
                                 "with preflight(context) and run(context), plus only optional Python helpers under source/.")
                    if attempt>=repair_limit:raise
                    continue
                except (SyntaxError,UnicodeDecodeError) as exc:
                    line=exc.lineno if isinstance(exc,SyntaxError) else 0
                    filename=Path(exc.filename or "workload.py").name if isinstance(exc,SyntaxError) else "workload.py"
                    check_error=f"Python syntax check failure in {filename}, line {line}: {exc.msg if isinstance(exc,SyntaxError) else 'invalid text encoding'}"
                    if attempt>=repair_limit:raise ValueError("Isolated Python syntax check failed") from exc
                    continue
                for relative,content in changes.items():
                    target=(source/relative).resolve()
                    target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
                break
            files=list(source.rglob("*.py"));size=sum(candidate.stat().st_size for candidate in files)
            if size>2_000_000:raise ValueError("Isolated proposed source exceeds the 2 MB limit")
            for candidate in files:
                if candidate.is_symlink() or source not in candidate.resolve().parents:
                    raise ValueError("Isolated code tree contains a symlink or escaped file")
            diff_files={candidate.relative_to(source).as_posix():candidate.read_bytes() for candidate in source.rglob("*.py")}
            patch="\n".join(f"FILE {name}\n"+data.decode("utf-8").replace("\r\n","\n").replace("\r","\n") for name,data in sorted(diff_files.items()))
            if not patch.strip():
                raise ResearchOutputValidationError("coder","empty_proposal_diff","$.files",
                    expected_type="non-empty Python source diff",actual_type="empty diff")
            patch_bytes=patch.encode("utf-8")
            patch_path=root/"proposed.diff";patch_path.write_bytes(patch_bytes)
            diff_digest=hashlib.sha256(patch_bytes).hexdigest()
            self._record(req,"prepare_code","SUCCEEDED","Changes saved in request-isolated source",{"diff_path":str(patch_path.relative_to(self.artifact_root)),"diff_sha256":diff_digest,"files":sorted(changes)})
            self._record(req,"check_code","SUCCEEDED","Python compile check passed")
            analysis=self._invoke(req,"analyst",json.dumps({"plan":plan_obj,"diff":patch,"run_evidence":None},sort_keys=True),source,cancelled,deadline)
            report=parse_research_output("analyst",analysis.text)
            if set(report)-{"summary","recommendations","metrics"} or not isinstance(report.get("summary"),str) or not isinstance(report.get("recommendations",[]),list):
                raise ValueError("Agent analysis must include a summary and recommendation list")
            if len(report["summary"])>8000 or len(report.get("recommendations",[]))>50 or any(not isinstance(item,str) or len(item)>1000 for item in report.get("recommendations",[])):
                raise ValueError("Agent analysis exceeds its bounded report schema")
            if _SECRET_TEXT.search(json.dumps(report)):
                raise ValueError("Analysis appears to contain a credential or private key")
            if report.get("metrics",{}) not in ({},None):
                raise ValueError("Metrics require a measured run result; no run evidence is available")
            report["evidence"]={"code_check":"passed","source_validation":"static_syntax_and_ast_only",
                                "source_executed":False,"runtime_verified":False,
                                "measured_run_id":None,"metrics_available":False}
            report["comparability"]="UNVERIFIED";report["measured_run_id"]=None
            report["code_diff"]=str(patch_path.relative_to(self.artifact_root))
            report["diff_sha256"]=diff_digest
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="SUCCEEDED",stage="analysis",state="SUCCEEDED",detail="Evidence report saved; no run outcome inferred",fields={"report":report,"comparability":"UNVERIFIED"})
        except RuntimePermissionRequired as exc:
            if req["agent_profile"]==MEMBER_LOCAL_PROFILE:
                # The member profile is run by a worker on the member's own machine: a permission
                # decision here is that worker's absence or stall, never the coordinator's runtime.
                hint=str(exc) or MEMBER_WORKER_HINT
                return self.workbench.update_request_progress(self.workspace_id,request_id,status="WAITING_USER",stage="member_worker",state="WAITING_USER",detail=hint,
                    fields={"waiting_reason":hint,"required_action":MEMBER_WORKER_HINT})
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="WAITING_USER",stage="permission",state="WAITING_USER",detail="Agent requested a permission decision.",fields={"waiting_reason":"Agent requested permission for an action.","required_action":"Review the exact requested action and authorize it before continuing."})
        except RuntimeCancelled:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="CANCELLED",stage="research",state="CANCELLED",detail="Agent cancellation was confirmed by the local runtime.",fields={"waiting_reason":"The local agent attempt was cancelled."})
        except ResearchOutputValidationError as exc:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="FAILED",stage=exc.role,state="FAILED",
                detail=f"{exc.role} output rejected ({exc.code}).",fields={"waiting_reason":"A research role returned output that failed its declared contract.",
                "output_diagnostic":exc.diagnostic()})
        except Exception as exc:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="FAILED",stage="research",state="FAILED",detail=f"Research stage failed ({type(exc).__name__}); review the request and retry explicitly.",fields={"waiting_reason":"Research stage failed; inspect persisted stage details."})

    def recover_interrupted(self):
        """Quarantine a crashed in-flight agent for explicit owner review; never replay it."""
        recovered=[]
        for item in self.workbench.list_requests(limit=500):
            if item.get("workspace_id")==self.workspace_id and item.get("status") in {"RUNNING","PENDING"}:
                was_running=item.get("status")=="RUNNING"
                recovered.append(self.workbench.update_request_progress(self.workspace_id,item["id"],
                    status="WAITING_USER",stage="recovery",state="WAITING_USER",
                    detail="The coordinator restarted during agent work; no stage was replayed." if was_running else "The coordinator restarted before agent dispatch; pending work was not replayed.",
                    fields={"waiting_reason":"Agent session outcome is uncertain after restart." if was_running else "Pending request was preserved but not dispatched after restart.",
                            "required_action":"Review the saved diff and stage log, then explicitly resume or abandon this request." if was_running else "Review the request and submit it again explicitly; the coordinator does not auto-launch stored agent requests."}))
        return recovered

    def _invoke(self, req, role, prompt, workdir, cancelled, deadline):
        def progress(event: RuntimeProgress):
            if event.permission_required:
                self._record(req,event.stage,"WAITING_USER",event.message)
                raise RuntimePermissionRequired("Agent requested a user permission decision")
            self._record(req,event.stage,"RUNNING",event.message)
        remaining=int(deadline-time.monotonic())
        if remaining<=0:raise TimeoutError("Research request exceeded its policy time budget")
        instruction=research_role_instruction(role)
        role_prompt=(f"{instruction}\n\n" if instruction else "")+prompt
        result=self.runtime.run(RuntimeRequest(req["id"],role,role_prompt,workdir,timeout_seconds=remaining),progress,cancelled)
        if result.session_id:
            if len(result.session_id)>256 or _SECRET_TEXT.search(result.session_id):raise ValueError("Agent session identifier is invalid")
            current=self.workbench.get_request(self.workspace_id,req["id"])
            sessions=list(current.get("agent_sessions",[]));sessions.append({"role":role,"session_id":result.session_id})
            self._record(req,f"{role}_session","SUCCEEDED","Agent session identity persisted",{"agent_sessions":sessions})
        self._record(req,role,"SUCCEEDED",f"{role} role completed")
        return result

    def _record(self, req,stage,state,detail,fields=None):
        if not isinstance(stage,str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}",stage):stage="agent_progress"
        safe_detail=_SECRET_TEXT.sub("[redacted credential]",str(detail))[:1000]
        return self.workbench.update_request_progress(self.workspace_id,req["id"],status="RUNNING",stage=stage,state=state,detail=safe_detail,fields=fields)

    @staticmethod
    def _files(result):
        if not result.files or len(result.files)>100:raise ValueError("Code preparation must return 1 to 100 files")
        total=0
        for path,content in result.files.items():
            p=Path(path)
            if p.is_absolute() or ".." in p.parts or not p.parts or not isinstance(content,bytes):raise ValueError("Agent diff contains an invalid path or content")
            total+=len(content)
        if total>2_000_000:raise ValueError("Agent diff exceeds the 2 MB request limit")
        return result.files
