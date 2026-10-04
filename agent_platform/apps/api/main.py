from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import inspect
import json
import logging
from pathlib import Path
import re
import sqlite3
import hashlib
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.application.research_execution_reports import ResearchExecutionReports, parse_execution_cursor
from agent_platform.execution.bundle import RECIPES, load_verified, sha256
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import ApplicationError, ConflictError, NotFoundError, PermissionDeniedError
from agent_platform.ports.member_jobs import MEMBER_LOCAL_PROFILE


# The only log-mirror fields any response may carry. The durable row also holds the
# pinned batch, its digest and the owner's recovery reason: those are deliberately
# absent here, so no projection can echo them by accident.
_NOTION_LOG_STATUS_FIELDS = (
    "run_id", "state", "enabled", "binding_version", "log_binding_version", "page_id",
    "toggle_block_id", "toggle_phase", "acknowledged_through", "pending",
    "pending_first_sequence", "pending_last_sequence", "pending_phase", "retained_from",
    "retained_to", "local_newer", "error_category", "required_action", "updated_at",
)


def _notion_log_projection(status: dict) -> dict:
    """Allowlisted view of one cached log-mirror status; never the pinned payload."""
    return {field: status.get(field) for field in _NOTION_LOG_STATUS_FIELDS}


# The only imported team-notes fields any response may carry. The durable row also
# holds the observation digest, the platform-revision baseline and the raw conflict
# references: those stay inside the workspace file, so no projection can echo them.
_NOTION_NOTES_STATUS_FIELDS = (
    "run_id", "state", "enabled", "binding_version", "remote_page_id", "current_revision",
    "current_source", "current_complete", "current_truncated", "current_text", "current_chars",
    "partial_revision", "partial_reason", "partial_text", "observed_at", "page_last_edited_time",
    "page_editor_id", "notes_author", "platform_changed_since_observation", "conflict",
    "error_category", "required_action", "updated_at", "job_id",
)
_NOTION_NOTES_REVISION_FIELDS = (
    "revision", "source", "complete", "truncated", "text", "text_chars", "mentions",
    "partial_reason", "observed_at", "page_last_edited_time", "page_editor_id",
)


def _notion_notes_projection(status: dict) -> dict:
    """Allowlisted view of one cached team-notes status; never a stored digest."""
    return {field: status.get(field) for field in _NOTION_NOTES_STATUS_FIELDS}


def _notion_notes_history(history: dict) -> dict:
    """Allowlisted view of one bounded page of observed team-notes revisions."""
    return {
        "run_id": history.get("run_id"),
        "after_revision": history.get("after_revision"),
        "limit": history.get("limit"),
        "revisions": [{field: item.get(field) for field in _NOTION_NOTES_REVISION_FIELDS}
                      for item in history.get("revisions", [])],
    }


# The log-mirror commands carry no fields: a sync is empty, a confirmation is one
# bounded reason. Both are read here through one small bounded reader so no route
# can be made to buffer an unbounded body, and so no validation error can echo a
# submitted value back.
_NOTION_LOG_BODY_LIMIT = 4096
_NOTION_LOG_REASON_ERROR = "A single bounded recovery reason of 1-200 characters is required"
_NOTION_LOG_EMPTY_ERROR = "This command accepts an absent or empty JSON object body only"


async def _notion_log_body(request: Request) -> bytes | None:
    """The raw command body, capped; None when there is none. Errors are static."""
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > _NOTION_LOG_BODY_LIMIT:
        raise HTTPException(status_code=413, detail="Request body is too large")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _NOTION_LOG_BODY_LIMIT:
            raise HTTPException(status_code=413, detail="Request body is too large")
        chunks.append(chunk)
    raw = b"".join(chunks).strip()
    return raw or None


async def _notion_log_empty_command(request: Request) -> None:
    """The sync command carries no fields: absent or `{}`, nothing else."""
    raw = await _notion_log_body(request)
    if raw is None:
        return
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail=_NOTION_LOG_EMPTY_ERROR)
    if payload != {}:
        raise HTTPException(status_code=400, detail=_NOTION_LOG_EMPTY_ERROR)


async def _notion_log_reason(request: Request) -> str:
    """Read the one bounded field this path accepts, with static errors only.

    The body is not validated by a model, so a raw or credential-shaped reason can
    never be echoed back by a validation error; the service re-checks the raw value
    (bounds, control characters, credential shape) before recording it.
    """
    raw = await _notion_log_body(request)
    if raw is not None:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
    else:
        payload = None
    reason = payload.get("reason") if isinstance(payload, dict) and set(payload) == {"reason"} else None
    if not isinstance(reason, str) or not 1 <= len(reason) <= 200:
        raise HTTPException(status_code=400, detail=_NOTION_LOG_REASON_ERROR)
    return reason


def _same_launch_intent(prior, *, actor_id, experiment_id, body):
    """Validate a replayed request against the stored run and its immutable snapshot.

    Only persisted fields are trusted. ``notes`` are deliberately not compared here: the run
    row's notes stay mutable through the append-note endpoint, so the original intent is
    validated by the existing RunService intent hash over the request body instead. Knobs the
    caller left unset (or sent as null) fall back to the stored immutable defaults, so an
    identical retry is never turned into a conflict.
    """
    spec = prior.spec_snapshot if isinstance(prior.spec_snapshot, dict) else {}
    execution = spec.get("execution_spec") if isinstance(spec.get("execution_spec"), dict) else {}
    if (prior.experiment_id != experiment_id or prior.requested_by != actor_id
            or prior.provider != body.provider or prior.account_ref != body.account_ref
            or prior.accelerator != body.accelerator):
        return False
    provided = body.model_fields_set
    if ("task_subtype" in provided and body.task_subtype is not None
            and execution.get("task_subtype") != body.task_subtype):
        return False
    if ("preflight" in provided and body.preflight is not None
            and execution.get("preflight") is not body.preflight):
        return False
    config = execution.get("config") if isinstance(execution.get("config"), dict) else {}
    if "steps" in provided and body.steps is not None and config.get("steps") != body.steps:
        return False
    return not ("seed" in provided and body.seed is not None and config.get("seed") != body.seed)
from .auth import Actor, GitHubIdentity, actor, router as auth_router
from .schemas import AskCreate, AccountRefreshCreate, CommentCreate, ExperimentCreate, KaggleCustomConfigure, MemberGrant, NotionConfigure, NotionInitialize, NotionSync, ResearchProposalRunCreate, ResumeCreate, RunCreate, TrackingBindCreate, WorkspaceConfigUpdate, WorkspaceCreate

logger = logging.getLogger(__name__)


def event_frame(event):
    return f"id: {event.sequence}\nevent: update\ndata: {json.dumps(jsonable_encoder(event), ensure_ascii=False)}\n\n"


