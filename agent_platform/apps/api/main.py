from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware

from agent_platform.application.contracts import UserRequest
from agent_platform.application.errors import ApplicationError, NotFoundError
from agent_platform.application.runtime import build_inmemory_runtime
from agent_platform.domain.enums import RunStatus
from .schemas import (
    CancelRequest, CommandRequest, CommentCreate, ExperimentCreate,
    HeartbeatRequest, RunCreate, WorkspaceCreate,
)


runtime = build_inmemory_runtime(include_kaggle=True)
app = FastAPI(title="AI Lab Agent Platform", version="0.1.0-draft")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
_worker_task: asyncio.Task | None = None


def enc(value):
    return jsonable_encoder(value)


async def _worker_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(runtime.worker.tick)
        except Exception:
            pass
        await asyncio.sleep(3)


@app.on_event("startup")
async def startup() -> None:
    global _worker_task
    _worker_task = asyncio.create_task(_worker_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    if _worker_task:
        _worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await _worker_task


@app.exception_handler(ApplicationError)
async def application_error(_, exc: ApplicationError):
    from fastapi.responses import JSONResponse
    code = 404 if isinstance(exc, NotFoundError) else 400
    return JSONResponse(status_code=code, content={"error": str(exc)})


@app.get("/health")
def health():
    return {"status": "ok", "mode": "in-memory-draft", "providers": runtime.providers.names(), "warnings": runtime.startup_warnings}


@app.post("/v1/workspaces")
def create_workspace(body: WorkspaceCreate):
    return enc(runtime.workspaces.create(name=body.name, slug=body.slug, actor_id=body.actor_id, description=body.description))


@app.get("/v1/workspaces")
def list_workspaces():
    return enc(runtime.workspaces.list())


@app.post("/v1/experiments")
def create_experiment(body: ExperimentCreate):
    experiment = runtime.experiments.create(
        workspace_id=body.workspace_id,
        name=body.name,
        objective=body.objective,
        actor_id=body.actor_id,
        change_summary=body.change_summary,
        base_experiment_id=body.base_experiment_id,
        dataset_version=body.dataset_version,
        validation_scope=body.validation_scope,
        config=body.config,
        target_metrics=body.target_metrics,
        tags=body.tags,
    )
    if body.code_ref or body.notebook_path:
        experiment = runtime.experiments.attach_code(
            experiment.id, code_ref=body.code_ref, notebook_path=body.notebook_path, actor_id=body.actor_id
        )
    return enc(experiment)


@app.get("/v1/experiments")
def list_experiments(workspace_id: str, limit: int = Query(100, ge=1, le=500)):
    return enc(runtime.experiments.list(workspace_id, limit=limit))


@app.get("/v1/experiments/{experiment_id}")
def get_experiment(experiment_id: str):
    return enc(runtime.experiments.require(experiment_id))


@app.post("/v1/experiments/{experiment_id}/runs")
def launch_run(experiment_id: str, body: RunCreate):
    return enc(runtime.runs.launch(
        experiment_id,
        provider=body.provider,
        actor_id=body.actor_id,
        account_ref=body.account_ref,
        accelerator=body.accelerator,
        notes=body.notes,
    ))


@app.get("/v1/runs")
def list_runs(workspace_id: str | None = None, status: RunStatus | None = None, limit: int = Query(100, ge=1, le=500)):
    return enc(runtime.runs.list(workspace_id=workspace_id, status=status, limit=limit))


@app.get("/v1/runs/{run_id}")
def get_run(run_id: str):
    return enc(runtime.runs.require(run_id))


@app.post("/v1/runs/{run_id}/cancel")
def cancel_run(run_id: str, body: CancelRequest):
    return enc(runtime.runs.request_cancel(run_id, actor_id=body.actor_id))


@app.post("/v1/runs/{run_id}/heartbeat")
def heartbeat(run_id: str, body: HeartbeatRequest):
    return enc(runtime.runs.heartbeat(
        run_id,
        actor_id=body.actor_id,
        progress=body.progress,
        eta_seconds=body.eta_seconds,
        metrics=body.metrics,
        primary_metric=body.primary_metric,
        notes=body.notes,
    ))


@app.get("/v1/runs/{run_id}/logs")
def run_logs(run_id: str, tail: int = Query(400, ge=1, le=5000)):
    try:
        return {"run_id": run_id, "logs": runtime.executor.logs(run_id, tail=tail)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/runs/{run_id}/comments")
def create_comment(run_id: str, body: CommentCreate):
    return enc(runtime.collaboration.comment_on_run(run_id, author_id=body.author_id, body=body.body))


@app.get("/v1/runs/{run_id}/comments")
def list_comments(run_id: str):
    return enc(runtime.collaboration.list_run_comments(run_id))


@app.get("/v1/compute/providers")
def compute_providers():
    result = []
    for name in runtime.providers.names():
        provider = runtime.providers.get(name)
        try:
            accounts, error = enc(provider.list_accounts()), None
        except Exception as exc:
            accounts, error = [], str(exc)
        result.append({"name": name, "accounts": accounts, "error": error})
    return result


@app.get("/v1/events")
def events(workspace_id: str, after_sequence: int = 0, limit: int = Query(200, ge=1, le=1000)):
    return enc(runtime.events.list(workspace_id, after_sequence=after_sequence, limit=limit))


@app.websocket("/v1/events/ws")
async def events_ws(websocket: WebSocket, workspace_id: str, after_sequence: int = 0):
    await websocket.accept()
    cursor = after_sequence
    try:
        while True:
            rows = runtime.events.list(workspace_id, after_sequence=cursor, limit=200)
            for event in rows:
                await websocket.send_json(enc(event))
                cursor = max(cursor, event.sequence or cursor)
            await asyncio.sleep(0.75)
    except WebSocketDisconnect:
        return


@app.post("/v1/commands")
def command(body: CommandRequest):
    if runtime.orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail="CoordinatorAgent/CodeAgent contracts are ready but no LLM/code adapter is configured yet.",
        )
    return enc(runtime.orchestrator.handle(UserRequest(
        workspace_id=body.workspace_id, actor_id=body.actor_id, text=body.text, context=body.context
    )))
