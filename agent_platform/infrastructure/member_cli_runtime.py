"""Member-local CLI runtime: the exact AgentRuntime contract, carried by a durable stage job."""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from agent_platform.application.member_job_service import MemberJobService, canonical_digest, iso
from agent_platform.ports.agent_runtime import (
    RuntimeCancelled,
    RuntimePermissionRequired,
    RuntimeProgress,
    RuntimeRequest,
    RuntimeResult,
)
from agent_platform.ports.member_jobs import MEMBER_WORKER_HINT, MemberJobConflict, MemberJobsStore

DEFAULT_POLL_SECONDS = 0.5
# How long one stage waits for a member connector to claim it before the request is handed back to
# its author with the one action that unblocks it; the unclaimed job is quarantined for review.
DEFAULT_CLAIM_WAIT_SECONDS = 30.0
CANCEL_ACK_SECONDS = 5.0
LOCAL_ROOT_PLACEHOLDER = "."


class MemberCliRuntimeError(RuntimeError):
    """The member-local transport could not carry this stage to a trustworthy result."""


class RequestLookup(Protocol):
    """The one request-store capability this adapter needs."""

    def get_request(self, workspace_id: str, request_id: str) -> dict | None: ...


def localize_prompt(prompt: str, workdir: object) -> str:
    """Replace coordinator absolute workdir occurrences (plain, POSIX, Windows, JSON-escaped)."""
    text = prompt
    raw = str(workdir or "")
    variants = {raw, raw.replace("\\", "/"), raw.replace("/", "\\")}
    if raw:
        variants.add(json.dumps(raw)[1:-1])
    for variant in sorted((item for item in variants if item), key=len, reverse=True):
        text = text.replace(variant, LOCAL_ROOT_PLACEHOLDER)
    return text


