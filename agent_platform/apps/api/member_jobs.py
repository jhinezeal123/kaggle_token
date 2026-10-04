"""Scoped member-local stage job routes.

Identity always comes from the existing `auth.actor` dependency, so trusted Tailscale Serve
transport/loopback/allowlist handling and the GitHub session cookie + CSRF behaviour are inherited
unchanged. No route runs agent code and no route trusts an actor, a workspace or an executable from
the body: every accepted body is an exact key allowlist, and an unknown or unsafe field is refused
before the service is called.

Accepted bodies (exact keys; the raw body is limited to 256 KiB including a chunked transfer and is
validated before it is parsed as JSON):

* ``POST /member-jobs/claim``                      ``{}``
* ``POST /member-jobs/{id}/heartbeat``             ``{"nonce"}``
* ``POST /member-jobs/{id}/result``  outcome done  ``{"outcome","nonce","context_digest","payload"}``
* ``POST /member-jobs/{id}/result``  outcome failed ``{"outcome","nonce","context_digest","error"}``
  with ``error`` exactly ``{"code","message"}``: ``code`` must be one of the documented failure codes
  (``agent_not_authenticated``, ``cli_exit``, ``cli_timeout``, ``invalid_output``, ``worker_error``)
  and is matched by exact membership. ``message`` is optional bounded raw worker text that is only
  hashed for replay/conflict fencing — it is never stored, returned or published, so raw stderr stays
  on the member machine. The response carries the code and its fixed operator hint.
* ``POST /member-jobs/{id}/result``  stop ack      ``{"outcome":"cancelled","nonce"}`` — the proven
  stop acknowledgement that ends a cancellation the coordinator requested; a replay from the same
  held nonce is idempotent and adds no second event
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable

from fastapi import APIRouter, Depends, HTTPException, Request

from agent_platform.apps.api.auth import Actor, actor
from agent_platform.application.member_job_service import failure_code
from agent_platform.ports.member_jobs import MemberJobBounds, MemberJobConflict

MEMBER_BODY_LIMIT = 256 * 1024
TOO_LARGE = "Request body is too large"
NOT_ENABLED = "Member CLI is not enabled for this platform"
CLAIM_FIELDS: tuple[str, ...] = ()
HEARTBEAT_FIELDS = ("nonce",)
OUTCOME_FIELDS = {
    "done": ("outcome", "nonce", "context_digest", "payload"),
    "failed": ("outcome", "nonce", "context_digest", "error"),
    "cancelled": ("outcome", "nonce"),
}


def router() -> APIRouter:
    api = APIRouter(prefix="/v1")

    @api.post("/workspaces/{workspace_id}/member-jobs/claim")
    async def claim(workspace_id: str, request: Request, who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        _fields(await _bounded_json(request), CLAIM_FIELDS)
        job = _scoped(service.claim, workspace_id=workspace_id, actor_id=who.id, now=_now())
        _seen(request, workspace_id, who.id)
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
        body = _fields(await _bounded_json(request), HEARTBEAT_FIELDS)
        nonce = _required_nonce(body)
        receipt = _scoped(service.heartbeat, job_id=job_id, workspace_id=workspace_id, actor_id=who.id,
                          nonce=nonce, now=_now())
        _seen(request, workspace_id, who.id)
        return receipt

    @api.post("/workspaces/{workspace_id}/member-jobs/{job_id}/result")
    async def result(workspace_id: str, job_id: str, request: Request,
                     who: Actor = Depends(actor)) -> dict[str, Any]:
        service = _service(request, workspace_id, who)
        raw = await _bounded_json(request)
        outcome = raw.get("outcome")
        if not isinstance(outcome, str) or not outcome:
            raise HTTPException(status_code=400, detail="A member job outcome is required")
        if outcome not in OUTCOME_FIELDS:
            raise HTTPException(status_code=400, detail="Unknown member job outcome")
        body = _fields(raw, OUTCOME_FIELDS[outcome])
        nonce = _required_nonce(body)
        if outcome == "cancelled":
            receipt = _scoped(service.confirm_cancel, job_id=job_id, workspace_id=workspace_id,
                              actor_id=who.id, nonce=nonce, now=_now())
            _seen(request, workspace_id, who.id)
            return {**receipt, "confirmed": True}
        if outcome == "failed":
            error = body.get("error")
            try:
                failure_code(error)
            except MemberJobConflict as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            receipt = _scoped(service.submit_failure, job_id=job_id, workspace_id=workspace_id,
                              actor_id=who.id, nonce=nonce, context_digest=body.get("context_digest"),
                              error=error, now=_now())
            _seen(request, workspace_id, who.id)
            return receipt
        receipt = _scoped(service.submit_result, job_id=job_id, workspace_id=workspace_id, actor_id=who.id,
                          nonce=nonce, context_digest=body.get("context_digest"),
                          payload=body.get("payload"), now=_now())
        _seen(request, workspace_id, who.id)
        return receipt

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
def presence_snapshot(platform) -> dict[tuple[str, str], str]:
    """Copy of the coordinator's process-local member last-seen map.

    The map lives on the running `Platform` (see `Platform.member_presence`), keyed by the real
    workspace and the server-derived actor. It is a liveness hint for the served coordinator:
    no table, no worker registry and no lease.
    """
    return dict(getattr(platform, "member_presence", {}))


def _service(request: Request, workspace_id: str, who: Actor) -> Any:
    """Production composition: setting guard, catalog authorization, then the workspace service."""
    platform = getattr(request.app.state, "platform", None)
    settings = getattr(platform, "settings", None)
    if platform is None or not getattr(settings, "member_cli_enabled", False):
        raise HTTPException(status_code=403, detail=NOT_ENABLED)
    if who is None or not getattr(who, "id", None):
        raise HTTPException(status_code=403, detail="An actor identity is required")
    platform.catalog.authorize(workspace_id, who.id, write=True)
    runtime = platform.workspace(workspace_id)
    service = getattr(runtime, "member_jobs", None)
    if service is None:
        raise HTTPException(status_code=403, detail=NOT_ENABLED)
    return service


def _seen(request: Request, workspace_id: str, actor_id: str) -> None:
    """Mark one authenticated member poll. Called only after a request actually reached the job."""
    presence = getattr(request.app.state.platform, "member_presence", None)
    if presence is not None:
        presence[(workspace_id, actor_id)] = _now().isoformat()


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


def _fields(body: dict[str, Any], allowed: Iterable[str]) -> dict[str, Any]:
    """Exact-key allowlist: an unknown actor/workspace/executable/extra field is refused here."""
    permitted = set(allowed)
    for name in body:
        if name not in permitted:
            raise HTTPException(status_code=400,
                                detail=f"Unknown field in member job request: {_label(name)}")
    return body


def _label(name: object) -> str:
    if isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable():
        return name
    return "<non-text field>"


def _required_nonce(body: dict[str, Any]) -> str:
    nonce = body.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise HTTPException(status_code=400, detail="A lease nonce is required")
    return nonce


def _now() -> datetime:
    return datetime.now(timezone.utc)