def _is_machine_owner(settings, actor_id: str) -> bool:
    """Global (machine-level) ownership, resolved only from the configured identity.

    Never inferred from a client-supplied actor prefix or request body: in shared mode it is the
    configured coordinator owner, in local mode the configured local user, and GitHub keeps the
    global inventory closed because its transitional session has no configured owner.
    """
    if settings.auth_mode == "local":
        return actor_id == settings.local_user
    if settings.auth_mode == "tailscale":
        return bool(settings.tailscale_owner_login) and actor_id == tailscale_actor_id(settings.tailscale_owner_login)
    return False


def _can_create_workspace(settings, actor_id: str) -> bool:
    """Mirror the real provisioning route: shared mode adds the coordinator check, others do not."""
    if settings.auth_mode == "tailscale":
        return _is_machine_owner(settings, actor_id)
    return True


def _member_worker_connected(platform, workspace_id: str, actor_id: str, member_owned: bool):
    """This actor's own live member-connector presence, read only for a member-local request.

    A pure read of the process-local mark for exactly this (workspace, actor) pair: it resolves no
    runtime, launches nothing and writes nothing. `False` parks the request before any stage job
    exists; for every other profile the admission question does not exist and stays unanswered.
    """
    if not member_owned:
        return None
    return platform.member_status(workspace_id, actor_id)["connected"]


def _research_for(runtime, profile: str):
    """One explicit agent profile selects one research service, or nothing changes.

    The member-local profile is served only by the workspace's member-local research service: there
    is no fallback to the coordinator's runtime, so a member request can never spend a coordinator
    CLI. The second answer says whether this is that member-owned service, which is what keeps the
    coordinator's shared-credential owner rule off a stage the member's own machine runs.
    """
    if profile == MEMBER_LOCAL_PROFILE:
        return runtime.member_research, True
    return runtime.research, False


from agent_platform.apps.api.member_jobs import router as member_jobs_router  # noqa: E402


