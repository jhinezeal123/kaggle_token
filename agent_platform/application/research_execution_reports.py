"""Read-only measured execution report for one research request.

Everything reported here is derived from persisted workspace rows and collected
local evidence: the immutable ``execution_spec.research_proposal`` pins of each
approved run, the persisted run row, and the collected execution record and
artifacts. The request's own ``report`` is never touched - it describes a
prepared proposal and its validators require it to stay explicitly unmeasured.

A row is reported as an attempt of the request only when its frozen provenance
still agrees with the saved request record that released it (workspace, pinned
baseline, approver, context, diff, source and data pins). A row that merely
copies the request id - or that disagrees with those released pins - is counted
as an unlinked mismatch and emits no metric, verdict or detail of its own. The
proposal source and dataset files are never re-read, so an approved attempt
stays an approved attempt after its files disappear.

This module performs no write, launch, job, event, provider or agent call, and
it never turns a compiled file, a present report file or a missing active
session into a success claim. A metric is reported only for a verified success
that the persisted collection receipt and every required artifact corroborate;
any weaker claim is returned as an explicit unverified claim with its reason.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agent_platform.application.comparison import compare_runs
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import NotFoundError
from agent_platform.ports.repositories import RunRepository, research_proposal_request_id
from agent_platform.ports.research_outputs import module_contract_sha256
from agent_platform.ports.workbench import RunEvidenceStore

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
_ARTIFACT_PAGE = 100
# The artifact tables are bounded like the other local history stores. A read
# that stops at this bound is an explicitly incomplete inventory: it never
# claims a required output is missing and it never corroborates a metric.
_ARTIFACT_TOTAL_BOUND = 500
# One persisted artifact row cannot exceed the runner's own per-file bound.
_MAX_ARTIFACT_BYTES = 100_000_000
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")
# The one frozen recipe whose data scope is synthetic by construction; a declared
# synthetic-data text is never taken as proof by itself.
_SYNTHETIC_TRAINING_RECIPE = "training.linear_synthetic"
_ACTIVE_STATUSES = frozenset({RunStatus.PENDING, RunStatus.QUEUED, RunStatus.STARTING,
                              RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED,
                              RunStatus.SUBMISSION_UNCERTAIN})


def execution_cursor(run: Run) -> str:
    """Opaque cursor for one row of the stable ``(created_at, id)`` ordering."""
    return f"{run.created_at.isoformat()}|{run.id}"


def parse_execution_cursor(value: str | None) -> tuple[str, str] | None:
    """Parse ``<created_at>|<run_id>``; refuse anything else instead of guessing."""
    if value is None or value == "":
        return None
    created_at, separator, run_id = value.partition("|")
    if not separator or not created_at or not run_id or "|" in run_id:
        raise ValueError("Execution report cursor must be '<created_at>|<run_id>'")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise ValueError("Execution report cursor must carry an ISO-8601 created_at") from exc
    return (created_at, run_id)


def _execution_spec(run: Run) -> dict[str, Any]:
    spec = run.spec_snapshot.get("execution_spec") if isinstance(run.spec_snapshot, dict) else None
    return spec if isinstance(spec, dict) else {}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _digest(value: Any) -> str | None:
    return value if isinstance(value, str) and _DIGEST.fullmatch(value) else None


def _recomputed_contract_digest(contract: dict[str, Any]) -> str | None:
    """The canonical owner-contract digest recomputed from the carried bytes.

    A malformed or non-finite contract is reported as an unmeasured reason by the
    caller instead of raising out of the report path.
    """
    try:
        return module_contract_sha256(contract)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _finite(value: Any) -> float | None:
    """A real persisted finite number, never a bool, string, NaN, infinity or an
    integer too large to be a real measurement."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _metric_claim(run: Run) -> dict[str, Any] | None:
    """The metric a run row claims, before any corroboration is considered."""
    value = _finite(run.primary_metric_value)
    if not isinstance(run.primary_metric_name, str) or not run.primary_metric_name or value is None:
        return None
    metrics = run.metrics if isinstance(run.metrics, dict) else {}
    return {"name": run.primary_metric_name, "value": value,
            "all": {name: number for name, raw in metrics.items()
                    if isinstance(name, str) and (number := _finite(raw)) is not None}}


