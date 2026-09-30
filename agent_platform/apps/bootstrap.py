"""Production composition root: only this boundary selects concrete adapters."""
from collections import OrderedDict
from dataclasses import dataclass
from threading import RLock

from agent_platform.application.collaboration_service import CollaborationService
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.domain.events import DomainEvent
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.repositories import CommentRepository, EventStore, ExperimentRepository, RunRepository
from agent_platform.infrastructure.persistence.session import WorkspaceSession, engine_for


@dataclass
class WorkspaceRuntime:
    session: WorkspaceSession
    experiments: ExperimentService
    runs: RunService
    collaboration: CollaborationService
    events: EventStore
    jobs: JobQueue
    run_repository: RunRepository


class _WorkspaceEvents:
    def __init__(self, platform):
        self.platform = platform

    def publish(self, event: DomainEvent):
        return self.platform.workspace(event.workspace_id).events.publish(event)


class Platform:
    def __init__(self, settings):
        self.settings = settings
        self.catalog = Catalog(settings.catalog_url)
        self._engines = OrderedDict()
        self._lock = RLock()
        self.workspaces = WorkspaceService(self.catalog, _WorkspaceEvents(self))

    def initialize(self):
        self.catalog.initialize()
        if self.settings.auth_mode == "local":
            self.catalog.ensure_user(self.settings.local_user, self.settings.local_user)

    def workspace(self, workspace_id):
        # Require a known READY workspace before touching its physical database.
        url = self.catalog.workspace_url(workspace_id)
        with self._lock:
            engine = self._engines.pop(workspace_id, None) or engine_for(url)
            self._engines[workspace_id] = engine
            if len(self._engines) > self.settings.max_workspace_pools:
                _, stale_engine = self._engines.popitem(last=False)
                stale_engine.dispose()
        session = WorkspaceSession(engine, workspace_id)
        events, jobs = EventStore(session), JobQueue(session)
        experiment_repo, run_repo = ExperimentRepository(session), RunRepository(session)
        experiments = ExperimentService(experiment_repo, events, session)
        runs = RunService(run_repo, experiments, jobs, events, session)
        collaboration = CollaborationService(CommentRepository(session), runs, events, session)
        return WorkspaceRuntime(session, experiments, runs, collaboration, events, jobs, run_repo)

    def close(self):
        with self._lock:
            for engine in self._engines.values():
                engine.dispose()
            self._engines.clear()
        self.catalog.engine.dispose()
