from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import ApplicationError, ConflictError, NotFoundError, PermissionDeniedError
from .auth import Actor, GitHubIdentity, actor, router as auth_router
from .schemas import CommandRequest, CommentCreate, ExperimentCreate, MemberGrant, RunCreate, WorkspaceCreate

logger = logging.getLogger(__name__)


def event_frame(event):
    return f"id: {event.sequence}\nevent: update\ndata: {json.dumps(jsonable_encoder(event), ensure_ascii=False)}\n\n"


def create_app(*, platform=None, settings=None, github_identity=None):
    @asynccontextmanager
    async def lifespan(app):
        owns_platform = platform is None
        current = platform or Platform(settings or Settings.from_env())
        current.initialize()
        app.state.platform = current
        app.state.github_identity = github_identity or GitHubIdentity(current.settings)
        yield
        if owns_platform:
            current.close()

    app = FastAPI(title="AI Experiment Workspace", version="0.2.0", lifespan=lifespan)
    if platform is not None:
        current_settings = platform.settings
    else:
        current_settings = settings
        if current_settings is None:
            from agent_platform.apps.settings import environment
            if environment().get("AGENT_CATALOG_URL"):
                current_settings = Settings.from_env()
    public_host = urlsplit(current_settings.public_url).hostname if current_settings else None
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[
        "127.0.0.1", "localhost", "::1", *([public_host] if public_host else []),
    ])
    origins = [current_settings.public_url] if current_settings else []
    if current_settings is None or current_settings.auth_mode == "local":
        origins += ["http://127.0.0.1:8780", "http://127.0.0.1:5173", "http://localhost:5173"]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True,
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-AI-Lab-CSRF", "Idempotency-Key"])
    app.include_router(auth_router())
    frontend = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="ui-assets")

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

    @app.exception_handler(SQLAlchemyError)
    async def database_error(_, exc):
        logger.error("Database operation failed", exc_info=exc)
        return JSONResponse(status_code=503, content={
            "error": "Database unavailable; retry after checking service health", "category": "DATABASE_UNAVAILABLE",
        })

    @app.get("/")
    def root():
        if (frontend / "index.html").is_file():
            return FileResponse(frontend / "index.html", headers={"Cache-Control": "no-cache"})
        return {"service": "AI Experiment Workspace", "docs": "/docs", "checkpoint": "M1"}

    @app.get("/health")
    def health(request: Request):
        current = request.app.state.platform
        from sqlalchemy import text
        with current.catalog.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "persistence": "postgresql", "auth_mode": current.settings.auth_mode,
                "worker_in_api": False, "execution_enabled": False,
                "next_checkpoint": "M2 local execution", "team_login_needs_live_validation": True}

    @app.get("/v1/me")
    def me(request: Request, who: Actor = Depends(actor)):
        return {"id": who.id, "csrf_token": who.csrf_token, "mode": request.app.state.platform.settings.auth_mode}

    @app.get("/v1/workspaces")
    def list_workspaces(request: Request, who: Actor = Depends(actor)):
        return jsonable_encoder(request.app.state.platform.catalog.visible_workspaces(who.id))

    @app.post("/v1/workspaces", status_code=201)
    def create_workspace(body: WorkspaceCreate, request: Request, who: Actor = Depends(actor)):
        return jsonable_encoder(request.app.state.platform.workspaces.create(
            name=body.name, slug=body.slug, description=body.description, actor_id=who.id,
        ))

    @app.post("/v1/workspaces/{workspace_id}/provision")
    def recover_provision(workspace_id: str, request: Request, who: Actor = Depends(actor)):
        current = request.app.state.platform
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

    @app.get("/v1/workspaces/{workspace_id}/experiments/{experiment_id}")
    def get_experiment(workspace_id: str, experiment_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.experiments.require(experiment_id))

    @app.post("/v1/workspaces/{workspace_id}/experiments/{experiment_id}/runs", status_code=202)
    def launch_run(workspace_id: str, experiment_id: str, body: RunCreate, request: Request,
                   idempotency_key: str | None = Header(default=None, max_length=160), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        return jsonable_encoder(rt.runs.launch(experiment_id, actor_id=who.id, request_key=idempotency_key, **body.model_dump()))

    @app.get("/v1/workspaces/{workspace_id}/runs")
    def list_runs(workspace_id: str, request: Request, status: RunStatus | None = None,
                  limit: int = Query(100, ge=1, le=500), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.runs.list(status=status, limit=limit))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}")
    def get_run(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.runs.require(run_id))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/cancel", status_code=202)
    def cancel_run(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, role = scoped(request, workspace_id, who, write=True)
        run = rt.runs.require(run_id)
        if role != "owner" and run.requested_by != who.id:
            raise PermissionDeniedError("Only the launcher or workspace owner can cancel this run")
        return jsonable_encoder(rt.runs.request_cancel(run_id, actor_id=who.id))

    @app.get("/v1/workspaces/{workspace_id}/runs/{run_id}/comments")
    def list_comments(workspace_id: str, run_id: str, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.collaboration.list_run_comments(run_id))

    @app.post("/v1/workspaces/{workspace_id}/runs/{run_id}/comments", status_code=201)
    def create_comment(workspace_id: str, run_id: str, body: CommentCreate, request: Request, who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who, write=True)
        return jsonable_encoder(rt.collaboration.comment_on_run(run_id, author_id=who.id, body=body.body))

    @app.get("/v1/workspaces/{workspace_id}/events")
    def events(workspace_id: str, request: Request, after_sequence: int = Query(0, ge=0),
               limit: int = Query(200, ge=1, le=1000), who: Actor = Depends(actor)):
        rt, _ = scoped(request, workspace_id, who)
        return jsonable_encoder(rt.events.list(workspace_id, after_sequence=after_sequence, limit=limit))

    @app.get("/v1/workspaces/{workspace_id}/events/stream")
    async def stream(workspace_id: str, request: Request, after_sequence: int = Query(0, ge=0),
                     last_event_id: str | None = Header(default=None), who: Actor = Depends(actor)):
        current = request.app.state.platform
        await asyncio.to_thread(current.catalog.authorize, workspace_id, who.id)
        try:
            cursor = max(after_sequence, int(last_event_id or 0))
        except ValueError:
            raise HTTPException(400, "Invalid Last-Event-ID cursor")

        async def feed():
            nonlocal cursor
            while not await request.is_disconnected():
                # Re-check revoked sessions/membership on the stream; no permanent authorization snapshot.
                try:
                    await asyncio.to_thread(actor, request)
                    await asyncio.to_thread(current.catalog.authorize, workspace_id, who.id)
                except (HTTPException, ApplicationError):
                    return
                rt = await asyncio.to_thread(current.workspace, workspace_id)
                rows = await asyncio.to_thread(rt.events.list, workspace_id, after_sequence=cursor, limit=200)
                for event in rows:
                    yield event_frame(event)
                    cursor = event.sequence
                if not rows:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(1)
        return StreamingResponse(feed(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/v1/workspaces/{workspace_id}/commands")
    def command(workspace_id: str, body: CommandRequest, request: Request, who: Actor = Depends(actor)):
        scoped(request, workspace_id, who, write=True)
        raise HTTPException(503, "Natural-language agents are not configured yet; checkpoint M4 and its setup gate remain open")

    return app


# Module import does not open a DB, start a worker, launch a browser or contact Kaggle.
app = create_app()