def _artifact_rows(evidence: RunEvidenceStore, run_id: str) -> tuple[list[dict[str, Any]], bool]:
    """Read the persisted artifact rows in bounded pages; report completeness."""
    rows: list[dict[str, Any]] = []
    offset = 0
    while offset < _ARTIFACT_TOTAL_BOUND:
        page = evidence.artifacts(run_id, offset, _ARTIFACT_PAGE)
        offset += len(page)
        rows.extend(item for item in page if isinstance(item, dict))
        if len(page) < _ARTIFACT_PAGE:
            return rows, True
    return rows, False


def _artifact_ok(item: dict[str, Any]) -> bool:
    """One collected artifact receipt: a declared kind, a well-formed digest and a
    recorded size inside the runner's own bound."""
    size = item.get("size_bytes")
    return (_text(item.get("kind")) is not None and _digest(item.get("sha256")) is not None
            and isinstance(size, int) and not isinstance(size, bool)
            and 0 <= size <= _MAX_ARTIFACT_BYTES)


def _required_kinds(spec: dict[str, Any]) -> list[str] | None:
    """The declared required artifact kinds, or ``None`` for a malformed contract.

    ``None`` is never read as "nothing is required": an absent, empty or
    non-string list cannot corroborate a measurement.
    """
    declared = _mapping(spec.get("result_schema")).get("required_artifact_kinds")
    if not isinstance(declared, list) or not declared or any(_text(kind) is None for kind in declared):
        return None
    return list(declared)


def _receipt_ok(record: Any) -> bool:
    """The persisted collection receipt identity behind a success claim."""
    return (_text(getattr(record, "handle", None)) is not None
            and _digest(getattr(record, "manifest_sha256", None)) is not None
            and _text(getattr(record, "bundle_ref", None)) is not None)


def _score_contract(spec: dict[str, Any], evaluation: dict[str, Any]) -> str:
    """The score semantics the frozen spec actually declares, not its type string."""
    schema = _mapping(spec.get("result_schema"))
    if spec.get("notebook_type") == "TRAINING":
        if (schema.get("kind") == "registered-training-metric"
                and _text(evaluation.get("metric")) is not None
                and schema.get("metric") == evaluation.get("metric")
                and schema.get("version") == evaluation.get("version")
                and schema.get("direction") == evaluation.get("direction")):
            return "registered_training_metric"
        return "unknown"
    if spec.get("notebook_type") == "ETC" and schema.get("kind") == "etc-task-output":
        return "outputs_only"
    return "unknown"


def _data_scope(spec: dict[str, Any]) -> str:
    """The data scope the frozen spec pins, not the presence of a declaration text."""
    if _text(spec.get("data_path")) is not None or _digest(spec.get("data_path_sha256")) is not None:
        return "pinned_file"
    contract = _mapping(spec.get("module_contract"))
    if contract:
        # A custom contract may only claim a synthetic scope through the owner's own
        # declared run_config flag on a spec that pins no dataset bytes at all.
        if (contract.get("task_kind") == "TRAINING"
                and _mapping(contract.get("run_config")).get("synthetic_data") is True
                and spec.get("data_path") is None):
            return "synthetic"
        return "unspecified"
    if (spec.get("notebook_type") == "TRAINING" and spec.get("recipe") == _SYNTHETIC_TRAINING_RECIPE
            and spec.get("data_path") is None):
        return "synthetic"
    return "unspecified"


