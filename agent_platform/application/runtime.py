from __future__ import annotations

from dataclasses import dataclass, field

from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.provider_registry import ProviderRegistry
from agent_platform.application.run_execution import RunExecutor
from agent_platform.application.run_service import RunService
from agent_platform.application.worker import WorkerService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.infrastructure.memory import (
    InMemoryEventStore,
    InMemoryExperimentRepository,
    InMemoryJobQueue,
    InMemoryRunRepository,
    InMemoryWorkspaceRepository,
)


@dataclass(slots=True)
class Runtime:
    workspaces: WorkspaceService
    experiments: ExperimentService
    runs: RunService
    providers: ProviderRegistry
    executor: RunExecutor
    worker: WorkerService
    events: InMemoryEventStore
    jobs: InMemoryJobQueue
    startup_warnings: list[str] = field(default_factory=list)
    orchestrator: object | None = None


def build_inmemory_runtime(*, include_kaggle: bool = True) -> Runtime:
    """Development composition root.

    Production will swap only infrastructure adapters (Postgres queue/repos,
    durable event store). Domain/application services remain unchanged.
    """
    events = InMemoryEventStore()
    jobs = InMemoryJobQueue()
    workspace_repo = InMemoryWorkspaceRepository()
    experiment_repo = InMemoryExperimentRepository()
    run_repo = InMemoryRunRepository()

    workspaces = WorkspaceService(workspace_repo, events)
    experiments = ExperimentService(experiment_repo, events)
    runs = RunService(run_repo, experiments, jobs, events)
    providers = ProviderRegistry()
    warnings: list[str] = []

    if include_kaggle:
        try:
            from agent_platform.providers.kaggle import KaggleComputeProvider
            providers.register(KaggleComputeProvider())
        except Exception as exc:
            warnings.append(f"Kaggle provider unavailable: {exc}")

    executor = RunExecutor(run_repo, experiment_repo, providers, events)
    worker = WorkerService(jobs, run_repo, executor)

    return Runtime(
        workspaces=workspaces,
        experiments=experiments,
        runs=runs,
        providers=providers,
        executor=executor,
        worker=worker,
        events=events,
        jobs=jobs,
        startup_warnings=warnings,
    )