def create_app(*, platform=None, settings=None, github_identity=None):
    @asynccontextmanager
    async def lifespan(app):
        owns_platform = platform is None
        current = platform or Platform(settings or Settings.from_env())
        try:
            # Coordinator startup freezes the one local-runtime decision; the served process then
            # only reads it (/v1/me) and reuses it for every workspace. A GET never resolves.
            current.freeze_agent_runtime()
            current.initialize()
            app.state.platform = current
            app.state.github_identity = github_identity or GitHubIdentity(current.settings)
            yield
        finally:
            if owns_platform:
                current.close()

    app = FastAPI(title="AI Experiment Workspace", version="0.2.0", lifespan=lifespan)
    if platform is not None:
        current_settings = platform.settings
    else:
        current_settings = settings
        if current_settings is None:
            current_settings = Settings.from_env()
    public_host = urlsplit(current_settings.public_url).hostname if current_settings else None
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[
        "127.0.0.1", "localhost", "::1", *([public_host] if public_host else []),
    ])
    origins = [current_settings.public_url] if current_settings else []
    if current_settings is None or current_settings.auth_mode == "local":
        origins += ["http://127.0.0.1:8780", "http://127.0.0.1:5173", "http://localhost:5173"]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["Content-Type", "X-AI-Lab-CSRF", "Idempotency-Key"])
    app.include_router(auth_router())
    app.include_router(member_jobs_router())
    frontend = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="ui-assets")
    if (frontend / "fonts").is_dir():
        app.mount("/fonts", StaticFiles(directory=frontend / "fonts"), name="ui-fonts")

    def scoped(request, workspace_id, who, *, write=False, owner=False):
        current = request.app.state.platform
        role = current.catalog.authorize(workspace_id, who.id, write=write, owner=owner)
        return current.workspace(workspace_id), role

    @app.exception_handler(ApplicationError)
    async def application_error(_, exc):
        if isinstance(exc, NotFoundError):
            status, category = 404, "NOT_FOUND"
        elif isinstance(exc, PermissionDeniedError):
            status, category = 403, "PERMISSION_DENIED"
        elif isinstance(exc, ConflictError):
            status, category = 409, "CONFLICT"
        else:
            status, category = 400, "APPLICATION_ERROR"
        return JSONResponse(status_code=status, content={"error": str(exc), "category": category})

    @app.exception_handler(ValueError)
    async def validation_error(_, exc):
        return JSONResponse(status_code=400, content={"error": str(exc), "category": "VALIDATION"})

    @app.exception_handler(sqlite3.Error)
    async def database_error(_, exc):
        logger.error("Database operation failed", exc_info=exc)
        return JSONResponse(status_code=503, content={
            "error": "Local database is busy or unavailable; retry after checking coordinator health",
            "category": "DATABASE_UNAVAILABLE",
        })

    @app.get("/")
    def root():
        if (frontend / "index.html").is_file():
            return FileResponse(frontend / "index.html", headers={"Cache-Control": "no-cache"})
        return {"service": "AI Experiment Workspace", "docs": "/docs", "checkpoint": "M1"}

    @app.get("/health")
    def health(request: Request):
        current = request.app.state.platform
        current.catalog.ping()
        return {"status": "ok", "persistence": "sqlite3", "auth_mode": current.settings.auth_mode,
                "coordinator_lock": "held", "scheduler_running": current.scheduler.running,
                "execution_enabled": True, "execution": "local recipes only",
                "team_access_needs_live_validation": True}

    @app.get("/v1/workspaces/{workspace_id}/health")
    def workspace_health(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
        runtime, _ = scoped(request, workspace_id, who, owner=True)
        accounts = (
            current.accounts.health_snapshot()
            if current.settings.auth_mode == "local"
            else {"status": "unavailable", "reason": "Local account health is not available in team mode"}
        )
        return jsonable_encoder({
            "workspace_id": workspace_id,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "coordinator": current.scheduler.health_snapshot(),
            "jobs": runtime.jobs.counts_by_state(),
            "accounts": accounts,
            # This caller's own member-local state only: a pure read of the process-local mark.
            "member_cli": current.member_status(workspace_id, who.id),
        })

    @app.get("/v1/workspaces/{workspace_id}/member-status")
    def member_status(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        """This caller's own member-connector state in this workspace, and nothing else.

        Workspace health is owner-only, so a member who runs the connector cannot read their own
        state there. This route answers exactly that question for the caller: their own (workspace,
        actor) presence mark plus the local settings behind it. It is a pure read -- no runtime is
        resolved, nothing is probed, started or written -- it exposes no other actor's state and no
        coordinator diagnostics, and it grants nothing: claiming a stage and reporting a result keep
        the existing member-job authorization unchanged.
        """
        current = request.app.state.platform
        scoped(request, workspace_id, who)
        return jsonable_encoder(current.member_status(workspace_id, who.id))

    def require_machine_owner(current, who):
        """Coordinator-scoped privileges never follow workspace membership.

        A member who creates their own workspace owns that workspace, but is never the
        coordinator owner.
        """
        settings = current.settings
        if _is_machine_owner(settings, who.id):
            return
        if settings.auth_mode == "local":
            raise HTTPException(status_code=403, detail="Coordinator administration is local-owner-only")
        if settings.auth_mode == "tailscale":
            raise HTTPException(status_code=403,
                                detail="Coordinator administration is limited to the configured coordinator owner")
        raise HTTPException(status_code=403,detail="Kaggle account inventory is local-owner-only until workspace account grants are implemented")

    def require_workspace_provisioner(current, who):
        """Shared mode is coordinator-managed: only the configured coordinator owner creates spaces.

        Workspace ownership alone never authorises space creation, and nothing here transfers or
        promotes ownership. Per-workspace resource grants are storage-only so far (catalog schema 4
        holds the table, no route reads it), and there is no owner-transfer mechanism, so a
        member-created space would be stranded with no actor able to configure it. Local and GitHub
        modes keep their existing behaviour.
        """
        if current.settings.auth_mode == "tailscale":
            require_machine_owner(current, who)

    def require_shared_credential_owner(current, who):
        """Temporary safe restriction until per-workspace resource grants are implemented.

        Every path that spends a globally configured private resource -- a provider account and
        its budget, local execution, workspace workload configuration, or a shared
        Notion/W&B credential -- is limited to the configured coordinator owner. Ordinary idea
        requests, comments, notes, scoped reads and cancelling your own run stay open to members.
        """
        if current.settings.auth_mode == "tailscale":
            require_machine_owner(current, who)

    @app.get("/v1/accounts")
    def list_accounts(request: Request, who: Actor = Depends(actor)):
        current=request.app.state.platform;require_machine_owner(current,who)
        # Cached SQLite snapshots only; never authenticates or calls Kaggle from a read path.
        return jsonable_encoder(current.accounts.list())

    @app.get("/v1/workspaces/{workspace_id}/accounts")
    def workspace_accounts(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        """Scoped read for members and viewers: granted accounts plus server capabilities."""
        scoped(request, workspace_id, who)
        return jsonable_encoder(request.app.state.platform.workspace_accounts.workspace_accounts(workspace_id, who.id))

    @app.post("/v1/workspaces/{workspace_id}/accounts/{account_ref}/grant", status_code=201)
    def grant_workspace_account(workspace_id: str, account_ref: str, request: Request, who: Actor = Depends(actor)):
        """Coordinator owner and workspace owner only, checked before any snapshot read."""
        current = request.app.state.platform
        current.workspace_accounts.require_admin(workspace_id, who.id)
        require_machine_owner(current, who)
        return jsonable_encoder(current.workspace_accounts.grant(workspace_id, who.id, account_ref))

    @app.post("/v1/workspaces/{workspace_id}/accounts/{account_ref}/revoke")
    def revoke_workspace_account(workspace_id: str, account_ref: str, request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
        current.workspace_accounts.require_admin(workspace_id, who.id)
        require_machine_owner(current, who)
        return jsonable_encoder(current.workspace_accounts.revoke(workspace_id, who.id, account_ref))

    @app.get("/v1/accounts/discovery")
    def account_discovery_status(request: Request, who: Actor = Depends(actor)):
        current=request.app.state.platform;require_machine_owner(current,who)
        return jsonable_encoder(current.accounts.discovery_status())

    @app.post("/v1/accounts/refresh", status_code=202)
    def refresh_account(body: AccountRefreshCreate, request: Request, who: Actor = Depends(actor)):
        current=request.app.state.platform;require_machine_owner(current,who)
        job_id = current.accounts.request_refresh(body.account_ref)
        return {"id": job_id, "account_ref": body.account_ref, "state": "pending"}

    @app.get("/v1/accounts/refresh")
    def list_account_refresh_jobs(request: Request, limit: int=Query(default=50,ge=1,le=100), who: Actor = Depends(actor)):
        current=request.app.state.platform;require_machine_owner(current,who)
        return jsonable_encoder(current.accounts.refresh_jobs(limit))

    @app.get("/v1/accounts/refresh/{job_id}")
    def account_refresh_status(job_id: str, request: Request, who: Actor = Depends(actor)):
        current=request.app.state.platform;require_machine_owner(current,who)
        job = current.accounts.refresh_job(job_id)
        if job is None:
            raise NotFoundError("Account refresh job not found")
        return jsonable_encoder(job)

    @app.get("/v1/kaggle/custom")
    def kaggle_custom_status(request: Request, account_ref: str | None = Query(default=None, max_length=128),
                             who: Actor = Depends(actor)):
        """The saved owner-declared custom allowance, exactly as the adapter reports it.

        Machine-owner-only, like every other account path, and a pure read: no client, credential or
        vendor call, and the status is never a permission by itself -- `ready` is what the approval
        route requires.
        """
        current = request.app.state.platform
        require_machine_owner(current, who)
        return jsonable_encoder(current.kaggle_gate.custom_status(account_ref))

    @app.post("/v1/kaggle/custom")
    def kaggle_custom_configure(body: KaggleCustomConfigure, request: Request, who: Actor = Depends(actor)):
        """One explicit owner action that saves the disabled-or-authorized custom allowance.

        The body maps one-to-one onto the adapter's validated inputs and is passed through untouched;
        the adapter owns every bound and refusal, so no ceiling is restated here. The adapter's own
        refusal message is returned verbatim, and nothing about the account is probed or called.
        """
        current = request.app.state.platform
        require_machine_owner(current, who)
        configure = current.kaggle_gate.configure_custom
        arguments = {
            "allowed_recipes": list(body.allowed_recipes), "target_python": body.target_python,
            "enable": body.enable, "launch_authorized": body.launch_authorized, "max_runs": body.max_runs,
            "max_runtime_seconds": body.max_runtime_seconds, "max_package_bytes": body.max_package_bytes,
            "max_input_bytes": body.max_input_bytes, "max_output_bytes": body.max_output_bytes}
        if body.accelerator is not None:
            # Stated explicitly, so it is passed explicitly -- but only where the composed adapter
            # actually declares it, because silently dropping a stated accelerator would be a lie.
            if "accelerator" not in inspect.signature(configure).parameters:
                raise HTTPException(status_code=422, detail="This coordinator's Kaggle adapter cannot set an "
                                                           "accelerator yet; configure it without one")
            arguments["accelerator"] = body.accelerator
        try:
            result = configure(body.account_ref, body.username, **arguments)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return jsonable_encoder(result)

    @app.get("/v1/me")
    def me(request: Request, who: Actor = Depends(actor)):
        platform = request.app.state.platform
        return {"id": who.id, "csrf_token": who.csrf_token, "mode": platform.settings.auth_mode,
                # The one coordinator runtime decision, resolved at startup and reused by every
                # workspace. owner_allowed is the existing machine-owner rule for this actor; the
                # projection carries no path, argv, model, env, token or session and performs no
                # probe, write or research call.
                "runtime": {**platform.agent_runtime_descriptor(),
                            "owner_allowed": _is_machine_owner(platform.settings, who.id)},
                "capabilities": {"can_admin_accounts": _is_machine_owner(platform.settings, who.id),
                                 "can_create_workspace": _can_create_workspace(platform.settings, who.id)},
                # Whether this coordinator serves the member-local profile at all. No actor's
                # last-seen mark, stage job or workspace state is exposed here.
                "member_cli_enabled": bool(platform.settings.member_cli_enabled)}

    @app.get("/v1/workspaces")
    def list_workspaces(request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
        return [
            {**jsonable_encoder(workspace), "role": role}
            for workspace, role in current.catalog.visible_workspaces_with_roles(who.id)
        ]

    @app.post("/v1/workspaces", status_code=201)
    def create_workspace(body: WorkspaceCreate, request: Request, who: Actor = Depends(actor)):
        require_workspace_provisioner(request.app.state.platform, who)
        created = jsonable_encoder(request.app.state.platform.workspaces.create(
            name=body.name, slug=body.slug, description=body.description, actor_id=who.id,
        ))
        return {**created, "role": "owner"}

    @app.post("/v1/workspaces/{workspace_id}/provision")
    def recover_provision(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
        # Machine ownership is checked first, so a plain member is refused before any workspace
        # lookup and the response cannot disclose whether another workspace exists. An existing
        # workspace owner is still required on top of it, and a non-member sees the same not-found
        # answer as an unknown identifier.
        require_workspace_provisioner(current, who)
        current.catalog.authorize(workspace_id, who.id, owner=True)
        current.catalog.provision(workspace_id)
        return {"workspace_id": workspace_id, "state": "READY"}

    @app.post("/v1/workspaces/{workspace_id}/members", status_code=201)
    def grant_member(workspace_id: str, body: MemberGrant, request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
        current.catalog.grant(workspace_id, who.id, body.user_id, body.role)
        return {"user_id": body.user_id, "role": body.role}

    @app.post("/v1/workspaces/{workspace_id}/experiments", status_code=201)
    def create_experiment(workspace_id: str, body: ExperimentCreate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        require_shared_credential_owner(request.app.state.platform, who)
        if body.base_experiment_id:
            rt.experiments.require(body.base_experiment_id)
        values = body.model_dump(exclude={"code_ref", "notebook_path"})
        with rt.session.transaction():
            experiment = rt.experiments.create(workspace_id=workspace_id, actor_id=who.id, **values)
            if body.code_ref or body.notebook_path:
                experiment = rt.experiments.attach_code(
                    experiment.id, code_ref=body.code_ref, notebook_path=body.notebook_path, actor_id=who.id,
                )
        return jsonable_encoder(experiment)

    @app.get("/v1/workspaces/{workspace_id}/experiments")
    def list_experiments(workspace_id: str, request: Request, limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.experiments.list(workspace_id, limit=limit))

    @app.get("/v1/workspaces/{workspace_id}/config")
    def get_workspace_config(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return rt.workbench.config()

    @app.put("/v1/workspaces/{workspace_id}/config")
    def put_workspace_config(workspace_id: str, body: WorkspaceConfigUpdate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return rt.workbench.save_config(body.model_dump())

    @app.get("/v1/workspaces/{workspace_id}/notion")
    def get_notion_mirror(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.notion.status())

    @app.put("/v1/workspaces/{workspace_id}/notion")
    def configure_notion_mirror(workspace_id: str, body: NotionConfigure, request: Request,
                                who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return jsonable_encoder(rt.notion.configure(body.parent_page_id))

    @app.post("/v1/workspaces/{workspace_id}/notion/initialize", status_code=202)
    def initialize_notion_mirror(workspace_id: str, body: NotionInitialize, request: Request,
                                 who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return jsonable_encoder(rt.notion.initialize(confirm_absent=body.confirm_absent))

    @app.post("/v1/workspaces/{workspace_id}/notion/sync", status_code=202)
    def sync_notion_mirror(workspace_id: str, body: NotionSync, request: Request,
                           who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return jsonable_encoder(rt.notion.request_sync(confirm_absent_run_id=body.confirm_absent_run_id))

    @app.post("/v1/workspaces/{workspace_id}/requests", status_code=202)
    def create_request(workspace_id: str, body: AskCreate, request: Request, background: BackgroundTasks,
                       idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=160),
                       who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        profile = body.agent_profile.strip()
        service, member_owned = _research_for(rt, profile)
        runtime_kind = body.runtime_kind or (
            "cli" if member_owned or profile == "codex-local"
            or service.selects_authorized_runtime(profile, "cli") else "")
        # A member-local stage is spent on the member's own machine, so the coordinator's
        # shared-credential owner rule does not apply to it; every coordinator runtime keeps it.
        if not member_owned and service.selects_authorized_runtime(profile, runtime_kind):
            require_shared_credential_owner(request.app.state.platform, who)
        result=service.submit(who.id, body.text, body.task_kind, profile,
            runtime_kind=runtime_kind, endpoint=body.endpoint, credential_env=body.credential_env,
            budget=body.budget, autonomy=body.autonomy, baseline_id=body.baseline_id,
            data_spec=body.data_spec, evaluation=body.evaluation,idempotency_key=idempotency_key,
            member_worker_connected=_member_worker_connected(request.app.state.platform, workspace_id, who.id, member_owned))
        replay=result.pop("_idempotent_replay",False)
        if result.get("status")=="PENDING" and not replay:
            background.add_task(service.run_fixture_or_authorized,result["id"])
        return result

    @app.get("/v1/workspaces/{workspace_id}/requests")
    def list_requests(workspace_id: str, request: Request, limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.workbench.list_requests(limit))

    @app.get("/v1/workspaces/{workspace_id}/requests/{request_id}")
    def get_request(workspace_id: str, request_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.workbench.get_request(workspace_id,request_id))

    @app.get("/v1/workspaces/{workspace_id}/requests/{request_id}/executions")
    def request_executions(workspace_id: str, request_id: str, request: Request,
                           reference_run_id: str | None = Query(None, max_length=120),
                           after: str | None = Query(None, max_length=200),
                           limit: int = Query(25, ge=1, le=100),
                           who: Actor = Depends(actor)):
        """Measured structured facts about the runs approved from one request.

        Strictly read-only: it is derived from the persisted run rows whose
        frozen provenance pins this request plus their collected evidence. The
        request's own proposal report and stages are returned unchanged, and no
        provider, agent, job, event or database write can happen here. An
        unknown or cross-workspace reference run is a 404 before any detail.
        """
        rt, _ = scoped(request, workspace_id, who)
        try:
            cursor = parse_execution_cursor(after)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        report = ResearchExecutionReports(workspace_id, rt.workbench, rt.run_repository, rt.workbench).build(
            request_id, reference_run_id=reference_run_id, after=cursor, limit=limit)
        return jsonable_encoder(report)

    @app.post("/v1/workspaces/{workspace_id}/requests/{request_id}/run", status_code=202)
    def approve_proposal_run(workspace_id: str, request_id: str, body: ResearchProposalRunCreate, request: Request,
                             idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=160),
                             who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        if not idempotency_key or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", idempotency_key):
            raise HTTPException(status_code=422, detail="An explicit idempotency key is required for proposal approval")
        proposal = rt.workbench.get_request(workspace_id, request_id)
        experiment = rt.experiments.require(proposal.get("baseline_id", ""))
        if experiment.workspace_id != workspace_id:
            raise NotFoundError("Pinned baseline experiment not found in this workspace")
        # The two lines above are the approval authority: this caller is a workspace owner and is
        # the shared machine owner, so it may approve another member's frozen proposal. The request's
        # recorded author is never rewritten; the pin records who actually approved.
        prior = rt.run_repository.find_by_request_key(idempotency_key)
        if prior is not None:
            # A lost response must replay the run this key already produced, and it must do so before
            # any allowance is read: one approved spend may have consumed the only remaining run, so
            # asking the policy again would refuse a key that was already accepted. The stored run is
            # the intent authority -- same actor, workspace, experiment, frozen request and pinned
            # diff, and exactly the selectors this body asks for.
            saved = prior.spec_snapshot.get("execution_spec") if isinstance(prior.spec_snapshot, dict) else None
            frozen = saved.get("research_proposal") if isinstance(saved, dict) else None
            if not isinstance(frozen, dict) or not isinstance(frozen.get("remote_target"), (dict, type(None))):
                raise ConflictError("The stored run has no immutable intent snapshot to replay")
            exact = (prior.requested_by == who.id and prior.workspace_id == workspace_id
                     and prior.experiment_id == experiment.id and frozen.get("request_id") == request_id
                     and frozen.get("diff_sha256") == proposal.get("diff_sha256")
                     and prior.provider == body.provider and prior.account_ref == body.account_ref)
            target = frozen.get("remote_target") or {}
            if body.accelerator is not None and body.accelerator != prior.accelerator:
                exact = False
            if prior.provider == "kaggle" and target.get("accelerator") != prior.accelerator:
                exact = False
            if not exact:
                raise ConflictError("Idempotency key reused for a different approval intent")
            return jsonable_encoder(rt.runs.launch(
                experiment.id, provider=prior.provider, actor_id=who.id, account_ref=prior.account_ref,
                accelerator=prior.accelerator, request_key=idempotency_key, execution_spec=dict(saved)))
        remote_target = None
        if body.provider == "kaggle":
            # The saved allowance decides everything: its readiness, its accelerator and its bounds.
            # The body only selects an account, and a selector the allowance does not declare is
            # refused rather than substituted.
            if not body.account_ref:
                raise HTTPException(status_code=422,
                                    detail="A custom Kaggle approval needs the exact account reference it spends")
            status = request.app.state.platform.kaggle_gate.custom_status(body.account_ref)
            if status.get("ready") is not True:
                raise HTTPException(status_code=409, detail="This account's custom Kaggle allowance is not "
                                                           f"ready for a launch: {status.get('reason')}")
            declared = status.get("accelerator")
            if body.accelerator is not None and body.accelerator != declared:
                raise HTTPException(status_code=422, detail=f"This allowance declares the {declared} device; "
                                                           f"it cannot be approved for {body.accelerator}")
            # The accelerator and the policy digest are frozen with the approval, so the runner gets
            # the device it understands and an edited allowance cannot be adopted by a queued attempt.
            remote_target = {"provider": "kaggle", "python": status["target_python"], "accelerator": declared,
                             "policy_sha256": status["policy_sha256"],
                             "timeout_seconds": status["max_runtime_seconds"],
                             "max_output_bytes": status["max_output_bytes"],
                             "account_ref": status["account_ref"], "account_username": status["username"]}
        execution_spec = rt.research.build_proposal_execution_spec(request_id, who.id, experiment,
                                                                  authorized_owner=True)
        try:
            execution_spec = rt.research.apply_remote_target(execution_spec, remote_target)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        run = rt.runs.launch(experiment.id, provider=body.provider, actor_id=who.id,
                             account_ref=(None if remote_target is None else remote_target["account_ref"]),
                             accelerator=(None if remote_target is None else remote_target["accelerator"]),
                             request_key=idempotency_key, execution_spec=execution_spec)
        return jsonable_encoder(run)

    @app.get("/v1/workspaces/{workspace_id}/experiments/{experiment_id}")
    def get_experiment(workspace_id: str, experiment_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.experiments.require(experiment_id))

    @app.post("/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs", status_code=202)
    def launch_run(workspace_id: str, experiment_id: str, body: RunCreate, request: Request,
                   idempotency_key: str | None = Header(default=None, max_length=160), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        platform = request.app.state.platform
        prior = rt.run_repository.find_by_request_key(idempotency_key) if idempotency_key else None
        if prior is not None:
            # Same key and same intent replays through the existing run-intent authority:
            # no new launch, no provider policy read, no budget query and no write. The
            # caller-visible intent is checked first against the stored run, and a run
            # without an immutable snapshot is refused rather than guessed at.
            if not _same_launch_intent(prior, actor_id=who.id, experiment_id=experiment_id, body=body):
                raise ConflictError("Idempotency key reused for a different launch intent")
            snapshot = prior.spec_snapshot if isinstance(prior.spec_snapshot, dict) else {}
            saved = snapshot.get("execution_spec")
            if not isinstance(saved, dict):
                raise ConflictError("The stored run has no immutable intent snapshot to replay")
            return jsonable_encoder(rt.runs.launch(
                experiment_id, actor_id=who.id, request_key=idempotency_key, execution_spec=dict(saved),
                **body.model_dump(exclude={"preflight", "task_subtype", "steps", "seed"})))
        reporter = getattr(platform, "launch_access", None)
        if body.provider in {"local", "kaggle"}:
            # Authorize before any provider policy, account snapshot or source lookup.
            if reporter is not None:
                reporter.require_launch(workspace_id, who.id, body.provider, body.account_ref)
            else:
                require_shared_credential_owner(platform, who)
        experiment = rt.experiments.require(experiment_id)
        kaggle_policy=None;kaggle_username=None
        if body.provider=="local":
            if body.account_ref is not None or body.accelerator is not None:
                raise HTTPException(status_code=422,detail="Local CPU execution does not accept provider account or accelerator selectors.")
        elif body.provider=="kaggle":
            if not body.account_ref or body.accelerator not in {None,"CPU"}:
                raise HTTPException(status_code=422,detail="Kaggle launch requires one exact account_ref and supports CPU only in this gated checkpoint.")
            kaggle_policy=platform.kaggle_gate.status(body.account_ref)
            if (not kaggle_policy.get("ready") or kaggle_policy.get("account_ref")!=body.account_ref):
                raise HTTPException(status_code=422,detail="Kaggle launch is unavailable: "+str(kaggle_policy.get("reason","local policy is not ready")))
            account=next((row for row in platform.catalog.account_snapshots() if row.get("account_ref")==body.account_ref),None)
            if (not isinstance(account,dict) or account.get("provider")!="kaggle"
                    or account.get("identity_verified") is not True or not isinstance(account.get("username"),str)):
                raise HTTPException(status_code=422,detail="The selected Kaggle account has no current verified identity snapshot.")
            kaggle_username=account["username"]
        else:
            raise HTTPException(status_code=422,detail="No execution adapter is configured for this provider; this checkpoint supports local CPU jobs only.")
        recipe = experiment.config.get("recipe")
        execution_spec = None
        if not recipe:
            raise HTTPException(status_code=422,detail="This experiment has no executable local recipe; configure a supported recipe and workload before starting a run.")
        if recipe:
            known = RECIPES.get(recipe)
            relative_source = known[0] if known else experiment.config.get("workload_module")
            if not relative_source:
                raise ValueError("Declare a workload_module under agent_platform/workloads for this recipe")
            if not isinstance(recipe,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",recipe):
                raise ValueError("Recipe must be a short declared identifier")
            saved_config = experiment.config.get("run_config", {})
            if not isinstance(saved_config, dict):
                raise ValueError("run_config must be an object")
            saved_subtype = saved_config.get("task_subtype", experiment.config.get("task_subtype"))
            if saved_subtype is not None and saved_subtype not in {"Training", "EDA", "Processing", "Testing", "Other"}:
                raise ValueError("Saved task_subtype is not supported")
            effective_subtype = body.task_subtype if body.task_subtype is not None else saved_subtype
            if effective_subtype is None:
                effective_subtype = "Training" if known is None or known[1] == "TRAINING" else "Processing"
            notebook_type = "TRAINING" if effective_subtype == "Training" else "ETC"
            if known and ((known[1] == "TRAINING") != (notebook_type == "TRAINING")):
                raise HTTPException(status_code=422, detail="Requested task subtype is incompatible with the experiment recipe")
            effective_preflight = body.preflight if "preflight" in body.model_fields_set else saved_config.get("preflight", experiment.config.get("preflight", True))
            if not isinstance(effective_preflight, bool):
                raise ValueError("Saved preflight setting must be a boolean")
            project_root = Path(__file__).resolve().parents[3]
            relative_source = experiment.config.get("workload_module", relative_source)
            source_path = (project_root / relative_source).resolve()
            workload_root = (project_root / "agent_platform" / "workloads").resolve()
            if workload_root not in source_path.parents or not source_path.is_file():
                raise ValueError("The declared workload source is missing or outside the allowed workload directory")
            workspace_config = rt.workbench.config()
            evaluation = workspace_config.get("evaluation", {}) if notebook_type == "TRAINING" else {}
            if notebook_type == "TRAINING" and not evaluation and recipe == "training.linear_synthetic":
                evaluation = {"schema": "synthetic_mse", "version": "1", "metric": "mse", "direction": "minimize",
                              "dataset": "deterministic synthetic data", "split": "held-out synthetic point", "scope": "single-point smoke",
                              "seed": body.seed if body.seed is not None else experiment.config.get("run_config",{}).get("seed",17), "synthetic_data_policy": "explicitly synthetic; not competition evidence"}
            if notebook_type == "TRAINING":
                required = ("schema", "version", "metric", "direction", "dataset", "split", "scope", "seed", "synthetic_data_policy")
                missing = [key for key in required if key not in evaluation or evaluation[key] is None or evaluation[key] == ""]
                if missing: raise ValueError("Training evaluation schema is incomplete: " + ", ".join(missing))
                if not isinstance(evaluation.get("metric"), str) or evaluation.get("direction") not in {"minimize", "maximize"}:
                    raise ValueError("Training evaluation must declare a registered metric and minimize/maximize direction")
            run_config = dict(saved_config)
            run_config["steps"] = body.steps if body.steps is not None else run_config.get("steps",40)
            run_config["seed"] = body.seed if body.seed is not None else run_config.get("seed",evaluation.get("seed",17))
            source_files=experiment.config.get("source_files",[])
            if not isinstance(source_files,list):raise ValueError("source_files must be a list of Python module paths")
            source_hashes={}
            for module_path in source_files:
                if not isinstance(module_path,str) or not module_path.endswith(".py"):raise ValueError("source_files entries must be Python paths")
                pinned=(project_root/module_path).resolve()
                if workload_root not in pinned.parents or not pinned.is_file():raise ValueError("A declared helper module is missing or outside the allowed workload directory")
                source_hashes[module_path]=sha256(pinned.read_bytes())
            dependencies=experiment.config.get("dependencies",[])
            if not isinstance(dependencies,list):raise ValueError("dependencies must be a list of hash-pinned local wheels")
            pinned_dependencies=[]
            for dependency in dependencies:
                if not isinstance(dependency,dict) or not all(key in dependency for key in ("name","version","wheel_path")):raise ValueError("Each dependency requires name, version and wheel_path")
                wheel=(project_root/dependency["wheel_path"]).resolve();wheelhouse=(project_root/"agent_platform"/"wheelhouse").resolve()
                if wheelhouse not in wheel.parents or not wheel.is_file():raise ValueError("A dependency wheel is missing or outside the local wheelhouse")
                pinned_dependencies.append({**dependency,"sha256":sha256(wheel.read_bytes())})
            data_path=workspace_config.get("data",{}).get("path")
            data_path_sha256=None
            if data_path:
                data_root=(project_root/"agent_platform"/"data").resolve();data_file=(project_root/data_path).resolve()
                if data_root not in data_file.parents or not data_file.is_file():raise ValueError("The declared data file is missing or outside the approved local data directory")
                data_path_sha256=sha256(data_file.read_bytes())
            execution_spec = {"recipe": recipe, "source_sha256": sha256(source_path.read_bytes()),
                "source_path": relative_source,
                "source_files":source_files,"source_hashes":source_hashes,"dependencies":pinned_dependencies,
                "result_schema":experiment.config.get("result_schema",workspace_config.get("evaluation",{}).get("result_schema")),
                "workspace_id": workspace_id, "experiment_id": experiment_id, "notebook_type": notebook_type, "task_subtype": effective_subtype,
                "config": run_config, "evaluation": evaluation, "baseline": workspace_config.get("baseline", {}),
                "data_spec": workspace_config.get("data", {}), "data_path": data_path,"data_path_sha256":data_path_sha256,"preflight": effective_preflight,
                "timeout_seconds": int(experiment.config.get("timeout_seconds",1800)),
                "max_output_bytes": int(experiment.config.get("max_output_bytes",8_000_000))}
            if body.provider=="kaggle":
                target_python=kaggle_policy.get("target_python")
                if target_python=="discover":
                    probe_evaluation={"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
                        "dataset":"synthetic","split":"held-out","scope":"one point","synthetic_data_policy":"synthetic only"}
                    if (recipe!="training.linear_synthetic" or effective_subtype!="Training"
                            or run_config.get("steps")!=20 or run_config.get("seed")!=17
                            or run_config.get("step_delay_seconds",0)!=0 or effective_preflight is not True
                            or any(evaluation.get(key)!=value for key,value in probe_evaluation.items())
                            or source_files or pinned_dependencies or data_path):
                        raise HTTPException(status_code=422,detail="The first Kaggle launch is only the reviewed 20-step, seed-17 built-in synthetic CPU runtime probe with preflight and no dependencies or external data.")
                    execution_spec["target_runtime"]={"provider":"kaggle","python":"discover","mode":"runtime_probe"}
                elif isinstance(target_python,str):
                    execution_spec["target_runtime"]={"provider":"kaggle","python":target_python}
                else:
                    raise HTTPException(status_code=422,detail="Kaggle runtime is not pinned by an authorized local policy.")
                execution_spec["account_username"]=kaggle_username
                execution_spec["timeout_seconds"]=int(kaggle_policy["max_runtime_seconds"])
                execution_spec["max_output_bytes"]=min(int(experiment.config.get("max_output_bytes",1_000_000)),1_000_000)
        payload = body.model_dump(exclude={"preflight", "task_subtype", "steps", "seed"})
        return jsonable_encoder(rt.runs.launch(experiment_id, actor_id=who.id, request_key=idempotency_key,
            execution_spec=execution_spec, **payload))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/resume", status_code=202)
    def resume_run(workspace_id: str, run_id: str, body: ResumeCreate, request: Request,
                   idempotency_key: str | None = Header(default=None, max_length=160), who: Actor = Depends(actor)):
        rt,_=scoped(request,workspace_id,who,write=True)
        source=rt.runs.require(run_id)
        platform=request.app.state.platform
        reporter=getattr(platform,"launch_access",None)
        if source.provider in {"local","kaggle"}:
            # Authorize on the persisted source intent before any checkpoint or policy read.
            if reporter is not None:
                reporter.require_launch(workspace_id, who.id, source.provider, source.account_ref)
            else:
                require_shared_credential_owner(platform, who)
        source_spec=source.spec_snapshot.get("execution_spec") if isinstance(source.spec_snapshot,dict) else None
        if isinstance(source_spec,dict) and source_spec.get("research_proposal") is not None:
            # Proposal-sourced attempt: the child specification is derived from the
            # frozen parent bundle by the application service, which refuses any
            # stopped-but-unverified, tampered, conflicting or out-of-budget source.
            if source_spec.get("notebook_type")!="TRAINING":
                raise ConflictError("Only a training proposal attempt can resume in this checkpoint")
            execution_spec=rt.execution.prepare_proposal_resume(source,actor_id=who.id,additional_steps=body.additional_steps)
            return jsonable_encoder(rt.runs.launch(source.experiment_id,actor_id=who.id,provider=source.provider,
                account_ref=source.account_ref if source.provider=="kaggle" else None,accelerator=None,notes="Resumed from "+run_id,request_key=idempotency_key,
                execution_spec=execution_spec))
        if source.status not in {RunStatus.FAILED,RunStatus.CANCELLED}:
            raise ConflictError("Resume requires a stopped FAILED or CANCELLED source run")
        saved=rt.workbench.execution(run_id)
        if not saved or not saved.bundle_ref:raise ConflictError("Source run has no pinned bundle to resume")
        artifact=next((item for item in rt.workbench.artifacts(run_id) if item["kind"]=="checkpoint"),None)
        if artifact is None:raise ConflictError("Source run has no verified training checkpoint")
        relative=Path(artifact["relative_path"])
        if relative.is_absolute() or ".." in relative.parts:raise ConflictError("Checkpoint artifact path is invalid")
        bundle=Path(saved.bundle_ref).resolve();checkpoint=(bundle/relative).resolve()
        if bundle not in checkpoint.parents or not checkpoint.is_file() or checkpoint.stat().st_size!=artifact["size_bytes"]:
            raise ConflictError("Checkpoint artifact is missing or outside its immutable source bundle")
        raw=checkpoint.read_bytes()
        if sha256(raw)!=artifact["sha256"]:raise ConflictError("Checkpoint artifact failed its stored hash")
        original_manifest=load_verified(bundle,saved.manifest_sha256)
        if original_manifest.get("notebook_type")!="TRAINING":raise ConflictError("Only a training run with a matching resume recipe can resume")
        record=json.loads(raw.decode("utf-8"));state=record.get("state")
        state_bytes=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
        if not isinstance(state,dict) or sha256(state_bytes)!=record.get("sha256"):
            raise ConflictError("Checkpoint state hash is invalid")
        for key,expected in (("code_sha256",original_manifest["source"]["sha256"]),("data_sha256",original_manifest["data_sha256"]),("evaluation_sha256",original_manifest["evaluation_sha256"]),("compatibility_sha256",original_manifest["compatibility_sha256"])):
            if state.get(key)!=expected:raise ConflictError("Checkpoint does not match its pinned "+key)
        execution_spec=dict(source.spec_snapshot.get("execution_spec",{}))
        if not execution_spec:raise ConflictError("Source run has no immutable executable specification")
        execution_spec["config"]={**execution_spec.get("config",{}),"steps":int(state.get("step",0))+body.additional_steps}
        execution_spec.update(resume_state=state,parent_run_id=run_id,resume_bundle_ref=str(bundle),resume_manifest_sha256=saved.manifest_sha256,
            logical_run_id=original_manifest.get("logical_run_id") or original_manifest.get("parent_run_id") or run_id)
        return jsonable_encoder(rt.runs.launch(source.experiment_id,actor_id=who.id,provider=source.provider,
            account_ref=source.account_ref if source.provider=="kaggle" else None,accelerator=None,notes="Resumed from "+run_id,request_key=idempotency_key,
            execution_spec=execution_spec))

    @app.get("/v1/workspaces/{workspace_id}/runs")
    def list_runs(workspace_id: str, request: Request, status: RunStatus | None = None,
                  limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.runs.list(status=status, limit=limit))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}")
    def get_run(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.runs.require(run_id))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/tracking")
    def tracking_snapshot(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.tracking.snapshot(run_id))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/notion")
    def notion_run_status(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        run = rt.runs.require(run_id)
        return jsonable_encoder(rt.notion.run_status(run_id, run.version))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/logs")
    def notion_log_status(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        """Cached log-mirror state for one run: membership and run first, then a local read.

        No provider call, no job write and no state change: this is the same cached
        projection a read-only member sees.
        """
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        return jsonable_encoder(_notion_log_projection(rt.notion_logs.status(run_id)))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/logs/sync", status_code=202)
    async def sync_notion_logs(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        """Owner-queued log sync for exactly this run; a second click coalesces.

        Authorisation and the exact run resolve before the body is read, so an
        unauthorised or cross-workspace caller cannot reach the parser at all, and
        the empty-command contract is enforced before anything is queued.
        """
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        rt.runs.require(run_id)
        await _notion_log_empty_command(request)
        result = rt.notion_logs.request_sync(run_id=run_id)
        return jsonable_encoder({**_notion_log_projection(result), "job_id": result.get("job_id")})

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/logs/confirm-absent", status_code=202)
    async def confirm_notion_log_absent(workspace_id: str, run_id: str, request: Request,
                                        who: Actor = Depends(actor)):
        """Explicit owner recovery for one ambiguous phase; never an inferred absence."""
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        rt.runs.require(run_id)
        result = rt.notion_logs.confirm_absent(run_id, reason=await _notion_log_reason(request))
        return jsonable_encoder({**_notion_log_projection(result), "job_id": result.get("job_id")})

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/notes")
    def notion_notes_status(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        """Cached team-notes state for one run: membership and run first, then a local read.

        No provider call, no job write and no state change: any authorized member,
        viewer or owner sees exactly the same cached projection.
        """
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        return jsonable_encoder(_notion_notes_projection(rt.notion_notes.status(run_id)))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/notes/history")
    def notion_notes_history(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor),
                             after_revision: int = Query(0, ge=0, le=1_000_000_000),
                             limit: int = Query(20, ge=1, le=100)):
        """One bounded cached page of observed human revisions; oldest revision first."""
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        return jsonable_encoder(_notion_notes_history(
            rt.notion_notes.history(run_id, after_revision=after_revision, limit=limit)))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/notion/notes/refresh", status_code=202)
    async def refresh_notion_notes(workspace_id: str, run_id: str, request: Request,
                                   who: Actor = Depends(actor)):
        """Owner-queued bounded team-notes import for exactly this run; a second click coalesces.

        Authorisation and the exact run resolve before the body is read, so an
        unauthorised or cross-workspace caller cannot reach the parser at all, and
        the empty-command contract is enforced before anything is queued.
        """
        rt, _ = scoped(request, workspace_id, who, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        rt.runs.require(run_id)
        await _notion_log_empty_command(request)
        result = rt.notion_notes.refresh(run_id=run_id, actor_id=who.id)
        return jsonable_encoder({**_notion_notes_projection(result), "job_id": result.get("job_id")})

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/tracking/history")
    def tracking_history_page(workspace_id: str, run_id: str, request: Request,
                              metric_key: str = Query(..., min_length=1, max_length=256),
                              before_step: int | None = Query(None, ge=0),
                              limit: int = Query(200, ge=1, le=500),
                              who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.tracking.history_page(run_id, metric_key, before_step, limit))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/tracking/binding", status_code=201)
    def bind_tracking_run(workspace_id: str, run_id: str, body: TrackingBindCreate,
                          request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return jsonable_encoder(rt.tracking.bind(run_id, body.entity, body.project, body.remote_run_id, who.id))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/tracking/refresh", status_code=202)
    def refresh_tracking_run(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True, owner=True)
        require_shared_credential_owner(request.app.state.platform, who)
        return jsonable_encoder(rt.tracking.request_refresh(run_id))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/logs")
    def run_logs(workspace_id: str, run_id: str, request: Request, after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        return jsonable_encoder(rt.workbench.logs(run_id, after, limit))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/artifacts")
    def run_artifacts(workspace_id: str, run_id: str, request: Request, after: int = Query(0, ge=0, le=1_000_000_000), limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        return jsonable_encoder(rt.workbench.artifacts(run_id,after,limit))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/compare/{other_run_id}")
    def compare_run_records(workspace_id: str, run_id: str, other_run_id: str, request: Request, who: Actor = Depends(actor)):
        from agent_platform.application.comparison import compare_runs
        rt,_=scoped(request,workspace_id,who)
        left=rt.runs.require(run_id);right=rt.runs.require(other_run_id)
        if left.workspace_id!=workspace_id or right.workspace_id!=workspace_id:raise NotFoundError("Run comparison is scoped to one workspace")
        return jsonable_encoder(compare_runs(left,right))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/artifacts/{artifact_id}/content")
    def run_artifact_content(workspace_id: str, run_id: str, artifact_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        rt.runs.require(run_id)
        record=rt.workbench.artifact(run_id,artifact_id)
        execution=rt.workbench.execution(run_id)
        if record is None or execution is None:
            raise NotFoundError("Run artifact was not found")
        relative=Path(record["relative_path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise NotFoundError("Run artifact is not a downloadable bundle file")
        root=Path(execution.bundle_ref).resolve()
        target=(root/relative).resolve()
        if root not in target.parents or not target.is_file() or target.stat().st_size!=record["size_bytes"]:
            raise NotFoundError("Run artifact is missing or outside its immutable bundle")
        digest=hashlib.sha256(target.read_bytes()).hexdigest()
        if digest!=record["sha256"]:
            raise ConflictError("Stored run artifact failed its pinned hash")
        return FileResponse(target,filename=target.name)

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/notes", status_code=204)
    def run_note(workspace_id: str, run_id: str, body: CommentCreate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        rt.runs.add_note(run_id, actor_id=who.id, body=body.body)
        return None

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/cancel", status_code=202)
    def cancel_run(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, role = scoped(request, workspace_id, who, write=True)
        run = rt.runs.require(run_id)
        if role != "owner" and run.requested_by != who.id:
            raise PermissionDeniedError("Only the launcher or workspace owner can cancel this run")
        return jsonable_encoder(rt.runs.request_cancel(run_id, actor_id=who.id))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/comments")
    def list_comments(workspace_id: str, run_id: str, request: Request, after: int = Query(0, ge=0, le=1_000_000_000), limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.collaboration.list_run_comments(run_id,after=after,limit=limit))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/comments", status_code=201)
    def create_comment(workspace_id: str, run_id: str, body: CommentCreate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        return jsonable_encoder(rt.collaboration.comment_on_run(run_id, author_id=who.id, body=body.body))

    @app.get("/v1/workspaces/{workspace_id}/events")
    def events(workspace_id: str, request: Request, after_sequence: int = Query(0, ge=0),
               limit: int = Query(200, ge=1, le=1000), aggregate_id: str | None = None,
               who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.events.list(workspace_id, after_sequence=after_sequence, limit=limit, aggregate_id=aggregate_id))

    @app.post("/v1/workspaces/{workspace_id}/commands", status_code=202)
    def command(workspace_id: str, body: AskCreate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        profile = body.agent_profile.strip()
        service, member_owned = _research_for(rt, profile)
        runtime_kind = body.runtime_kind or (
            "cli" if member_owned or profile == "codex-local"
            or service.selects_authorized_runtime(profile, "cli") else "")
        if not member_owned and service.selects_authorized_runtime(profile, runtime_kind):
            require_shared_credential_owner(request.app.state.platform, who)
        return service.submit(who.id, body.text, body.task_kind, profile,
            runtime_kind=runtime_kind, endpoint=body.endpoint, credential_env=body.credential_env,
            budget=body.budget, autonomy=body.autonomy, baseline_id=body.baseline_id,
            data_spec=body.data_spec, evaluation=body.evaluation,
            member_worker_connected=_member_worker_connected(request.app.state.platform, workspace_id, who.id, member_owned))

    return app


# Module import does not open a DB, start a worker, launch a browser or contact Kaggle.
app = create_app()