def _custom_contract_identity(spec: dict[str, Any]) -> bool:
    """Whether a frozen spec identifies an owner-declared module contract at all.

    Markers: the contract key itself (builtin spec builders omit it, so even an explicit
    null marks a custom spec), a surviving digest pin, a custom ``project.*`` recipe in
    the frozen Research proposal, or a real contract pinned in the frozen baseline. A
    direct generic ``project.*`` run with none of these, and every builtin proposal, stay
    unmarked and keep their old behaviour.
    """
    if "module_contract" in spec or _digest(spec.get("module_contract_sha256")) is not None:
        return True
    recipe = _mapping(spec.get("research_proposal")).get("recipe")
    if isinstance(recipe, str) and recipe.startswith("project."):
        return True
    return bool(_mapping(_mapping(spec.get("baseline")).get("module_contract")))


def _approved_attempt(run: Run, request: dict[str, Any], request_id: str, workspace_id: str) -> bool:
    """Whether the frozen run pins still match the saved request that released them.

    Only persisted, immutable fields are compared. The saved proposal source, the
    prompt, the source file and the dataset file are never re-read here, so an
    approved attempt - including a checkpoint-resume child, which copies its
    parent's frozen proposal - stays an approved attempt after those files move.
    """
    if run.workspace_id != workspace_id:
        return False
    if research_proposal_request_id(run.spec_snapshot) != request_id:
        return False
    spec = _execution_spec(run)
    proposal = _mapping(spec.get("research_proposal"))
    if spec.get("workspace_id") != workspace_id:
        return False
    if spec.get("experiment_id") != request.get("baseline_id"):
        return False
    if run.experiment_id != request.get("baseline_id"):
        return False
    # The author pin is never rewritten; the approval pin records who approved, and an approval by
    # anyone other than the author only verifies when the frozen spec says an owner override did it.
    if proposal.get("approved_by") != request.get("created_by") and proposal.get("approval_scope") != "owner":
        return False
    if proposal.get("context_sha256") != request.get("context_sha256"):
        return False
    if proposal.get("diff_sha256") != request.get("diff_sha256"):
        return False
    source = _digest(proposal.get("source_sha256"))
    if source is None or source != spec.get("source_sha256"):
        return False
    contract = spec.get("module_contract")
    # A custom path is marked by the contract key itself (builtin spec builders omit the
    # key entirely, so even an explicit null marks a custom spec), by a surviving digest
    # pin, or by a Research proposal whose recipe is a custom ``project.*`` recipe. A
    # direct generic ``project.*`` run without a Research proposal and every builtin
    # ``etc.``/``training.`` proposal stay unmarked.
    marked = _custom_contract_identity(spec)
    if marked:
        # A marked spec must carry a valid non-empty mapping that the frozen spec, the
        # persisted request and both digest pins all agree on: {}, null, a list or a
        # deleted contract is not an approved attempt just because a pin survived.
        contract_mapping = _mapping(contract)
        recomputed = _recomputed_contract_digest(contract)
        if (not isinstance(contract, dict) or not contract_mapping
                or recomputed is None
                or _digest(contract_mapping.get("contract_sha256")) != recomputed
                or _digest(spec.get("module_contract_sha256")) != recomputed
                or _mapping(request.get("module_contract")) != contract_mapping
                or _digest(request.get("module_contract_sha256")) != recomputed
                or contract_mapping.get("editable_files") is None
                or contract_mapping.get("task_kind") != ("TRAINING" if spec.get("notebook_type") == "TRAINING"
                                                         else "Processing")):
            return False
    if spec.get("data_spec") != request.get("data_spec"):
        return False
    task_kind = request.get("task_kind")
    if task_kind == "TRAINING":
        if contract:
            # A custom Training attempt needs its own pinned dataset, its own recipe
            # and the unchanged owner evaluation pins; it is never the built-in
            # synthetic contract, and never a declared-but-unpinned dataset.
            data = _digest(proposal.get("data_sha256"))
            return (spec.get("notebook_type") == "TRAINING"
                    and spec.get("recipe") == contract.get("recipe")
                    and data is not None and data == spec.get("data_path_sha256")
                    and _mapping(spec.get("data_spec")).get("sha256") == data
                    and _text(spec.get("data_path")) is not None
                    and isinstance(spec.get("evaluation"), dict)
                    and spec.get("evaluation") == request.get("evaluation"))
        # The bounded synthetic contract: no dataset bytes, a matching evaluation
        # pin and a matching score schema are part of the released request.
        return (spec.get("notebook_type") == "TRAINING"
                and spec.get("recipe") == _SYNTHETIC_TRAINING_RECIPE
                and spec.get("data_path") is None and proposal.get("data_sha256") is None
                and isinstance(spec.get("evaluation"), dict)
                and spec.get("evaluation") == request.get("evaluation"))
    if task_kind == "Processing":
        data = _digest(proposal.get("data_sha256"))
        return (spec.get("notebook_type") == "ETC" and data is not None
                and data == spec.get("data_path_sha256")
                and _mapping(spec.get("data_spec")).get("sha256") == data
                and _text(spec.get("data_path")) is not None
                and (not contract or spec.get("recipe") == contract.get("recipe")))
    return False


