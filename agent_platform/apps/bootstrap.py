"""Production composition root: selects concrete stdlib SQLite adapters."""

from dataclasses import dataclass
import logging
from pathlib import Path
from threading import Lock, Thread
import time

from agent_platform.application.collaboration_service import CollaborationService
from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.run_execution_service import RunExecutionService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.domain.events import DomainEvent
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.local_notebook_env import LocalNotebookEnv
from agent_platform.infrastructure.persistence.bundle_store import LocalBundleStore
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.infrastructure.persistence.coordinator_lock import CoordinatorLock
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.repositories import (
    CommentRepository, EventStore, ExperimentRepository, RunRepository,
)
from agent_platform.infrastructure.persistence.session import SQLiteSession
from agent_platform.infrastructure.persistence.workbench import WorkbenchStore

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
    workbench: WorkbenchStore
    execution: RunExecutionService


class _WorkspaceEvents:
    def __init__(self, platform):
        self.platform = platform

    def publish(self, event: DomainEvent):
        return self.platform.workspace(event.workspace_id).events.publish(event)


class Platform:
    """One local coordinator; only pinned, built-in local recipes execute in M2."""

    def __init__(self, settings):
        self.settings = settings
        self.catalog = Catalog(settings.catalog_path, busy_timeout_ms=settings.busy_timeout_ms)
        self.coordinator_lock = CoordinatorLock(self.catalog.data_dir / "coordinator.lock")
        self.workspaces = WorkspaceService(self.catalog, _WorkspaceEvents(self))
        self._initialized = False
        project_root = Path(__file__).resolve().parents[2]
        self.project_root = project_root
        self.notebook_env = LocalNotebookEnv(project_root, self.catalog.data_dir / "artifacts")
        self._workers: dict[str, Thread] = {}
        self._workers_lock = Lock()
        self._cancel_workers:dict[str,Thread]={}
        self._cancel_workers_lock=Lock()
        self._stopping = False
        self.scheduler = CoordinatorScheduler(self._recover_interrupted_submissions, self._reconcile_expired_submissions, self._dispatch_jobs)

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
        workbench = WorkbenchStore(session)
        bundles = LocalBundleStore(self.project_root, self.catalog.data_dir / "artifacts")
        execution = RunExecutionService(run_repo, jobs, events, session, workbench, bundles, self.notebook_env)
        return WorkspaceRuntime(session, experiments, runs, collaboration, events, jobs, run_repo, workbench, execution)

    def close(self):
        self._stopping = True
        self.scheduler.stop()
        with self._workers_lock:
            workers = list(self._workers.values())
        with self._cancel_workers_lock:
            workers.extend(self._cancel_workers.values())
        for worker in workers:
            worker.join(timeout=10)
        if any(worker.is_alive() for worker in workers):
            raise RuntimeError("Execution workers have not stopped; coordinator lock retained")
        self._initialized = False
        self.coordinator_lock.release()

    def _recover_interrupted_submissions(self):
        for workspace_id in self.catalog.ready_workspace_ids():
            try:
                runtime = self.workspace(workspace_id)
                for status in (RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED, RunStatus.SUBMISSION_UNCERTAIN):
                    for run in runtime.runs.list(status=status):
                        saved = runtime.workbench.execution(run.id)
                        if saved and saved.handle:
                            observed = self.notebook_env.inspect(saved.handle)
                            if observed.state in {"RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"}:
                                recovered_job=runtime.jobs.adopt_submission(run.id)
                                self._spawn_monitor(runtime, run.id, saved.handle, recovered_job, saved.manifest_sha256, saved.bundle_ref)
                                continue
                        runtime.runs.mark_submission_uncertain(run.id, reason="Coordinator restarted without a verifiable local process/completion identity; reconcile this exact attempt before retrying.")
            except Exception:
                logger.exception("Could not recover interrupted submissions for workspace %s", workspace_id)

    def _reconcile_expired_submissions(self):
        for workspace_id in self.catalog.ready_workspace_ids():
            try:
                runtime = self.workspace(workspace_id)
                # A run can be quarantined if the exact local process-tree
                # query is briefly unavailable during coordinator restart.
                # Reclaim that same intent only after a later adapter query
                # proves the exact attempt is running or has terminal evidence.
                for run in runtime.runs.list(status=RunStatus.SUBMISSION_UNCERTAIN):
                    saved=runtime.workbench.execution(run.id)
                    if not saved or not saved.handle:continue
                    observed=self.notebook_env.inspect(saved.handle)
                    if observed.state not in {"RUNNING","SUCCEEDED","FAILED","TIMED_OUT","CANCELLED"}:continue
                    reconciled=runtime.jobs.reconcile_submission(run.id)
                    if reconciled:self._spawn_monitor(runtime,run.id,saved.handle,reconciled,saved.manifest_sha256,saved.bundle_ref)
                for run_id in runtime.jobs.expired_submission_run_ids():
                    saved = runtime.workbench.execution(run_id)
                    if saved and saved.handle and self.notebook_env.inspect(saved.handle).state == "RUNNING":
                        continue
                    runtime.runs.reconcile_interrupted_submissions([run_id], include_starting=False)
            except Exception:
                logger.exception("Could not inspect expired submissions for workspace %s", workspace_id)

    def _dispatch_jobs(self):
        if self._stopping:return
        with self._cancel_workers_lock:
            self._cancel_workers={key:value for key,value in self._cancel_workers.items() if value.is_alive()}
            cancel_available=max(0,2-len(self._cancel_workers))
        with self._workers_lock:
            self._workers={key:value for key,value in self._workers.items() if value.is_alive()}
            available=max(0,2-len(self._workers))
        for workspace_id in self.catalog.ready_workspace_ids():
            if available<=0 and cancel_available<=0:return
            try:runtime=self.workspace(workspace_id)
            except Exception:continue
            while cancel_available>0:
                cancel_job=runtime.jobs.dequeue(kind="run.cancel")
                if cancel_job is None:break
                thread=Thread(target=runtime.execution.process_cancel,args=(cancel_job,),name=f"ailab-cancel-{cancel_job.payload.get('run_id','')[-8:]}",daemon=False)
                with self._cancel_workers_lock:self._cancel_workers[cancel_job.id]=thread
                thread.start();cancel_available-=1
            while available>0:
                job=runtime.jobs.dequeue(kind="run.submit",require_execution=True)
                if job is None:break
                thread=Thread(target=runtime.execution.execute_submission,args=(job,lambda: self._stopping),name=f"ailab-run-{job.payload.get('run_id','')[-8:]}",daemon=False)
                with self._workers_lock:self._workers[job.id]=thread
                thread.start();available-=1

    def _spawn_monitor(self,runtime,run_id,handle,job,manifest_sha256,bundle_ref):
        key="resume:"+run_id
        with self._workers_lock:
            if any(t.is_alive() and t.name==f"ailab-monitor-{run_id[-8:]}" for t in self._workers.values()):return
            thread=Thread(target=runtime.execution.monitor,args=(run_id,handle,job,manifest_sha256,bundle_ref,lambda: self._stopping),name=f"ailab-monitor-{run_id[-8:]}",daemon=False)
            self._workers[key]=thread;thread.start()
