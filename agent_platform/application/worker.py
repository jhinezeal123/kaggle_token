from __future__ import annotations

from agent_platform.application.run_execution import RunExecutor
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.jobs import JobQueue
from agent_platform.ports.repositories import RunRepository


class WorkerService:
    """Small synchronous worker suitable for the first modular-monolith phase."""

    def __init__(self, jobs: JobQueue, runs: RunRepository, executor: RunExecutor) -> None:
        self._jobs = jobs
        self._runs = runs
        self._executor = executor

    def tick(self) -> None:
        job = self._jobs.dequeue()
        if job is not None:
            try:
                if job.kind == "run.submit":
                    self._executor.submit(job.payload["run_id"])
                elif job.kind == "run.cancel":
                    self._executor.cancel(job.payload["run_id"])
                else:
                    raise ValueError(f"unknown job kind: {job.kind}")
                self._jobs.ack(job)
            except Exception as exc:
                self._jobs.fail(job, str(exc), retry=job.attempts < 3)

        active = []
        for state in (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED):
            active.extend(self._runs.list(status=state, limit=200))
        for run in active:
            if run.remote_run_id or run.remote_ref:
                self._executor.poll(run.id)