@dataclass
class _Verification:
    """One shared evidence rule for the measured metric and for comparability."""
    spec: dict[str, Any]
    evaluation: dict[str, Any]
    record: Any
    artifacts: list[dict[str, Any]]
    inventory_complete: bool
    required: list[str] | None
    present: list[str]
    missing: list[str] | None
    claim: dict[str, Any] | None
    metric: dict[str, Any] | None
    reasons: list[str]


class ResearchExecutionReports:
    """Assemble measured structured facts for one request; strictly read-only.

    ``requests`` is the existing request-store surface
    (``get_request(workspace_id, request_id) -> dict``); it is only read.
    """

    def __init__(self, workspace_id: str, requests: Any, runs: RunRepository,
                 evidence: RunEvidenceStore) -> None:
        self.workspace_id, self.requests, self.runs, self.evidence = workspace_id, requests, runs, evidence

    def build(self, request_id: str, *, reference_run_id: str | None = None,
              after: tuple[str, str] | None = None, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"Execution report page size must be between 1 and {MAX_LIMIT}")
        request = self.requests.get_request(self.workspace_id, request_id)
        reference: Run | None = None
        reference_verification: _Verification | None = None
        if reference_run_id is not None:
            # Validate the explicit, user-selected persisted reference before any
            # detail is emitted: unknown or foreign is a 404, not a guess.
            reference = self.runs.get(reference_run_id)
            if reference is None or reference.workspace_id != self.workspace_id:
                raise NotFoundError("Reference run not found in this workspace")
            reference_verification = self._verify(reference)
        rows = list(self.runs.list_for_research_request(request_id, workspace_id=self.workspace_id,
                                                        after=after, limit=limit))
        # Defence in depth: the lookup is workspace-scoped on every adapter, and a
        # row of another workspace is still never emitted or used as a cursor.
        page_rows = [run for run in rows if run.workspace_id == self.workspace_id]
        attempts: list[dict[str, Any]] = []
        mismatched = len(rows) - len(page_rows)
        for run in page_rows:
            if not _approved_attempt(run, request, request_id, self.workspace_id):
                mismatched += 1
                continue
            attempts.append(self._attempt(run, self._verify(run), reference, reference_verification))
        truncated = len(rows) == limit
        return {
            "kind": "measured_execution_report",
            "narrative": False,
            "source": "persisted_workspace_rows_and_collected_evidence",
            "workspace_id": self.workspace_id,
            "request": self._request_identity(request),
            "page": {"limit": limit,
                     "after": None if after is None else f"{after[0]}|{after[1]}",
                     "returned": len(attempts),
                     "next_after": execution_cursor(page_rows[-1]) if truncated and page_rows else None,
                     "truncated": truncated},
            "attempts": attempts,
            "comparison": self._comparison_summary(reference, attempts),
            "integrity": {"unlinked_mismatched_rows": mismatched,
                          "writes_performed": False,
                          "measured_facts_only": True},
        }

    def _verify(self, run: Run) -> _Verification:
        """Collect every persisted fact behind one attempt exactly once.

        The measured metric and the comparison eligibility read this same rule, so
        a claim can never be corroborated in one place and uncorroborated in the
        other. All three facts must agree: the frozen score contract, the
        persisted collection receipt and the complete required-output inventory.
        """
        spec = _execution_spec(run)
        evaluation = _mapping(spec.get("evaluation"))
        record = self.evidence.execution(run.id)
        artifacts, complete = _artifact_rows(self.evidence, run.id)
        required = _required_kinds(spec)
        present = sorted({item["kind"] for item in artifacts if _text(item.get("kind")) is not None})
        verified_kinds = {item["kind"] for item in artifacts
                          if _text(item.get("kind")) is not None and _artifact_ok(item)}
        missing = None if not complete or required is None else [kind for kind in required if kind not in present]
        claim = _metric_claim(run)
        contract = _score_contract(spec, evaluation)
        # A measured score must be the registered metric of the frozen evaluation,
        # corroborated by the persisted map: not another persisted metric, not a
        # missing registered entry and not a primary value that contradicts the
        # entry the map holds for that metric. The claim itself is still reported.
        registered = _text(evaluation.get("metric"))
        metrics = run.metrics if isinstance(run.metrics, dict) else {}
        registered_value = _finite(metrics.get(registered)) if registered is not None else None
        claim_is_registered = (contract == "registered_training_metric" and claim is not None
                               and claim["name"] == registered and registered_value is not None
                               and claim["value"] == registered_value)
        reasons: list[str] = []
        if contract == "outputs_only":
            reasons.append("outputs_only_task_has_no_registered_score")
        elif contract != "registered_training_metric":
            reasons.append("unknown_or_malformed_score_contract")
        if required is None:
            reasons.append("invalid_required_output_contract")
        if record is None:
            reasons.append("no_collected_execution_record")
        elif record.state != "SUCCEEDED":
            reasons.append("collected_execution_record_not_successful")
        elif not _receipt_ok(record):
            reasons.append("collected_execution_receipt_metadata_invalid")
        if not complete:
            reasons.append("artifact_inventory_incomplete")
        elif missing:
            reasons.append("missing_required_artifact_kinds")
        elif not set(required or []).issubset(verified_kinds):
            reasons.append("required_artifact_metadata_invalid")
        if run.error_message:
            reasons.append("run_records_a_failure_message")
        # A custom owner contract is present when the frozen spec carries any of its
        # markers: the contract itself, its digest pin, or the custom proposal identity.
        # Builtin specs (and direct generic workload runs) carry none of them and keep
        # their old behaviour. For a marked spec a valid non-empty mapping whose digest
        # equals both pins is mandatory: {}, null, a list or a deleted contract while the
        # digest pin survives is a mismatch, never a silent fall-through to the builtin
        # branch.
        contract_pins = spec.get("module_contract")
        custom_marked = _custom_contract_identity(spec)
        if custom_marked:
            contract_mapping = _mapping(contract_pins)
            recomputed = _recomputed_contract_digest(contract_pins)
            if (not isinstance(contract_pins, dict) or not contract_mapping
                    or recomputed is None
                    or _digest(contract_mapping.get("contract_sha256")) != recomputed
                    or _digest(spec.get("module_contract_sha256")) != recomputed):
                reasons.append("module_contract_pin_mismatch")
        if contract == "registered_training_metric" and not claim_is_registered:
            reasons.append("persisted_metric_claim_mismatches_frozen_evaluation")
        verified = (run.status == RunStatus.SUCCEEDED and claim_is_registered
                    and record is not None and record.state == "SUCCEEDED"
                    and _receipt_ok(record) and complete and required is not None
                    and not missing and set(required).issubset(verified_kinds)
                    and not run.error_message
                    and "module_contract_pin_mismatch" not in reasons)
        return _Verification(spec=spec, evaluation=evaluation, record=record, artifacts=artifacts,
                             inventory_complete=complete, required=required, present=present,
                             missing=missing, claim=claim, metric=claim if verified else None,
                             reasons=reasons)

    def _request_identity(self, request: dict[str, Any]) -> dict[str, Any]:
        stages = request.get("stages")
        stage_rows = [row for row in stages if isinstance(row, dict)] if isinstance(stages, list) else []
        last = stage_rows[-1] if stage_rows else None
        report = request.get("report")
        return {
            "id": request.get("id"), "status": request.get("status"), "task_kind": request.get("task_kind"),
            "agent_profile": request.get("agent_profile"), "created_by": request.get("created_by"),
            "baseline_id": request.get("baseline_id"), "autonomy": request.get("autonomy"),
            "context_sha256": request.get("context_sha256"),
            "created_at": request.get("created_at"), "updated_at": request.get("updated_at"),
            "proposal_report_unchanged": True,
            "proposal_report": report if isinstance(report, dict) else None,
            "stages": {"count": len(stage_rows),
                       "last": None if last is None else {"stage": last.get("stage"), "state": last.get("state"),
                                                          "updated_at": last.get("updated_at")}},
        }

    def _attempt(self, run: Run, verification: _Verification, reference: Run | None,
                 reference_verification: _Verification | None) -> dict[str, Any]:
        spec, evaluation = verification.spec, verification.evaluation
        proposal = _mapping(spec.get("research_proposal"))
        data_spec = _mapping(spec.get("data_spec"))
        record = verification.record
        claim, metric = verification.claim, verification.metric
        contract, data_scope = _score_contract(spec, evaluation), _data_scope(spec)
        # An official score needs a registered metric contract on pinned competition
        # data; a declaration alone is never proof, and an outputs-only task never
        # carries one.
        official_score = (data_spec.get("official_score") is True
                          and contract == "registered_training_metric" and data_scope == "pinned_file")
        reasons: list[str] = []
        if run.status == RunStatus.SUCCEEDED:
            if contract == "registered_training_metric" and claim is None:
                reasons.append("success_without_registered_finite_metric")
            elif contract == "registered_training_metric" and metric is None:
                reasons.append("success_claim_uncorroborated_by_collected_evidence")
        elif run.status in _ACTIVE_STATUSES:
            reasons.append("not_terminal_no_measured_score")
        elif run.status == RunStatus.FAILED:
            reasons.append("failed_no_successful_score")
        elif run.status == RunStatus.CANCELLED:
            reasons.append("cancelled_no_successful_score")
        else:
            reasons.append("terminal_without_registered_score")
        if run.status == RunStatus.SUBMISSION_UNCERTAIN:
            reasons.append("submission_outcome_uncertain")
        reasons.extend(verification.reasons)
        if data_spec.get("official_score") is True and not official_score:
            reasons.append("official_score_declaration_not_supported")
        return {
            "run_id": run.id, "experiment_id": run.experiment_id, "status": run.status.value,
            "terminal": run.status.terminal, "provider": run.provider,
            "launched_by": run.requested_by, "approved_by": proposal.get("approved_by"),
            "created_at": run.created_at.isoformat(),
            "started_at": None if run.started_at is None else run.started_at.isoformat(),
            "finished_at": None if run.finished_at is None else run.finished_at.isoformat(),
            "scope": {
                "provider": run.provider, "notebook_type": spec.get("notebook_type"),
                "task_subtype": spec.get("task_subtype"), "recipe": spec.get("recipe"),
                "task_scope": {"registered_training_metric": "scored_training",
                               "outputs_only": "outputs_only"}.get(contract, "unknown"),
                "data": data_scope,
                "official_score": official_score,
                "evaluation_metric": evaluation.get("metric"), "evaluation_direction": evaluation.get("direction"),
                "score_registered": contract == "registered_training_metric",
            },
            "provenance": {
                "request_id": proposal.get("request_id"), "frozen": True,
                "context_sha256": proposal.get("context_sha256"), "diff_sha256": proposal.get("diff_sha256"),
                "source_sha256": proposal.get("source_sha256"), "data_sha256": proposal.get("data_sha256"),
            },
            "collected_evidence": {
                "state": None if record is None else record.state,
                "handle_recorded": bool(record is not None and record.handle),
                "manifest_sha256": None if record is None else record.manifest_sha256,
                "bundle_ref": None if record is None else record.bundle_ref,
                "artifacts_truncated": not verification.inventory_complete,
            },
            "metric": metric,
            "persisted_metric_claim": claim,
            "artifacts": {
                "required_kinds": None if verification.required is None else list(verification.required),
                "present_kinds": verification.present,
                "missing_required_kinds": None if verification.missing is None else list(verification.missing),
                "inventory_complete": verification.inventory_complete,
                "inventory_limit": _ARTIFACT_TOTAL_BOUND,
                "items": [{"kind": item.get("kind"), "relative_path": item.get("relative_path"),
                           "sha256": item.get("sha256"), "size_bytes": item.get("size_bytes"),
                           "created_at": item.get("created_at")} for item in verification.artifacts],
            },
            "measured": metric is not None,
            "reasons": reasons,
            "comparison": self._attempt_comparison(run, verification, reference, reference_verification),
        }

    def _attempt_comparison(self, run: Run, verification: _Verification, reference: Run | None,
                            reference_verification: _Verification | None) -> dict[str, Any]:
        if reference is None or reference_verification is None:
            return {"state": "no_reference", "reference_run_id": None, "verdict": None,
                    "reason": "No explicit reference_run_id was supplied; no comparability is claimed."}
        if reference.id == run.id:
            return {"state": "self_reference", "reference_run_id": reference.id, "verdict": None,
                    "reason": "The supplied reference is this same persisted attempt."}
        if (verification.spec.get("notebook_type") != "TRAINING"
                or reference_verification.spec.get("notebook_type") != "TRAINING"):
            return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                    "reason": "Comparability needs two TRAINING attempts; tasks without a registered score are never scored here."}
        if run.status != RunStatus.SUCCEEDED or reference.status != RunStatus.SUCCEEDED:
            return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                    "reason": "Both attempts need verified success before any verdict; a pending, failed or cancelled attempt is never comparable."}
        if verification.metric is None or reference_verification.metric is None:
            # The same corroboration rule as the measured metric: a status or a bare
            # score is not evidence that the comparison could execute.
            return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                    "reason": "Both attempts need a measured score corroborated by their collected evidence before any verdict."}
        for side, item in (("primary", verification), ("reference", reference_verification)):
            # The reference operand is held to the same collected, verified proof as the
            # primary one: a mutated contract pin, a missing required artifact or an
            # incomplete inventory on either side prevents any verdict.
            if (item.reasons or item.required is None or item.missing
                    or not item.inventory_complete):
                return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                        "reason": f"The {side} attempt is not a verified collected measurement; "
                                  "no comparison verdict is claimed."}
        # Existing pure comparison of two persisted run snapshots.
        return {"state": "verdict", "reference_run_id": reference.id, "reason": None,
                "verdict": compare_runs(run, reference)}

    def _comparison_summary(self, reference: Run | None, attempts: list[dict[str, Any]]) -> dict[str, Any]:
        if reference is None:
            return {"reference_run_id": None, "state": "no_reference", "verdicts": [],
                    "reason": "No explicit reference_run_id was supplied; no comparability is claimed and no newest attempt is chosen."}
        verdicts = [{"run_id": attempt["run_id"], "verdict": attempt["comparison"]["verdict"]}
                    for attempt in attempts if attempt["comparison"].get("state") == "verdict"]
        return {"reference_run_id": reference.id, "reference_status": reference.status.value,
                "reference_notebook_type": _execution_spec(reference).get("notebook_type"),
                "reference_metric_name": reference.primary_metric_name,
                "state": "verdicts" if verdicts else "no_comparable_attempt",
                "verdicts": verdicts,
                "reason": ("Every successful TRAINING attempt of this request is compared with the explicit "
                           "reference through the existing persisted-run comparison."
                           if verdicts else
                           "No successful TRAINING attempt of this request can be compared with the supplied reference.")}
