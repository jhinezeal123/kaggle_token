from __future__ import annotations

from agent_platform.application.errors import NotFoundError
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.jobs import JobQueue
from agent_platform.ports.repositories import RunRepository


class RunService:
    def __init__(self, runs: RunRepository, experiments: ExperimentService, jobs: JobQueue, events: EventPublisher) -> None:
        self._runs = runs
        self._experiments = experiments
        self._jobs = jobs
        self._events = events

    def launch(
        self,
        experiment_id: str,
        *,
        provider: str,
        actor_id: str,
        account_ref: str | None = None,
        accelerator: str | None = None,
        notes: str = "",
    ) -> Run:
        experiment = self._experiments.require(experiment_id)
        run = Run(
            workspace_id=experiment.workspace_id,
            experiment_id=experiment.id,
            provider=provider,
            requested_by=actor_id,
            account_ref=account_ref,
            accelerator=accelerator,
            notes=notes,
        )
        self._runs.save(run)
        run.transition(RunStatus.QUEUED)
        self._runs.save(run)
        self._jobs.enqueue("run.submit", {"run_id": run.id})
        self._experiments.mark_active(experiment.id, actor_id)
        self._emit(run, "run.queued", actor_id)
        return run

    def request_cancel(self, run_id: str, *, actor_id: str) -> Run:
        run = self.require(run_id)
        if run.status.terminal:
            return run
        if run.status == RunStatus.PENDING:
            run.transition(RunStatus.CANCELLED)
            self._runs.save(run)
            self._emit(run, "run.cancelled", actor_id)
            return run
        if run.status != RunStatus.CANCEL_REQUESTED:
            run.transition(RunStatus.CANCEL_REQUESTED)
            self._runs.save(run)
            self._jobs.enqueue("run.cancel", {"run_id": run.id})
            self._emit(run, "run.cancel_requested", actor_id)
        return run

    def heartbeat(
        self,
        run_id: str,
        *,
        progress: float | None = None,
        eta_seconds: int | None = None,
        metrics: dict[str, float] | None = None,
        primary_metric: str | None = None,
        notes: str | None = None,
        actor_id: str | None = None,
    ) -> Run:
        """Accept notebook-side telemetry without coupling notebooks to W&B/Kaggle internals."""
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

    def require(self, run_id: str) -> Run:
        run = self._runs.get(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        return run

    def list(self, *, workspace_id: str | None = None, status: RunStatus | None = None, limit: int = 100):
        return self._runs.list(workspace_id=workspace_id, status=status, limit=limit)

    def _emit(self, run: Run, event_type: str, actor_id: str | None = None) -> None:
        self._events.publish(DomainEvent(
            workspace_id=run.workspace_id,
            event_type=event_type,
            aggregate_type="run",
            aggregate_id=run.id,
            actor_id=actor_id,
            payload={
                "experiment_id": run.experiment_id,
                "provider": run.provider,
                "status": run.status.value,
                "progress": run.progress,
                "eta_seconds": run.eta_seconds,
                "metrics": dict(run.metrics),
                "primary_metric_name": run.primary_metric_name,
                "primary_metric_value": run.primary_metric_value,
            },
        ))
