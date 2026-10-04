"""Production composition root: selects concrete stdlib SQLite adapters."""

from dataclasses import dataclass
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import platform
import shutil
from threading import Lock, Thread, current_thread
import time

from agent_platform.application.account_service import AccountService
from agent_platform.application.account_access_service import WorkspaceAccountAccessService
from agent_platform.application.workspace_account_access import LaunchAccessPolicy
from agent_platform.application.collaboration_service import CollaborationService
from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.run_execution_service import RunExecutionService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.application.research_service import ResearchService
from agent_platform.application.markdown_report import MarkdownReportExporter
from agent_platform.application.tracking_service import TrackingService
from agent_platform.application.notion_mirror import NotionMirrorService
from agent_platform.application.notion_logs import NotionLogService
from agent_platform.application.notion_notes import NotionNotesService
from agent_platform.infrastructure.agent_runtime import CodexCliRuntime, HeadlessCliRuntime
from agent_platform.domain.events import DomainEvent
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory
from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate
from agent_platform.infrastructure.kaggle_quota import refresh_quota
from agent_platform.infrastructure.kaggle_sessions import refresh_active_sessions
from agent_platform.infrastructure.local_notebook_env import LocalNotebookEnv
from agent_platform.infrastructure.notebook_env_router import NotebookEnvRouter
from agent_platform.infrastructure.persistence.bundle_store import LocalBundleStore
from agent_platform.infrastructure.persistence.research_proposal_inputs import LocalResearchProposalInputs
from agent_platform.infrastructure.persistence.backup import LocalBackup
from agent_platform.infrastructure.persistence.markdown_export import LocalMarkdownExporter
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.infrastructure.persistence.grants import WorkspaceAccountGrantStore
from agent_platform.infrastructure.persistence.coordinator_lock import CoordinatorLock
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.repositories import (
    CommentRepository, EventStore, ExperimentRepository, RunRepository,
)
from agent_platform.application.member_job_service import MemberJobService
from agent_platform.infrastructure.member_cli_runtime import MemberCliRuntime
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.ports.member_jobs import MEMBER_LOCAL_PROFILE, MEMBER_WORKER_HINT
from agent_platform.infrastructure.persistence.session import SQLiteSession
from agent_platform.infrastructure.persistence.workbench import WorkbenchStore
from agent_platform.infrastructure.persistence.tracking_cache import SQLiteTrackingCache
from agent_platform.infrastructure.persistence.notion_mirror import SQLiteNotionMirrorStore
from agent_platform.infrastructure.persistence.notion_logs import SQLiteNotionLogStore
from agent_platform.infrastructure.persistence.notion_notes import SQLiteNotionNotesStore
from agent_platform.infrastructure.notion_transport import NotionHttpTransport
from agent_platform.infrastructure.wandb_reader import WandbSdkProcessReader
from agent_platform.apps.settings import tailscale_actor_id

logger = logging.getLogger(__name__)
# How long one member worker's last-seen mark counts as connected for the workspace health read.
MEMBER_PRESENCE_TTL_SECONDS = 15.0
_NOTION_JOB_MAX_SECONDS = 50.0
_NOTION_JOB_FINALIZATION_MARGIN_SECONDS = 10.0
# The one Notion lane serves exactly these durable kinds; anything else fails
# closed without a service call. The order here is only the rotation's seed.
_NOTION_JOB_KINDS = ("notion.collection.initialize", "notion.runs.sync", "notion.logs.sync",
                     "notion.notes.sync")
_NOTION_LOG_KIND = "notion.logs.sync"
_NOTION_NOTES_KIND = "notion.notes.sync"
# One automatic log-delta pass per workspace at most this often; the pass itself
# is a short local SQLite read/queue with no HTTP and no job scope.
_NOTION_LOG_QUEUE_SECONDS = 10.0
_NOTION_LOG_QUEUE_LIMIT = 10


def coordinator_actor_id(settings) -> str:
    """One explicit configured coordinator actor; never inferred from a workspace role."""
    if settings.auth_mode == "tailscale" and settings.tailscale_owner_login:
        return tailscale_actor_id(settings.tailscale_owner_login)
    return settings.local_user


def build_backup_adapter() -> LocalBackup:
    """Compose the offline maintenance adapter without constructing a Platform."""
    return LocalBackup()


def build_report_exporter() -> MarkdownReportExporter:
    """Compose the read-only report export adapter without constructing a Platform."""
    return MarkdownReportExporter(LocalMarkdownExporter())


