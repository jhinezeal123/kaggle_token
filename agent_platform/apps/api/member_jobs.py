"""Scoped member-local stage job routes.

Identity always comes from the existing `auth.actor` dependency, so trusted Tailscale Serve
transport/loopback/allowlist handling and the GitHub session cookie + CSRF behaviour are inherited
unchanged. No route runs agent code and no route trusts an actor from the body.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from agent_platform.apps.api.auth import Actor, actor
from agent_platform.ports.member_jobs import MemberJobBounds, MemberJobConflict

MEMBER_BODY_LIMIT = 256 * 1024
WRITE_ROLES = frozenset({"owner", "member"})
TOO_LARGE = "Request body is too large"
NOT_ENABLED = "Member CLI is not enabled for this platform"
WRITE_REQUIRED = "Workspace write permission is required"


def router() -> APIRouter:
    api = APIRouter()

    @api.post("/workspaces/{workspace_id}/member-jobs/claim")
    async def claim(workspace_id: str, request: Request, who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        job = _scoped(service.claim, workspace_id=workspace_id, actor_id=who.id, now=_now())
        if job is None:
            return {"job": None}
        return {"job": {"job_id": job.id, "role": job.role, "prompt": job.prompt,
                        "context_digest": job.context_digest, "lease_nonce": job.lease_nonce,
                        "deadline_at": job.deadline_at}}

    @api.get("/workspaces/{workspace_id}/member-jobs/{job_id}")
    async def status(workspace_id: str, job_id: str, request: Request,
                     who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        return _scoped(service.metadata, job_id=job_id, workspace_id=workspace_id, actor_id=who.id)

    @api.post("/workspaces/{workspace_id}/member-jobs/{job_id}/heartbeat")
    async def heartbeat(workspace_id: str, job_id: str, request: Request,
                        who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        body = await _bounded_json(request)
        nonce = _required_nonce(body)
        _seen(request, workspace_id, who.id)
        return _scoped(service.heartbeat, job_id=job_id, workspace_id=workspace_id, actor_id=who.id,
                       nonce=nonce, now=_now())

    @api.post("/workspaces/{workspace_id}/member-jobs/{job_id}/result")
    async def result(workspace_id: str, job_id: str, request: Request,
                     who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        body = await _bounded_json(request)
        nonce = _required_nonce(body)
        _seen(request, workspace_id, who.id)
        if body.get("outcome") == "cancelled":
            receipt = _scoped(service.confirm_cancel, job_id=job_id, workspace_id=workspace_id,
                              actor_id=who.id, nonce=nonce, now=_now())
            return {**receipt, "confirmed": True}
        if body.get("outcome") not in (None, "done"):
            raise HTTPException(status_code=409, detail="Unknown member job outcome")
        return _scoped(service.submit_result, job_id=job_id, workspace_id=workspace_id, actor_id=who.id,
                       nonce=nonce, context_digest=body.get("context_digest"),
                       payload=body.get("payload"), now=_now())

    return api


def _scoped(call, **kwargs):
    """Service refusals stay scoped: authority and shape errors never become a bare 500."""
    try:
        return call(**kwargs)
    except MemberJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemberJobBounds as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc


# -- guards --------------------------------------------------------------------
def _bundle(request: Request) -> Any:
    platform = getattr(request.app.state, "platform", None)
    return getattr(platform, "member_jobs", None) if platform is not None else None


def _service(request: Request, workspace_id: str, who: Actor) -> Any:
    bundle = _bundle(request)
    if bundle is None or not getattr(bundle, "enabled", False):
        raise HTTPException(status_code=403, detail=NOT_ENABLED)
    if who is None or not getattr(who, "id", None):
        raise HTTPException(status_code=403, detail="An actor identity is required")
    role = bundle.role(workspace_id, who.id)
    if role not in WRITE_ROLES:
        raise HTTPException(status_code=403, detail=WRITE_REQUIRED)
    return bundle.service


def _seen(request: Request, workspace_id: str, actor_id: str) -> None:
    bundle = _bundle(request)
    record = getattr(bundle, "seen", None)
    if callable(record):
        record(workspace_id, actor_id)


async def _bounded_json(request: Request) -> dict[str, Any]:
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MEMBER_BODY_LIMIT:
        raise HTTPException(status_code=413, detail=TOO_LARGE)
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MEMBER_BODY_LIMIT:
            raise HTTPException(status_code=413, detail=TOO_LARGE)
        chunks.append(chunk)
    raw = b"".join(chunks).strip()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be a JSON object") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return body


def _required_nonce(body: dict[str, Any]) -> str:
    nonce = body.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise HTTPException(status_code=400, detail="A lease nonce is required")
    return nonce


def _now() -> datetime:
    return datetime.now(timezone.utc)