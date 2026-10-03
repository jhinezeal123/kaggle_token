from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json

from agent_platform.application.errors import ConflictError, NotFoundError
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.jobs import JobQueue
from agent_platform.ports.launch_access import LaunchAccess
from agent_platform.ports.repositories import RunRepository
from agent_platform.ports.transactions import UnitOfWork


class RunService:
    def __init__(self, runs: RunRepository, experiments, jobs: JobQueue, events: EventPublisher,
                 uow: UnitOfWork | None = None, launch_access: LaunchAccess | None = None):
        self._runs, self._experiments, self._jobs, self._events = runs, experiments, jobs, events
        self._transaction = uow.transaction if uow else nullcontext
        self._launch_access = launch_access

    def launch(self, experiment_id, *, provider, actor_id, account_ref=None, accelerator=None,
               notes="", request_key=None, execution_spec=None):
        intent_hash = hashlib.sha256(json.dumps({
            "experiment_id": experiment_id, "provider": provider, "actor_id": actor_id,
            "account_ref": account_ref, "accelerator": accelerator, "notes": notes,
            "execution_spec": execution_spec,
        }, sort_keys=True).encode()).hexdigest()

        def existing():
            prior = self._runs.find_by_request_key(request_key) if request_key else None
            if prior and prior.intent_hash != intent_hash:
                raise ConflictError("Idempotency key reused for a different launch intent")
            return prior

        try:
            with self._transaction():
                prior = existing()
                if prior:
                    return prior
                experiment = self._experiments.require(experiment_id)
                if self._launch_access is not None:
                    # Authorize before any new run, job, event or experiment
                    # activation is persisted, using the persisted workspace and
                    # the requested provider and account reference as given.
                    self._launch_access.require_launch(
                        experiment.workspace_id, actor_id, provider, account_ref)
                if not experiment.code_ref and not experiment.notebook_path:
                    raise ConflictError("Prepare experiment code before launching")
                snapshot = deepcopy({key: getattr(experiment, key) for key in (
                    "name", "objective", "tags",
                    "code_ref", "notebook_path", "dataset_version", "validation_scope",
                    "config", "target_metrics", "change_summary", "base_experiment_id",
                )})
                if execution_spec is not None:
                    snapshot["execution_spec"] = deepcopy(execution_spec)
                run = Run(
                    workspace_id=experiment.workspace_id, experiment_id=experiment.id,
                    provider=provider, requested_by=actor_id, account_ref=account_ref,
                    accelerator=accelerator, notes=notes, request_key=request_key,
                    intent_hash=intent_hash, spec_snapshot=snapshot,
                )
                run.transition(RunStatus.QUEUED)
                self._runs.save(run)
                job_payload = {"run_id": run.id}
                if execution_spec is not None:
                    job_payload["execution_spec"] = deepcopy(execution_spec)
                self._jobs.enqueue("run.submit", job_payload, dedup_key=f"submit:{run.id}")
                self._experiments.mark_active(experiment.id, actor_id, expected_version=experiment.version)
                self._emit(run, "run.queued", actor_id)
            return run
        except ConflictError:
            # A racing request may have committed the same key while this transaction rolled back.
            prior = existing()
            if prior:
                return prior
            raise

    def request_cancel(self, run_id, *, actor_id):
        with self._transaction():
            run = self.require(run_id)
            if run.status.terminal or run.status == RunStatus.CANCEL_REQUESTED:
                return run
            if run.status == RunStatus.SUBMISSION_UNCERTAIN:
                raise ConflictError(
                    "The provider may have accepted this submission; reconcile its exact status before cancelling or retrying."
                )
            if run.status == RunStatus.PENDING:
                run.transition(RunStatus.CANCELLED)
                event_type = "run.cancelled"
            else:
                run.transition(RunStatus.CANCEL_REQUESTED)
                self._jobs.enqueue("run.cancel", {"run_id": run.id}, dedup_key=f"cancel:{run.id}")
                event_type = "run.cancel_requested"
            self._runs.save(run)
            self._emit(run, event_type, actor_id)
        return run

    def add_note(self, run_id, *, body, actor_id):
        body=body.strip()
        if not body:raise ConflictError("Run note cannot be empty")
        with self._transaction():
            run=self.require(run_id)
            run.notes=(run.notes+"\n"+body).strip()
            self._runs.save(run)
            self._emit(run,"run.note_added",actor_id)
        return run

    def heartbeat(self, run_id, *, progress=None, eta_seconds=None, metrics=None, primary_metric=None,
                  notes=None, actor_id=None):
        with self._transaction():
            run = self.require(run_id)
            if run.status.terminal:
                return run
            if run.status in {RunStatus.QUEUED, RunStatus.STARTING}:
                run.transition(RunStatus.RUNNING)
            if progress is not None or eta_seconds is not None:
                run.update_progress(progress, eta_seconds)
            for name, value in (metrics or {}).items():
                run.record_metric(name, value, primary=(name == primary_metric))
            if notes:
                run.notes = (run.notes + "\n" + notes).strip()
            self._runs.save(run)
            self._emit(run, "run.heartbeat", actor_id)
        return run

    def mark_submission_uncertain(self, run_id, *, reason: str) -> bool:
        """Record an ambiguous interrupted submit; this deliberately never requeues it."""
        with self._transaction():
            run = self.require(run_id)
            if run.status not in {RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED}:
                return False
            run.transition(RunStatus.SUBMISSION_UNCERTAIN, error=reason)
            self._runs.save(run)
            self._jobs.quarantine_submission(run.id, reason)
            self._emit(run, "run.submission_uncertain")
        return True

    def reconcile_interrupted_submissions(self, expired_run_ids=(), *, include_starting=True) -> int:
        candidates = ({run.id for status in (RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED)
                       for run in self._runs.list(status=status)} if include_starting else set())
        candidates.update(expired_run_ids)
        updated = 0
        for run_id in candidates:
            if self.mark_submission_uncertain(
                run_id,
                reason="Submission may have reached the provider before the coordinator stopped; reconcile explicitly.",
            ):
                updated += 1
        return updated

    def require(self, run_id):
        run = self._runs.get(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        return run

    def list(self, *, workspace_id=None, status=None, limit=100):
        return self._runs.list(workspace_id=workspace_id, status=status, limit=limit)

    def _emit(self, run, event_type, actor_id=None):
        self._events.publish(DomainEvent(
            workspace_id=run.workspace_id, event_type=event_type, aggregate_type="run",
            aggregate_id=run.id, actor_id=actor_id, payload={
                "experiment_id": run.experiment_id, "provider": run.provider, "status": run.status.value,
                "progress": run.progress, "eta_seconds": run.eta_seconds, "metrics": dict(run.metrics),
                "primary_metric_name": run.primary_metric_name, "primary_metric_value": run.primary_metric_value,
            },
        ))