def _npm_codex_executable(which, *, windows, machine):
    """Resolve the native binary only from the official npm wrapper's verified package layout."""
    if not windows:
        return None
    architecture = {"amd64": ("x64", "x86_64-pc-windows-msvc"),
                    "x86_64": ("x64", "x86_64-pc-windows-msvc"),
                    "arm64": ("arm64", "aarch64-pc-windows-msvc"),
                    "aarch64": ("arm64", "aarch64-pc-windows-msvc")}.get(machine.casefold())
    if architecture is None:
        return None
    npm_arch, target = architecture
    wrapper = which("codex.ps1") or which("codex.cmd")
    if not wrapper or Path(wrapper).suffix.casefold() not in {".ps1", ".cmd"}:
        return None
    try:
        prefix = Path(wrapper).resolve(strict=True).parent
        package_root = prefix / "node_modules" / "@openai" / "codex"
        package = json.loads((package_root / "package.json").read_text(encoding="utf-8"))
        version = package.get("version")
        dependency_name = f"@openai/codex-win32-{npm_arch}"
        dependency = f"npm:@openai/codex@{version}-win32-{npm_arch}"
        bin_metadata = package.get("bin")
        optional_dependencies = package.get("optionalDependencies")
        if (package.get("name") != "@openai/codex" or not isinstance(version, str)
                or not isinstance(bin_metadata, dict) or bin_metadata.get("codex") != "bin/codex.js"
                or not isinstance(optional_dependencies, dict)
                or optional_dependencies.get(dependency_name) != dependency):
            return None
        native_root = package_root / "node_modules" / "@openai" / f"codex-win32-{npm_arch}"
        native_package = json.loads((native_root / "package.json").read_text(encoding="utf-8"))
        supported_os, supported_cpu = native_package.get("os"), native_package.get("cpu")
        if (native_package.get("name") != "@openai/codex"
                or native_package.get("version") != f"{version}-win32-{npm_arch}"
                or not isinstance(supported_os, list) or "win32" not in supported_os
                or not isinstance(supported_cpu, list) or npm_arch not in supported_cpu):
            return None
        root = native_root.resolve(strict=True)
        executable = (root / "vendor" / target / "bin" / "codex.exe").resolve(strict=True)
        executable.relative_to(root)
        return str(executable) if executable.is_file() else None
    except (AttributeError, OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _codex_profile(settings, which=shutil.which, *, windows=os.name == "nt", machine=platform.machine()):
    """Resolve only a native executable; never accept an executable from an API request."""
    if not settings.codex_cli_enabled:
        return None, None
    if windows:
        executable = (_npm_codex_executable(which, windows=windows, machine=machine)
                      or which("codex.exe") or which("codex"))
        if executable and Path(executable).suffix.casefold() != ".exe":
            executable = None
    else:
        executable = which("codex") or which("codex.exe")
        if executable and Path(executable).suffix.casefold() not in {"", ".exe"}:
            executable = None
    if not executable:
        return None, None
    return CodexCliRuntime(executable, settings.codex_model, settings.codex_reasoning_effort), "codex-local"


_CHILD_ENV_ALLOWLIST = ("PATH", "PATHEXT", "SystemRoot", "WINDIR", "SystemDrive", "TEMP", "TMP",
                        "HOME", "USERPROFILE", "LANG", "LC_ALL")


def _agent_cli_child_env(settings, environ=None):
    """Only the platform basics plus coordinator-named passthrough variables reach a BYO child.

    Ambient provider tokens and other secrets in the coordinator process are never inherited.
    """
    source = os.environ if environ is None else environ
    env = {name: source[name] for name in _CHILD_ENV_ALLOWLIST if name in source}
    env.update({name: source[name] for name in settings.agent_cli_env_passthrough if name in source})
    return env


def _headless_profile(settings, *, windows=os.name == "nt"):
    """Resolve only the coordinator-configured native executable for the BYO CLI profile.

    The executable path comes from configuration alone: it is never taken from an API
    request, never resolved through PATH and never run through a shell.
    """
    if not settings.agent_cli_enabled:
        return None, None
    candidate = settings.agent_cli_executable.strip()
    if not candidate or "\x00" in candidate:
        return None, None
    try:
        executable = Path(candidate).expanduser()
        if not executable.is_absolute():
            return None, None
        executable = executable.resolve(strict=True)
    except (OSError, ValueError):
        return None, None
    if not executable.is_file() or (windows and executable.suffix.casefold() != ".exe"):
        return None, None
    runtime = HeadlessCliRuntime(str(executable), settings.agent_cli_args, env=_agent_cli_child_env(settings))
    return runtime, settings.agent_cli_profile


@dataclass(frozen=True)
class AgentRuntimeDecision:
    """The coordinator's one local-runtime choice, reused by every workspace and by `/v1/me`.

    Only the facts the GUI may show: an identifier, its kind, whether an executable resolved, the
    caps the composed research service actually enforces and, when nothing resolved, why. Never a
    path, argv, model name, environment value, token or session.
    """
    runtime: object | None
    profile: str | None
    kind: str | None
    max_minutes: int
    max_repairs: int
    unavailable_reason: str | None


def resolve_agent_runtime(settings) -> AgentRuntimeDecision:
    """Resolve the configured local agent runtime exactly once for one coordinator.

    Codex is consulted first and decides for itself whether it is enabled; the BYO CLI profile is
    composed only when Codex resolved nothing, and its caps are adopted only when it actually
    resolved an executable. With no authorized runtime at all the configured Codex caps stay in
    force, so the descriptor and every composed research service enforce the same numbers.
    """
    runtime, authorized_profile = _codex_profile(settings)
    max_minutes, max_repairs = settings.codex_max_minutes, settings.codex_max_repairs
    if runtime is None:
        headless_runtime, headless_profile = _headless_profile(settings)
        if headless_runtime is not None:
            runtime, authorized_profile = headless_runtime, headless_profile
            max_minutes, max_repairs = settings.agent_cli_max_minutes, settings.agent_cli_max_repairs
    if runtime is None:
        enabled = bool(settings.codex_cli_enabled or settings.agent_cli_enabled)
        return AgentRuntimeDecision(None, None, None, int(max_minutes), int(max_repairs),
                                    "not_resolved" if enabled else "disabled")
    return AgentRuntimeDecision(runtime, authorized_profile, "cli", int(max_minutes), int(max_repairs), None)


def build_kaggle_gate(project_root: Path, catalog_path: Path | None = None,
                      account_root: Path | None = None) -> KaggleLaunchGate:
    """Compose the local G1 policy/credential boundary without starting the app.

    ``project_root`` stays the source/bundle root. ``account_root`` optionally
    points the registry and credential files at a separate owner directory.
    """
    root=Path(project_root).resolve()
    data_dir=(Path(catalog_path).expanduser().resolve().parent if catalog_path else root/".runtime"/"platform")
    return KaggleLaunchGate(data_dir,root,account_root)


def kaggle_gate_status(project_root: Path, catalog_path: Path, account_root: Path | None = None) -> dict:
    from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory
    gate=build_kaggle_gate(project_root,catalog_path,account_root);result=gate.status()
    try:
        row=next((item for item in LocalKaggleAccountInventory(account_root or project_root).discover()
                  if item.get("account_ref")==result.get("account_ref")),{})
        gate.credential(result.get("account_ref"),row.get("username","") if isinstance(row,dict) else "")
        result["credential_ready"]=True
    except (OSError,ValueError,RuntimeError,TypeError):result["credential_ready"]=False
    return result


def configure_kaggle_gate(project_root: Path,catalog_path: Path,account_ref: str,*,max_runs: int=2,
                          max_runtime_seconds: int=900,max_package_bytes: int=1_000_000,
                          target_python: str|None=None,enable:bool=False,launch_authorized:bool=False,
                          account_root: Path | None = None) -> dict:
    from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory
    gate=build_kaggle_gate(project_root,catalog_path,account_root)
    row=next((item for item in LocalKaggleAccountInventory(account_root or project_root).discover()
              if item.get("account_ref")==account_ref),None)
    if not isinstance(row,dict) or not isinstance(row.get("username"),str):
        raise RuntimeError("The account must have a registered username in ignored accounts.json")
    gate.credential(account_ref,row["username"])
    result=gate.configure(account_ref,row["username"],enable=enable,launch_authorized=launch_authorized,max_runs=max_runs,
        max_runtime_seconds=max_runtime_seconds,max_package_bytes=max_package_bytes,target_python=target_python)
    result["credential_ready"]=True
    result["message"]=("Smoke policy saved disabled; no external launch is enabled" if not enable else
        "Exact G1-B policy enabled; this only permits the separately requested run through durable run/job/event intent")
    return result


def verify_kaggle_account(project_root: Path,catalog_path: Path,account_ref: str,
                          account_root: Path | None = None) -> dict:
    from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
    gate=build_kaggle_gate(project_root,catalog_path,account_root)
    row=next((item for item in LocalKaggleAccountInventory(account_root or project_root).discover()
              if item.get("account_ref")==account_ref),None)
    username=row.get("username") if isinstance(row,dict) else None
    if not username:raise RuntimeError("Register the intended username in ignored accounts.json before verification")
    credential=gate.credential(account_ref,username)
    client=KaggleSdkAccountClient(username,credential["api_token"])
    try:identity=client.identity()
    finally:client.close()
    result=gate.record_verified_identity(account_ref,username,credential["api_token"],
        identity.get("username"),identity.get("active") is True)
    result["message"]="Exact account token verified; no notebook was uploaded or launched"
    return result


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
    research: ResearchService
    tracking: TrackingService
    notion: NotionMirrorService
    notion_logs: NotionLogService
    notion_notes: NotionNotesService
    member_jobs: MemberJobService | None = None
    member_research: ResearchService | None = None


class _WorkspaceEvents:
    """Durable per-workspace event log writer, and nothing else.

    Composing a workspace runtime here would resolve the coordinator's agent runtime, open every
    store in the workspace and build the research service as a side effect of a domain event --
    including before the coordinator has taken its one runtime decision. Publishing needs the
    workspace's own event log, which `catalog.workspace_path` already creates and migrates.
    """

    def __init__(self, platform):
        self.platform = platform

    def publish(self, event: DomainEvent):
        platform = self.platform
        session = SQLiteSession(platform.catalog.workspace_path(event.workspace_id), event.workspace_id,
                                busy_timeout_ms=platform.settings.busy_timeout_ms)
        return EventStore(session).publish(event)


class Platform:
    """One local coordinator; only pinned, built-in local recipes execute in M2."""

    def __init__(self, settings):
        self.settings = settings
        self.catalog = Catalog(settings.catalog_path, busy_timeout_ms=settings.busy_timeout_ms)
        self.coordinator_lock = CoordinatorLock(self.catalog.data_dir / "coordinator.lock")
        self.workspaces = WorkspaceService(self.catalog, _WorkspaceEvents(self))
        self._initialized = False
        # Process-local member-CLI last-seen marks, keyed by (workspace_id, server-derived actor_id).
        # A liveness hint for the served coordinator only: no table, no worker registry, no lease.
        self.member_presence: dict[tuple[str, str], str] = {}
        # One runtime decision for this coordinator, resolved at most once: whichever comes first
        # -- the served startup freeze or a workspace composed before it -- decides, and every later
        # workspace and /v1/me reuse that exact immutable object instead of re-resolving.
        self._agent_runtime_decision: AgentRuntimeDecision | None = None
        self._agent_runtime_lock = Lock()
        project_root = Path(__file__).resolve().parents[2]
        self.project_root = project_root
        # Owner-configured registry/credential root; the gate and the inventory
        # must always resolve the same one. Source and bundles stay in the
        # project root and the isolated catalog/policy stay under data_dir.
        self.kaggle_account_root = Path(settings.kaggle_account_root or project_root).resolve()
        local_env = LocalNotebookEnv(project_root, self.catalog.data_dir / "artifacts")
        self.kaggle_gate = build_kaggle_gate(project_root,self.catalog.path,self.kaggle_account_root)
        self.kaggle_env = KaggleNotebookEnv(
            self.catalog.data_dir / "kaggle-packages",
            lambda account_ref: next((row for row in self.catalog.account_snapshots()
                                      if row.get("account_ref") == account_ref), None),
            lambda account_ref: self.kaggle_gate.credential(account_ref,
                next((row.get("username") for row in self.catalog.account_snapshots()
                      if row.get("account_ref") == account_ref), "")),
            remote_launch_enabled=self.kaggle_gate.status().get("enabled") is True,
            launch_gate=self.kaggle_gate,
        )
        self.notebook_env = NotebookEnvRouter({"local": local_env, "kaggle": self.kaggle_env})
        def refresh_account_quota(account_ref, username):
            credential=self.kaggle_gate.credential(account_ref,username)
            cookie_file=credential.get("cookie_file")
            if not cookie_file:
                raise RuntimeError("Complete the existing Kaggle web-session login for this exact account before refreshing quota")
            quota=refresh_quota(cookie_file,username)
            sessions=refresh_active_sessions(cookie_file,username)
            return {"quota":quota,"sessions":sessions,"sessions_observed_at":datetime.now(timezone.utc).isoformat()}
        self.accounts = AccountService(self.catalog, LocalKaggleAccountInventory(
            self.kaggle_account_root,identity_proof=self.kaggle_gate.identity_verified,
            quota_refresh=refresh_account_quota,
            launch_readiness=lambda account_ref: self.kaggle_gate.status(account_ref).get("ready") is True))
        # Durable per-workspace account grants plus the launch checker. Shared
        # (tailscale) mode authorizes every launch from the persisted run intent;
        # local and GitHub modes keep the existing no-checker seam.
        self.workspace_account_grants = WorkspaceAccountGrantStore(settings.catalog_path)
        self.coordinator_actor_id = coordinator_actor_id(settings)
        self.launch_access = (
            LaunchAccessPolicy(self.workspace_account_grants,
                               lambda workspace_id, actor_id: self.catalog.role(workspace_id, actor_id),
                               coordinator_actor_id=self.coordinator_actor_id)
            if settings.auth_mode == "tailscale" else None)
        self.workspace_accounts = WorkspaceAccountAccessService(
            self.workspace_account_grants,
            lambda workspace_id, actor_id: self.catalog.role(workspace_id, actor_id),
            self.catalog.account_snapshots,
            coordinator_actor_id=self.coordinator_actor_id,
            launch_readiness=lambda account_ref: self.kaggle_gate.status(account_ref).get("ready") is True)
        # Construction is inert. The SDK is only launched by an explicit
        # owner-created tracking.refresh job when this default-off flag is on.
        self.tracking_reader = WandbSdkProcessReader(enabled=settings.wandb_reader_enabled)
        self.tracking_readiness = self.tracking_reader.readiness()
        # The adapter holds only the process-memory token. It creates no HTTP
        # client until a durable Notion job enters its isolated worker lane.
        self.notion_transport = NotionHttpTransport(settings.notion_api_token)
        # The automatic log-delta producer stays off until a token is configured:
        # without one no integration job can succeed, so none is created.
        self._notion_configured = bool(settings.notion_api_token)
        self._notion_worker: Thread | None = None
        self._notion_worker_lock = Lock()
        # Rotation cursors and the per-workspace rate gate for the bounded
        # producer and the single lane. Small in-process ints/ids only: no durable
        # cursor, no new table and no new framework.
        self._notion_lane_rotation = 0
        self._notion_kind_cursor: dict[str, int] = {}
        self._notion_queue_rotation = 0
        self._notion_log_queue_at: dict[str, float] = {}
        self._tracking_worker: Thread | None = None
        self._tracking_worker_lock = Lock()
        self._account_workers: dict[str, Thread] = {}
        self._account_workers_lock = Lock()
        self._workers: dict[str, Thread] = {}
        self._workers_lock = Lock()
        self._cancel_workers:dict[str,Thread]={}
        self._cancel_workers_lock=Lock()
        self._remote_monitor_workers:dict[str,Thread]={}
        self._remote_monitor_queue:dict[str,tuple]={}
        self._remote_monitor_after:dict[str,float]={}
        self._remote_monitor_lock=Lock()
        self._stopping = False
        self.scheduler = CoordinatorScheduler(self._recover_interrupted_submissions, self._reconcile_expired_submissions, self._dispatch_jobs)

    def initialize(self):
        if self._initialized:
            return
        self.coordinator_lock.acquire()
        try:
            self.catalog.initialize()
            self.catalog.reset_account_refresh_claims()
            self.accounts.discover_local()
            for workspace_id in self.catalog.ready_workspace_ids():
                runtime = self.workspace(workspace_id)
                runtime.research.recover_interrupted()
                # No request in this process is running the stages of a pre-restart job, so every
                # still-outstanding member job (queued included) is quarantined for review in the
                # same transaction that records its event; terminal rows are never touched.
                if runtime.member_jobs is not None:
                    runtime.member_jobs.quarantine_on_startup(now=datetime.now(timezone.utc))
                runtime.tracking.recover_interrupted()
            if self.settings.auth_mode == "local":
                self.catalog.ensure_user(self.settings.local_user, self.settings.local_user)
            # Deterministic preseed so an authenticated cached GET never creates users.
            for login in self.settings.tailscale_allowed_logins:
                self.catalog.ensure_user(tailscale_actor_id(login), login)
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

    def freeze_agent_runtime(self) -> AgentRuntimeDecision:
        """Coordinator startup: take the one runtime decision every later call reuses.

        Idempotent and resolve-at-most-once. A workspace composed before startup (a fixture, a CLI
        bootstrap, any pre-serve use) has already taken the decision; startup reuses that exact
        immutable object rather than consulting a resolver again, so an already-composed workspace
        and `/v1/me` can never disagree about the runtime or the caps it enforces.
        """
        return self.agent_runtime

    @property
    def agent_runtime(self) -> AgentRuntimeDecision:
        """The one decision, resolved under the lock at most once for the whole process."""
        decision = self._agent_runtime_decision
        if decision is None:
            with self._agent_runtime_lock:
                decision = self._agent_runtime_decision
                if decision is None:
                    decision = resolve_agent_runtime(self.settings)
                    self._agent_runtime_decision = decision
        return decision

    def agent_runtime_descriptor(self) -> dict:
        """Plain allowlisted projection for `/v1/me`; owner_allowed is added by the API layer.

        A read path only: it projects the decision this process already captured and never
        resolves, probes, stats or composes anything. A coordinator that has not taken its decision
        (no startup, no workspace composed) reports the honest unconfigured state with the
        configured policy caps; a served coordinator freezes the decision before it serves, so this
        branch cannot describe a running one.
        """
        decision = self._agent_runtime_decision
        if decision is None:
            return {"profile": None, "kind": None, "configured": False,
                    "max_minutes": int(self.settings.codex_max_minutes),
                    "max_repairs": int(self.settings.codex_max_repairs),
                    "unavailable_reason": "not_resolved"
                    if (self.settings.codex_cli_enabled or self.settings.agent_cli_enabled)
                    else "disabled"}
        return {"profile": decision.profile, "kind": decision.kind,
                "configured": decision.runtime is not None,
                "max_minutes": decision.max_minutes, "max_repairs": decision.max_repairs,
                "unavailable_reason": decision.unavailable_reason}

    def member_status(self, workspace_id: str, actor_id: str, *, now: datetime | None = None) -> dict:
        """This one actor's own member-local state in one workspace; a pure read.

        It projects the process-local last-seen mark of exactly this (workspace, actor) pair and
        never another actor's, resolves no runtime, probes nothing, starts nothing, takes no lease
        and writes no row, event or mark. `connected` is that mark inside a short fixed window, so a
        restart (empty marks) honestly reports not connected.
        """
        stamp = self.member_presence.get((workspace_id, actor_id))
        moment = datetime.now(timezone.utc) if now is None else now
        connected = False
        if isinstance(stamp, str):
            try:
                connected = (moment - datetime.fromisoformat(stamp)).total_seconds() <= MEMBER_PRESENCE_TTL_SECONDS
            except ValueError:
                connected = False
        decision = self._agent_runtime_decision
        minutes, repairs = ((decision.max_minutes, decision.max_repairs) if decision is not None
                            else (int(self.settings.codex_max_minutes), int(self.settings.codex_max_repairs)))
        enabled = bool(self.settings.member_cli_enabled)
        # The shipped foreground command for this exact workspace. It carries no credential, no
        # session cookie and no CSRF token: the two values only that machine knows stay placeholders,
        # and the workspace id is the one this status was read for.
        command = ("python -m agent_platform.apps.cli --project <PROJECT_DIR> --api <API_URL> "
                   f"--workspace {workspace_id} member work --profile <LOCAL_PROFILE>")
        return {"enabled": enabled, "profile": MEMBER_LOCAL_PROFILE, "last_seen": stamp,
                "connected": connected, "max_minutes": minutes, "max_repairs": repairs,
                "hint": MEMBER_WORKER_HINT if enabled else "", "command": command if enabled else ""}

    def workspace(self, workspace_id):
        path = self.catalog.workspace_path(workspace_id)
        session = SQLiteSession(path, workspace_id, busy_timeout_ms=self.settings.busy_timeout_ms)
        events, jobs = EventStore(session), JobQueue(session)
        experiment_repo, run_repo = ExperimentRepository(session), RunRepository(session)
        experiments = ExperimentService(experiment_repo, events, session)
        runs = RunService(run_repo, experiments, jobs, events, session, launch_access=self.launch_access)
        collaboration = CollaborationService(CommentRepository(session), runs, events, session)
        workbench = WorkbenchStore(session)
        proposal_inputs=LocalResearchProposalInputs(self.catalog.data_dir/"research",
                                                   self.catalog.data_dir/"datasets")
        # One decision for the whole coordinator, resolved at most once: the resolvers are not
        # consulted again per workspace, so every research service shares one runtime instance and
        # one pair of owner-configured caps.
        decision=self.agent_runtime
        research = ResearchService(workspace_id, workbench, self.catalog.data_dir / "research",decision.runtime,
                                   authorized_profile=decision.profile,max_minutes_cap=decision.max_minutes,
                                   max_repair_cap=decision.max_repairs,proposal_inputs=proposal_inputs)
        bundles = LocalBundleStore(self.project_root, self.catalog.data_dir / "artifacts",proposal_inputs)
        execution = RunExecutionService(run_repo, jobs, events, session, workbench, bundles, self.notebook_env,
                                        proposal_validator=research, launch_access=self.launch_access)
        tracking = TrackingService(SQLiteTrackingCache(session), self.tracking_reader, self.tracking_readiness)
        notion = NotionMirrorService(workspace_id, SQLiteNotionMirrorStore(session, jobs), self.notion_transport, run_repo)
        # Same lane, same token, same workspace file: the log mirror is composed
        # from the workspace's own session, job queue and local log reader.
        notion_logs = NotionLogService(workspace_id, SQLiteNotionLogStore(session, jobs), self.notion_transport, workbench)
        # The same adapter also serves the read-only notes import; the notes port
        # declares no write method, so this composition adds no new capability.
        notion_notes = NotionNotesService(workspace_id, SQLiteNotionNotesStore(session, jobs),
                                          self.notion_transport,
                                          owner_probe=self._notion_owner_probe(workspace_id))
        # The member-local profile is one more ResearchService over the same workbench, artifact
        # root, proposal inputs and owner caps: the member stage jobs and this service share the
        # workspace session, and the runtime that carries them is composed only when the owner has
        # explicitly enabled the connector. With it disabled the service still exists, so an
        # explicit member-local request parks in WAITING_USER with the enable action instead of
        # falling back to any coordinator runtime.
        member_jobs_store = SqliteMemberJobsStore(session)
        member_jobs = MemberJobService(session, member_jobs_store)
        member_runtime = (MemberCliRuntime(workspace_id=workspace_id, requests=workbench,
                                           service=member_jobs, store=member_jobs_store)
                          if self.settings.member_cli_enabled else None)
        member_research = ResearchService(workspace_id, workbench, self.catalog.data_dir / "research",
                                          member_runtime, authorized_profile=MEMBER_LOCAL_PROFILE,
                                          max_minutes_cap=decision.max_minutes,
                                          max_repair_cap=decision.max_repairs,
                                          proposal_inputs=proposal_inputs)
        return WorkspaceRuntime(session, experiments, runs, collaboration, events, jobs, run_repo, workbench, execution, research, tracking, notion, notion_logs, notion_notes,
                              member_jobs, member_research)

    def _notion_owner_probe(self, workspace_id):
        """Read-only permission probe for one workspace: `actor_id -> bool`.

        It answers exactly the question the API asked when the import was queued:
        this actor is still an owner of this workspace and, in shared mode, is still
        the configured coordinator owner whose credential would be spent. It reads
        the catalog role only; it writes nothing, starts nothing and takes no lease.
        """
        def probe(actor_id):
            if not isinstance(actor_id, str) or not actor_id:
                return False
            try:
                if self.catalog.role(workspace_id, actor_id) != "owner":
                    return False
            except Exception:
                return False
            if self.settings.auth_mode == "tailscale":
                return bool(self.coordinator_actor_id) and actor_id == self.coordinator_actor_id
            return True
        return probe

    def close(self):
        self._stopping = True
        self.scheduler.stop()
        with self._workers_lock:
            workers = list(self._workers.values())
        with self._cancel_workers_lock:
            workers.extend(self._cancel_workers.values())
        with self._account_workers_lock:
            workers.extend(self._account_workers.values())
        with self._remote_monitor_lock:
            workers.extend(self._remote_monitor_workers.values())
        if self._notion_worker is not None:
            workers.append(self._notion_worker)
        if self._tracking_worker is not None:
            workers.append(self._tracking_worker)
        for worker in workers:
            worker.join(timeout=30 if worker is self._tracking_worker else 10)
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
                            if run.provider == "kaggle":
                                # The exact durable handle is enough to resume
                                # observation. Never turn an ACKED submission
                                # into a new submit claim on process restart.
                                self._queue_remote_monitor(runtime,run.id,saved.handle,None,
                                    saved.manifest_sha256,saved.bundle_ref,force=True)
                                continue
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
                for status in (RunStatus.STARTING,RunStatus.RUNNING,RunStatus.CANCEL_REQUESTED,RunStatus.SUBMISSION_UNCERTAIN):
                    for run in runtime.runs.list(status=status):
                        if run.provider!="kaggle":continue
                        saved=runtime.workbench.execution(run.id)
                        if saved and saved.handle:
                            self._queue_remote_monitor(runtime,run.id,saved.handle,None,saved.manifest_sha256,
                                saved.bundle_ref)
                # A run can be quarantined if the exact local process-tree
                # query is briefly unavailable during coordinator restart.
                # Reclaim that same intent only after a later adapter query
                # proves the exact attempt is running or has terminal evidence.
                for run in runtime.runs.list(status=RunStatus.SUBMISSION_UNCERTAIN):
                    saved=runtime.workbench.execution(run.id)
                    if not saved or not saved.handle:continue
                    if run.provider == "kaggle":
                        continue
                    observed=self.notebook_env.inspect(saved.handle)
                    if observed.state not in {"RUNNING","SUCCEEDED","FAILED","TIMED_OUT","CANCELLED"}:continue
                    reconciled=runtime.jobs.reconcile_submission(run.id)
                    if reconciled:self._spawn_monitor(runtime,run.id,saved.handle,reconciled,saved.manifest_sha256,saved.bundle_ref)
                for run_id in runtime.jobs.expired_submission_run_ids():
                    saved = runtime.workbench.execution(run_id)
                    run=runtime.runs.require(run_id)
                    if run.provider == "kaggle":
                        continue
                    if saved and saved.handle and self.notebook_env.inspect(saved.handle).state == "RUNNING":
                        continue
                    runtime.runs.reconcile_interrupted_submissions([run_id], include_starting=False)
            except Exception:
                logger.exception("Could not inspect expired submissions for workspace %s", workspace_id)

    def _queue_remote_monitor(self,runtime,run_id,handle,job,manifest_sha256,bundle_ref,*,force=False):
        with self._remote_monitor_lock:
            if self._stopping:return
            active=self._remote_monitor_workers.get(run_id)
            if active and active.is_alive():
                return
            pending=self._remote_monitor_queue.get(run_id)
            if pending is not None:
                # Preserve a useful adopted lease if a duplicate reconciliation
                # races with initial dispatch; never create a second monitor.
                if pending[2] is None and job is not None:
                    self._remote_monitor_queue[run_id]=(runtime,handle,job,manifest_sha256,bundle_ref)
                return
            now=time.monotonic()
            if not force and now<self._remote_monitor_after.get(run_id,0):return
            policy=self.notebook_env.monitor_policy(handle)
            delay=max(3.0,float(policy.initial_poll_seconds))
            self._remote_monitor_after[run_id]=now+delay
            self._remote_monitor_queue[run_id]=(runtime,handle,job,manifest_sha256,bundle_ref)
            self._fill_remote_monitor_slots_locked()

    def _fill_remote_monitor_slots_locked(self):
        if self._stopping:return
        self._remote_monitor_workers={key:thread for key,thread in self._remote_monitor_workers.items() if thread.is_alive()}
        for run_id in list(self._remote_monitor_queue):
            current=self._remote_monitor_workers.get(run_id)
            if current and current.is_alive():
                self._remote_monitor_queue.pop(run_id,None)
                continue
            if len(self._remote_monitor_workers)>=2:return
            runtime,handle,job,digest,bundle_ref=self._remote_monitor_queue.pop(run_id)
            thread=Thread(target=self._monitor_remote,args=(runtime,run_id,handle,job,digest,bundle_ref),
                name=f"ailab-kaggle-monitor-{run_id[-8:]}",daemon=False)
            self._remote_monitor_workers[run_id]=thread
            thread.start()

    def _monitor_remote(self,runtime,run_id,handle,job,digest,bundle_ref):
        try:
            runtime.execution.monitor(run_id,handle,job,digest,bundle_ref,lambda:self._stopping)
        finally:
            with self._remote_monitor_lock:
                if self._remote_monitor_workers.get(run_id) is current_thread():
                    self._remote_monitor_workers.pop(run_id,None)
                    self._remote_monitor_queue.pop(run_id,None)
                    try:
                        if runtime.runs.require(run_id).status.terminal:
                            self._remote_monitor_after.pop(run_id,None)
                    except Exception:pass
                self._fill_remote_monitor_slots_locked()

    def _process_submission(self,runtime,job):
        request=runtime.execution.execute_submission(job,lambda:self._stopping)
        if request:
            run_id,handle,digest,bundle_ref=request
            self._queue_remote_monitor(runtime,run_id,handle,None,digest,bundle_ref)

    def _dispatch_jobs(self):
        if self._stopping:return
        with self._remote_monitor_lock:self._fill_remote_monitor_slots_locked()
        # The bounded log-delta producer is local and non-blocking: it queues a
        # durable intent at most once per workspace per interval, never waits on
        # the lane or on HTTP, and cannot stop submit/cancel from being dispatched.
        self._queue_notion_log_deltas()
        # Tracking reads have one isolated lane so a slow optional SDK child
        # cannot consume submit/cancel worker capacity.
        with self._tracking_worker_lock:
            if self._tracking_worker is not None and not self._tracking_worker.is_alive():
                self._tracking_worker = None
            if self._tracking_worker is None:
                for workspace_id in self.catalog.ready_workspace_ids():
                    try:
                        tracking_runtime = self.workspace(workspace_id)
                        tracking_job = tracking_runtime.jobs.dequeue(kind="tracking.refresh")
                    except Exception:
                        continue
                    if tracking_job is None:
                        continue
                    worker = Thread(target=self._process_tracking_refresh, args=(tracking_runtime, tracking_job),
                                    name=f"ailab-tracking-{tracking_job.payload.get('local_run_id','')[-8:]}", daemon=False)
                    self._tracking_worker = worker
                    try:
                        worker.start()
                    except BaseException:
                        self._tracking_worker = None
                        try:
                            tracking_runtime.tracking.cache.fail_refresh(
                                tracking_job.payload.get("local_run_id", ""), tracking_job.id,
                                tracking_job.lease_token, "INTERRUPTED")
                            tracking_runtime.jobs.fail(tracking_job, "Tracking worker could not start", retry=False)
                        except Exception:
                            pass
                    break
        # Notion calls use a separate single-worker lane so API status reads,
        # local notebook submissions and cancellation never wait on HTTP. The lane
        # serves exactly the three known Notion kinds. The workspace it starts
        # scanning from advances past the workspace that actually claimed a job,
        # and each workspace keeps its own kind cursor that advances only when that
        # workspace really claimed a kind. A single global kind cursor would alias:
        # with three workspaces and three kinds every workspace would pin one fixed
        # kind forever, so a workspace with continuous metadata would never serve
        # its own log jobs. Both cursors are small ints under the existing lock.
        with self._notion_worker_lock:
            if self._notion_worker is not None and not self._notion_worker.is_alive():
                self._notion_worker = None
            if self._notion_worker is None:
                notion_workspaces = self.catalog.ready_workspace_ids()
                lane_start = self._notion_lane_rotation % len(notion_workspaces) if notion_workspaces else 0
                for offset in range(len(notion_workspaces)):
                    served = (lane_start + offset) % len(notion_workspaces)
                    workspace_id = notion_workspaces[served]
                    try:
                        notion_runtime = self.workspace(workspace_id)
                        notion_job = None
                        for kind in self._notion_kind_order(workspace_id):
                            notion_job = notion_runtime.jobs.dequeue(kind=kind)
                            if notion_job is not None:
                                break
                    except Exception:
                        continue
                    if notion_job is None:
                        continue
                    # Only a claimed kind moves either cursor.
                    self._notion_kind_cursor[workspace_id] = (
                        _NOTION_JOB_KINDS.index(notion_job.kind) + 1) % len(_NOTION_JOB_KINDS)
                    self._notion_lane_rotation = (served + 1) % len(notion_workspaces)
                    worker = Thread(
                        target=self._process_notion_job, args=(notion_runtime, notion_job),
                        name=f"ailab-notion-{notion_job.kind.rsplit('.', 1)[-1]}", daemon=False,
                    )
                    self._notion_worker = worker
                    try:
                        worker.start()
                    except BaseException:
                        self._notion_worker = None
                        try:
                            notion_runtime.jobs.fail(notion_job, "NOTION_WORKER_START_FAILED", retry=False)
                        except Exception:
                            pass
                    break
        with self._account_workers_lock:
            self._account_workers={key:value for key,value in self._account_workers.items() if value.is_alive()}
            account_slots=max(0,2-len(self._account_workers))
        while account_slots:
            job=self.catalog.claim_account_refresh()
            if job is None:break
            thread=Thread(target=self.accounts.process_job,args=(job,),name=f"ailab-account-refresh-{job['id'][-8:]}",daemon=False)
            with self._account_workers_lock:self._account_workers[job["id"]]=thread
            thread.start();account_slots-=1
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
                thread=Thread(target=self._process_submission,args=(runtime,job),name=f"ailab-run-{job.payload.get('run_id','')[-8:]}",daemon=False)
                with self._workers_lock:self._workers[job.id]=thread
                thread.start();available-=1

    def _notion_kind_order(self, workspace_id):
        """The kind preference order for one workspace, from that workspace's cursor.

        A per-workspace cursor is what stops the three-workspace/three-kind alias:
        with one shared cursor the workspace index and the kind index advance in
        lockstep, so each workspace would pin the same single kind forever and its
        log jobs would never win against a continuous metadata stream. Callers hold
        `_notion_worker_lock`; the cursor dict is guarded by that same lock.
        """
        start = self._notion_kind_cursor.get(workspace_id, 0) % len(_NOTION_JOB_KINDS)
        return _NOTION_JOB_KINDS[start:] + _NOTION_JOB_KINDS[:start]

    def _queue_notion_log_deltas(self):
        """Queue at most one workspace's changed log deltas per dispatch tick.

        Bounded three ways: one workspace per tick, one pass per workspace per
        `_NOTION_LOG_QUEUE_SECONDS`, and the producer's own ten-candidate limit.
        The pass is a short local read/queue in the workspace's own SQLite file: it
        opens no job scope, makes no provider call and creates no duplicate intent
        (an unsettled row is coalesced by the store). The starting workspace
        rotates every tick so one busy workspace cannot starve the others.
        """
        if self._stopping or not self._notion_configured:
            return
        try:
            notion_workspaces = self.catalog.ready_workspace_ids()
            if not notion_workspaces:
                return
            now = time.monotonic()
            with self._notion_worker_lock:
                start = self._notion_queue_rotation % len(notion_workspaces)
                self._notion_queue_rotation = (start + 1) % len(notion_workspaces)
            for offset in range(len(notion_workspaces)):
                workspace_id = notion_workspaces[(start + offset) % len(notion_workspaces)]
                with self._notion_worker_lock:
                    if now - self._notion_log_queue_at.get(workspace_id, float("-inf")) < _NOTION_LOG_QUEUE_SECONDS:
                        continue
                    # Claim the interval before the pass: a failing pass is still
                    # rate-gated, and the next tick tries the next workspace.
                    self._notion_log_queue_at[workspace_id] = now
                try:
                    self.workspace(workspace_id).notion_logs.queue_changed_logs(limit=_NOTION_LOG_QUEUE_LIMIT)
                except Exception:
                    logger.warning("Notion log delta queue pass failed for workspace %s; the coordinator tick continues",
                                   workspace_id)
                return
        except Exception:
            logger.warning("Notion log delta queue tick failed; other lanes continue")

    @staticmethod
    def _process_tracking_refresh(runtime, job):
        succeeded = runtime.tracking.process_job(job)
        try:
            if succeeded:
                runtime.jobs.ack(job)
            else:
                runtime.jobs.fail(job, "Bounded tracking refresh failed; inspect cached sync category", retry=False)
        except Exception:
            logger.warning("Tracking refresh settlement failed; restart recovery will quarantine its cache state")

    @staticmethod
    def _notion_service(runtime, kind):
        """The one service that owns this exact durable job kind, or nothing.

        An unknown kind is never guessed onto a service: the lane fails it closed
        without opening a job scope or reaching any transport.
        """
        if kind == _NOTION_LOG_KIND:
            return runtime.notion_logs
        if kind == _NOTION_NOTES_KIND:
            return runtime.notion_notes
        if kind in _NOTION_JOB_KINDS:
            return runtime.notion
        return None

    @classmethod
    def _process_notion_job(cls, runtime, job):
        service = cls._notion_service(runtime, job.kind)
        if service is None:
            try:
                runtime.jobs.fail(job, "NOTION_UNKNOWN_JOB", retry=False)
            except Exception:
                logger.warning("Unknown Notion job kind could not be settled")
            return
        remaining_lease = 0.0
        if job.leased_until is not None:
            remaining_lease = (job.leased_until - datetime.now(timezone.utc)).total_seconds()
        budget = min(_NOTION_JOB_MAX_SECONDS,
                     max(0.0, remaining_lease - _NOTION_JOB_FINALIZATION_MARGIN_SECONDS))
        scope_factory = getattr(service.transport, "job_scope", None)
        scope = scope_factory(budget) if scope_factory else nullcontext()
        with scope:
            outcome = service.process_job(job)
        try:
            if outcome.retry:
                runtime.jobs.fail(
                    job, outcome.category or "NOTION_RETRYABLE", retry=True,
                    retry_after_seconds=outcome.retry_after_seconds,
                )
            elif outcome.category:
                runtime.jobs.fail(job, outcome.category, retry=False)
            else:
                runtime.jobs.ack(job)
        except Exception:
            logger.warning("Notion job settlement failed; durable mirror state remains available for recovery")

    def _spawn_monitor(self,runtime,run_id,handle,job,manifest_sha256,bundle_ref):
        key="resume:"+run_id
        with self._workers_lock:
            if any(t.is_alive() and t.name==f"ailab-monitor-{run_id[-8:]}" for t in self._workers.values()):return
            thread=Thread(target=runtime.execution.monitor,args=(run_id,handle,job,manifest_sha256,bundle_ref,lambda: self._stopping),name=f"ailab-monitor-{run_id[-8:]}",daemon=False)
            self._workers[key]=thread;thread.start()
