"""Read-only measured execution report for one research request.

Everything reported here is derived from persisted workspace rows and collected
local evidence: the immutable ``execution_spec.research_proposal`` pins of each
approved run, the persisted run row, and the collected execution record and
artifacts. The request's own ``report`` is never touched - it describes a
prepared proposal and its validators require it to stay explicitly unmeasured.

This module performs no write, launch, job, event, provider or agent call, and
it never turns a compiled file, a present report file or a missing active
session into a success claim. A metric is reported only for a verified success
that the collected execution record and every required artifact corroborate; any
weaker claim is returned as an explicit unverified claim with its reason.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from agent_platform.application.comparison import compare_runs
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import NotFoundError
from agent_platform.ports.repositories import RunRepository, research_proposal_request_id
from agent_platform.ports.workbench import RunEvidenceStore

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
_ARTIFACT_PAGE = 100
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


def _finite(value: Any) -> float | None:
    """A real persisted finite number, never a bool, string, NaN or infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _metric_claim(run: Run) -> dict[str, Any] | None:
    """The metric a run row claims, before any corroboration is considered."""
    value = _finite(run.primary_metric_value)
    if not isinstance(run.primary_metric_name, str) or not run.primary_metric_name or value is None:
        return None
    return {"name": run.primary_metric_name, "value": value,
            "all": {name: number for name, raw in sorted(run.metrics.items())
                    if (number := _finite(raw)) is not None}}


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
        if reference_run_id is not None:
            # Validate the explicit, user-selected persisted reference before any
            # detail is emitted: an unknown or foreign run is a 404, not a guess.
            reference = self.runs.get(reference_run_id)
            if reference is None:
                raise NotFoundError("Reference run not found in this workspace")
        rows = list(self.runs.list_for_research_request(request_id, after=after, limit=limit))
        attempts: list[dict[str, Any]] = []
        mismatched = 0
        for run in rows:
            if research_proposal_request_id(run.spec_snapshot) != request_id:
                # Defence in depth: a row whose frozen provenance disagrees is
                # never reported as an attempt of this request.
                mismatched += 1
                continue
            attempts.append(self._attempt(run, reference))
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
                     "next_after": execution_cursor(rows[-1]) if truncated and rows else None,
                     "truncated": truncated},
            "attempts": attempts,
            "comparison": self._comparison_summary(reference, attempts),
            "integrity": {"unlinked_mismatched_rows": mismatched,
                          "writes_performed": False,
                          "measured_facts_only": True},
        }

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

    def _attempt(self, run: Run, reference: Run | None) -> dict[str, Any]:
        spec = _execution_spec(run)
        proposal = _mapping(spec.get("research_proposal"))
        evaluation, data_spec = _mapping(spec.get("evaluation")), _mapping(spec.get("data_spec"))
        record = self.evidence.execution(run.id)
        artifacts = [item for item in self.evidence.artifacts(run.id, 0, _ARTIFACT_PAGE) if isinstance(item, dict)]
        required = [kind for kind in _mapping(spec.get("result_schema")).get("required_artifact_kinds", [])
                    if isinstance(kind, str)]
        present = sorted({item["kind"] for item in artifacts if isinstance(item.get("kind"), str)})
        missing = [kind for kind in required if kind not in present]
        training = spec.get("notebook_type") == "TRAINING"
        claim = _metric_claim(run)
        # A metric is reported only when three independently persisted facts agree:
        # the run row is a verified success, the collected execution record is a
        # success, and every required artifact kind the frozen spec declares is
        # present. A bare success claim without that evidence stays a claim.
        corroborated = (run.status == RunStatus.SUCCEEDED and training and claim is not None
                        and record is not None and record.state == "SUCCEEDED" and not missing)
        metric = claim if corroborated else None
        reasons: list[str] = []
        if run.status == RunStatus.SUCCEEDED:
            if not training:
                reasons.append("outputs_only_task_has_no_registered_score")
            elif claim is None:
                reasons.append("success_without_registered_finite_metric")
            elif metric is None:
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
        if record is None:
            reasons.append("no_collected_execution_record")
        if missing:
            reasons.append("missing_required_artifact_kinds")
        if run.error_message:
            reasons.append("run_records_a_failure_message")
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
                "task_scope": "scored_training" if training else "outputs_only",
                "data": ("synthetic" if isinstance(evaluation.get("synthetic_data_policy"), str)
                         and evaluation["synthetic_data_policy"].strip()
                         else ("pinned_file" if isinstance(spec.get("data_path"), str)
                               and spec["data_path"] else "unspecified")),
                "official_score": data_spec.get("official_score") is True,
                "evaluation_metric": evaluation.get("metric"), "evaluation_direction": evaluation.get("direction"),
                "score_registered": training,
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
                "artifacts_truncated": len(artifacts) == _ARTIFACT_PAGE,
            },
            "metric": metric,
            "persisted_metric_claim": claim,
            "artifacts": {
                "required_kinds": required, "present_kinds": present, "missing_required_kinds": missing,
                "items": [{"kind": item.get("kind"), "relative_path": item.get("relative_path"),
                           "sha256": item.get("sha256"), "size_bytes": item.get("size_bytes"),
                           "created_at": item.get("created_at")} for item in artifacts],
            },
            "measured": metric is not None,
            "reasons": reasons,
            "comparison": self._attempt_comparison(run, spec, reference),
        }

    def _attempt_comparison(self, run: Run, spec: dict[str, Any], reference: Run | None) -> dict[str, Any]:
        if reference is None:
            return {"state": "no_reference", "reference_run_id": None, "verdict": None,
                    "reason": "No explicit reference_run_id was supplied; no comparability is claimed."}
        if reference.id == run.id:
            return {"state": "self_reference", "reference_run_id": reference.id, "verdict": None,
                    "reason": "The supplied reference is this same persisted attempt."}
        reference_spec = _execution_spec(reference)
        if spec.get("notebook_type") != "TRAINING" or reference_spec.get("notebook_type") != "TRAINING":
            return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                    "reason": "Comparability needs two TRAINING attempts; tasks without a registered score are never scored here."}
        if run.status != RunStatus.SUCCEEDED or reference.status != RunStatus.SUCCEEDED:
            return {"state": "not_comparable", "reference_run_id": reference.id, "verdict": None,
                    "reason": "Both attempts need verified success before any verdict; a pending, failed or cancelled attempt is never comparable."}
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