class MemberCliRuntime:
    """Adapter between ResearchService stage calls and one durable member stage job.

    The assignee is the persisted request's immutable creator; nothing here reads an actor,
    assignee or workspace from the agent prompt or from a worker payload.
    """

    def __init__(self, *, workspace_id: str, requests: RequestLookup, service: MemberJobService,
                 store: MemberJobsStore, poll_seconds: float = DEFAULT_POLL_SECONDS,
                 claim_wait_seconds: float = DEFAULT_CLAIM_WAIT_SECONDS,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._workspace_id = workspace_id
        self._requests = requests
        self._service = service
        self._store = store
        self._poll_seconds = poll_seconds
        self._claim_wait_seconds = claim_wait_seconds
        self._sleep = sleep
        self._monotonic = monotonic

    def run(self, request: RuntimeRequest, progress: Callable[[RuntimeProgress], None],
            cancelled: Callable[[], bool]) -> RuntimeResult:
        record = self._requests.get_request(self._workspace_id, request.request_id)
        if not isinstance(record, dict):
            raise MemberCliRuntimeError("request is not visible in this workspace")
        record_workspace = record.get("workspace_id")
        if record_workspace is not None and record_workspace != self._workspace_id:
            raise MemberCliRuntimeError("request belongs to a different workspace")
        assignee = record.get("created_by")
        if not isinstance(assignee, str) or not assignee:
            raise MemberCliRuntimeError("the persisted request has no creator to assign the stage to")
        if cancelled():
            raise RuntimeCancelled("the member-local stage was cancelled before it was queued")

        context = {
            "request_id": request.request_id,
            "role": request.role,
            "prompt": localize_prompt(request.prompt, request.workdir),
            "timeout_seconds": int(request.timeout_seconds),
            "max_output_bytes": int(request.max_output_bytes),
        }
        content = json.dumps(context, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        digest = canonical_digest(context)
        job = self._service.open_stage(
            workspace_id=self._workspace_id, request_id=request.request_id, role=request.role,
            assignee_actor_id=assignee, prompt=content, context_digest=digest,
            deadline_at=_deadline_from(request.timeout_seconds), now=_utcnow(),
        )
        progress(RuntimeProgress(stage=request.role, message="waiting for the member CLI worker"))

        started = self._monotonic()
        claim_horizon = min(self._claim_wait_seconds, float(request.timeout_seconds))
        while True:
            state = self._service.metadata(job_id=job.id, workspace_id=self._workspace_id, actor_id=assignee)
            job_state = state["state"]
            if job_state == "done":
                return self._result(job.id, request)
            if job_state in ("quarantined", "cancelled"):
                self._uncertain(job.id, assignee, progress,
                                "the member-local stage ended as uncertain and needs review")
                raise RuntimePermissionRequired("member-local stage is uncertain")
            if cancelled():
                self._handle_cancel(job.id, assignee, request, started, progress)
            elapsed = self._monotonic() - started
            if elapsed >= request.timeout_seconds:
                if job_state in ("claimed", "cancelling"):
                    self._uncertain(job.id, assignee, progress,
                                    "the claimed stage stopped responding; review the member CLI run")
                    raise RuntimePermissionRequired("member-local stage is uncertain")
                self._quarantine(job.id, assignee, "stage deadline exceeded before any claim")
                raise TimeoutError("member-local stage exceeded its absolute deadline")
            if job_state == "queued" and elapsed >= claim_horizon:
                # No member connector claimed this stage. Nothing in this process would ever consume
                # a result for it, so the outstanding job is quarantined for review instead of being
                # left claimable as an orphan, and the request goes back to its author with the one
                # honest action: start the connector, then submit again. Nothing ran here.
                self._quarantine(job.id, assignee, "no member connector claimed this stage in time")
                raise RuntimePermissionRequired(MEMBER_WORKER_HINT)
            self._sleep(self._poll_seconds)

    # -- cancellation ----------------------------------------------------------
    def _handle_cancel(self, job_id: str, assignee: str, request: RuntimeRequest, started: float,
                       progress: Callable[[RuntimeProgress], None]) -> None:
        cancelled_at = self._monotonic()
        outcome, detail = self._request_cancel(job_id, assignee)
        if outcome == "confirmed":
            raise RuntimeCancelled("the member-local stage stopped with confirmation")
        if outcome == "cancelling":
            if self._await_stop_ack(job_id, assignee, started, cancelled_at, request.timeout_seconds):
                raise RuntimeCancelled("the member CLI acknowledged the stop")
            self._uncertain(job_id, assignee, progress,
                            "cancellation was requested but no stop acknowledgement arrived")
            raise RuntimePermissionRequired("member-local stage is uncertain")
        self._uncertain(job_id, assignee, progress, f"cancellation could not be confirmed ({detail})")
        raise RuntimePermissionRequired("member-local stage is uncertain")

    def _request_cancel(self, job_id: str, assignee: str) -> tuple[str, str]:
        try:
            outcome = self._service.request_cancel(job_id=job_id, workspace_id=self._workspace_id,
                                                   actor_id=assignee, now=_utcnow())
        except MemberJobConflict as exc:
            return self._reread_cancel(job_id, assignee, str(exc))
        if outcome.get("proven_unsent"):
            return "confirmed", "proven unsent"
        return "cancelling", str(outcome.get("state"))

    def _reread_cancel(self, job_id: str, assignee: str, detail: str) -> tuple[str, str]:
        state = self._service.metadata(job_id=job_id, workspace_id=self._workspace_id, actor_id=assignee)["state"]
        if state == "cancelled":
            return "confirmed", "already terminal"
        if state == "cancelling":
            return "cancelling", detail
        return "unconfirmed", state

    def _await_stop_ack(self, job_id: str, assignee: str, started: float, cancelled_at: float,
                        timeout_seconds: int) -> bool:
        """Wait for the stop acknowledgement from the moment cancellation was observed.

        The acknowledgement window is relative to cancellation time and is clamped by the stage's
        original absolute deadline, so a cancellation that arrives late in a long stage still gets
        its full acknowledgement window instead of a zero-length one.
        """
        horizon = min(cancelled_at + CANCEL_ACK_SECONDS, started + timeout_seconds)
        while self._monotonic() < horizon:
            state = self._service.metadata(job_id=job_id, workspace_id=self._workspace_id,
                                           actor_id=assignee)["state"]
            if state == "cancelled":
                return True
            if state in ("quarantined", "done"):
                return False
            self._sleep(self._poll_seconds)
        return False

    # -- results and outcomes --------------------------------------------------
    def _result(self, job_id: str, request: RuntimeRequest) -> RuntimeResult:
        job = self._store.get(job_id)
        payload_text = getattr(job, "result_payload", None)
        if not isinstance(payload_text, str):
            raise MemberCliRuntimeError("the finished stage has no persisted payload")
        payload = json.loads(payload_text)
        text = payload.get("text")
        if not isinstance(text, str):
            raise MemberCliRuntimeError("the persisted stage result has no text")
        files: dict[str, bytes] = {}
        total = 0
        for name, encoded in (payload.get("files") or {}).items():
            try:
                content = base64.b64decode(encoded, validate=True)
            except Exception as exc:  # noqa: BLE001 - any malformed encoding is a refusal
                raise MemberCliRuntimeError(f"stage file {name} is not valid base64") from exc
            total += len(content)
            if total > request.max_output_bytes:
                raise MemberCliRuntimeError("stage result exceeds the requested output budget")
            files[name] = content
        if len(text.encode("utf-8")) + total > request.max_output_bytes:
            raise MemberCliRuntimeError("stage result exceeds the requested output budget")
        return RuntimeResult(text=text, files=files)

    def _uncertain(self, job_id: str, assignee: str, progress: Callable[[RuntimeProgress], None], message: str) -> str:
        quarantine_state = self._quarantine(job_id, assignee, message)
        progress(RuntimeProgress(stage="member_local", message=message, permission_required=True))
        return quarantine_state

    def _quarantine(self, job_id: str, assignee: str, message: str) -> str:
        try:
            self._service.quarantine(job_id=job_id, workspace_id=self._workspace_id, actor_id=assignee,
                                     reason=message, now=_utcnow())
            return "quarantined"
        except MemberJobConflict as exc:
            state = self._service.metadata(job_id=job_id, workspace_id=self._workspace_id,
                                           actor_id=assignee)["state"]
            if state in ("quarantined", "cancelled", "done"):
                return state
            raise MemberJobConflict(f"{exc}; current state is {state}") from exc


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _deadline_from(timeout_seconds: int) -> str:
    return iso(_utcnow() + timedelta(seconds=int(timeout_seconds)))