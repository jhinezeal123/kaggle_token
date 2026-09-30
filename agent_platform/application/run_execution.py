from __future__ import annotations

from agent_platform.application.provider_registry import ProviderRegistry
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.compute import ComputeHandle, ComputeRequest, ComputeState
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.repositories import ExperimentRepository, RunRepository


_STATE_MAP = {
    ComputeState.QUEUED: RunStatus.QUEUED,
    ComputeState.STARTING: RunStatus.STARTING,
    ComputeState.RUNNING: RunStatus.RUNNING,
    ComputeState.SUCCEEDED: RunStatus.SUCCEEDED,
    ComputeState.FAILED: RunStatus.FAILED,
    ComputeState.CANCELLED: RunStatus.CANCELLED,
}


class RunExecutor:
    """Worker-side run execution. Provider details stop at this boundary."""

    def __init__(self, runs: RunRepository, experiments: ExperimentRepository, providers: ProviderRegistry, events: EventPublisher) -> None:
        self._runs = runs
        self._experiments = experiments
        self._providers = providers
        self._events = events

    def submit(self, run_id: str) -> None:
        run = self._require_run(run_id)
        experiment = self._experiments.get(run.experiment_id)
        if experiment is None:
            self._fail(run, f"experiment not found: {run.experiment_id}")
            return
        provider = self._providers.get(run.provider)
        try:
            if run.status == RunStatus.QUEUED:
                run.transition(RunStatus.STARTING)
                self._runs.save(run)
                self._emit(run, "run.starting")
            handle = provider.submit(ComputeRequest(
                workspace_id=run.workspace_id,
                experiment_id=experiment.id,
                run_id=run.id,
                account_ref=run.account_ref,
                accelerator=run.accelerator,
                notebook_path=experiment.notebook_path,
                code_ref=experiment.code_ref,
                config=dict(experiment.config),
                metadata={
                    "validation_scope": experiment.validation_scope,
                    "dataset_version": experiment.dataset_version,
                },
            ))
            run.remote_run_id = handle.remote_run_id
            run.remote_ref = handle.remote_ref
            if run.status == RunStatus.STARTING:
                run.transition(RunStatus.RUNNING)
            self._runs.save(run)
            self._emit(run, "run.started")
        except Exception as exc:
            self._fail(run, str(exc))

    def poll(self, run_id: str) -> None:
        run = self._require_run(run_id)
        if run.status.terminal:
            return
        provider = self._providers.get(run.provider)
        try:
            status = provider.status(self._handle(run))
            target = _STATE_MAP.get(status.state)
            if status.progress is not None or status.eta_seconds is not None:
                run.update_progress(status.progress, status.eta_seconds)
            for name, value in status.metrics.items():
                run.record_metric(name, value, primary=(name == run.primary_metric_name))
            if target is not None and target != run.status:
                if run.status == RunStatus.CANCEL_REQUESTED and target in {RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING}:
                    pass
                else:
                    run.transition(target, error=status.message if target == RunStatus.FAILED else None)
            self._runs.save(run)
            self._emit(run, "run.updated")
        except Exception as exc:
            self._emit(run, "run.monitor_error", {"error": str(exc)})

    def cancel(self, run_id: str) -> None:
        run = self._require_run(run_id)
        if run.status.terminal:
            return
        provider = self._providers.get(run.provider)
        try:
            provider.cancel(self._handle(run))
            if not run.status.terminal:
                run.transition(RunStatus.CANCELLED)
            self._runs.save(run)
            self._emit(run, "run.cancelled")
        except Exception as exc:
            self._emit(run, "run.cancel_error", {"error": str(exc)})

    def logs(self, run_id: str, *, tail: int = 400) -> str:
        run = self._require_run(run_id)
        return self._providers.get(run.provider).logs(self._handle(run), tail=tail)

    def _handle(self, run) -> ComputeHandle:
        return ComputeHandle(
            provider=run.provider,
            account_ref=run.account_ref,
            remote_run_id=run.remote_run_id,
            remote_ref=run.remote_ref,
        )

    def _require_run(self, run_id: str):
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"run not found: {run_id}")
        return run

    def _fail(self, run, message: str) -> None:
        if not run.status.terminal:
            try:
                run.transition(RunStatus.FAILED, error=message)
            except ValueError:
                run.error_message = message
        self._runs.save(run)
        self._emit(run, "run.failed", {"error": message})

    def _emit(self, run, event_type: str, payload: dict | None = None) -> None:
        body = {
            "status": run.status.value,
            "progress": run.progress,
            "eta_seconds": run.eta_seconds,
            "metrics": dict(run.metrics),
        }
        if payload:
            body.update(payload)
        self._events.publish(DomainEvent(
            workspace_id=run.workspace_id,
            event_type=event_type,
            aggregate_type="run",
            aggregate_id=run.id,
            payload=body,
        ))
