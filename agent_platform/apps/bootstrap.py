"""Production composition root: selects concrete stdlib SQLite adapters."""

from dataclasses import dataclass
import logging

from agent_platform.application.collaboration_service import CollaborationService
from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.domain.events import DomainEvent
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.infrastructure.persistence.coordinator_lock import CoordinatorLock
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.repositories import (
    CommentRepository, EventStore, ExperimentRepository, RunRepository,
)
from agent_platform.infrastructure.persistence.session import SQLiteSession

logger = logging.getLogger(__name__)


@dataclass
class WorkspaceRuntime:
    session: SQLiteSession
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
    """One local coordinator; provider execution stays disabled until its later checkpoints."""

    def __init__(self, settings):
        self.settings = settings
        self.catalog = Catalog(settings.catalog_path, busy_timeout_ms=settings.busy_timeout_ms)
        self.coordinator_lock = CoordinatorLock(self.catalog.data_dir / "coordinator.lock")
        self.workspaces = WorkspaceService(self.catalog, _WorkspaceEvents(self))
        self._initialized = False
        self.scheduler = CoordinatorScheduler(self._recover_interrupted_submissions, self._reconcile_expired_submissions)

    def initialize(self):
        if self._initialized:
            return
        self.coordinator_lock.acquire()
        try:
            self.catalog.initialize()
            if self.settings.auth_mode == "local":
                self.catalog.ensure_user(self.settings.local_user, self.settings.local_user)
            self.scheduler.start()
            self._initialized = True
        except BaseException as startup_error:
            try:
                self.scheduler.stop()
            except BaseException as stop_error:
                raise RuntimeError("Startup failed and scheduler shutdown is unconfirmed; coordinator lock retained") from stop_error
            else:
                self.coordinator_lock.release()
                raise startup_error

    def workspace(self, workspace_id):
        path = self.catalog.workspace_path(workspace_id)
        session = SQLiteSession(path, workspace_id, busy_timeout_ms=self.settings.busy_timeout_ms)
        events, jobs = EventStore(session), JobQueue(session)
        experiment_repo, run_repo = ExperimentRepository(session), RunRepository(session)
        experiments = ExperimentService(experiment_repo, events, session)
        runs = RunService(run_repo, experiments, jobs, events, session)
        collaboration = CollaborationService(CommentRepository(session), runs, events, session)
        return WorkspaceRuntime(session, experiments, runs, collaboration, events, jobs, run_repo)

    def close(self):
        self.scheduler.stop()
        self._initialized = False
        self.coordinator_lock.release()

    def _recover_interrupted_submissions(self):
        for workspace_id in self.catalog.ready_workspace_ids():
            try:
                runtime = self.workspace(workspace_id)
                runtime.runs.reconcile_interrupted_submissions(
                    runtime.jobs.expired_submission_run_ids(), include_starting=True,
                )
            except Exception:
                logger.exception("Could not recover interrupted submissions for workspace %s", workspace_id)

    def _reconcile_expired_submissions(self):
        for workspace_id in self.catalog.ready_workspace_ids():
            try:
                runtime = self.workspace(workspace_id)
                runtime.runs.reconcile_interrupted_submissions(
                    runtime.jobs.expired_submission_run_ids(), include_starting=False,
                )
            except Exception:
                logger.exception("Could not inspect expired submissions for workspace %s", workspace_id)
