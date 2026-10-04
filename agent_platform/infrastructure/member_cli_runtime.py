"""Member-local CLI runtime: the exact AgentRuntime contract, carried by a durable stage job."""
from __future__ import annotations

import base64
import json
import time
from typing import Any, Callable

from agent_platform.application.member_job_service import canonical_digest, iso
from agent_platform.ports.agent_runtime import (
    RuntimeCancelled,
    RuntimePermissionRequired,
    RuntimeProgress,
    RuntimeRequest,
    RuntimeResult,
)

DEFAULT_POLL_SECONDS = 0.05
CONTEXT_FIELDS = ("request_id", "role", "prompt", "timeout_seconds", "max_output_bytes")


class MemberCliRuntimeError(RuntimeError):
    """The member-local transport could not carry this stage to a trustworthy result."""


class MemberCliRuntime:
    """Adapter between ResearchService stage calls and one durable member stage job.

    The assignee is the persisted request's immutable creator; nothing here reads an actor,
    assignee or workspace from the agent prompt or from a worker payload.
    """

    def __init__(self, *, workspace_id: str, requests: Any, service: Any, store: Any,
                 poll_seconds: float = DEFAULT_POLL_SECONDS, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._workspace_id = workspace_id
        self._requests = requests
        self._service = service
        self._store = store
        self._poll_seconds = poll_seconds
        self._sleep = sleep
        self._monotonic = monotonic

    def run(self, request: RuntimeRequest, progress: Callable[[RuntimeProgress], None],
            cancelled: Callable[[], bool]) -> RuntimeResult:
        if cancelled():
            raise RuntimeCancelled("the member-local stage was cancelled before it was queued")
        record = self._requests.get_request(self._workspace_id, request.request_id)
        if not isinstance(record, dict):
            raise MemberCliRuntimeError("request is not visible in this workspace")
        record_workspace = record.get("workspace_id")
        if record_workspace is not None and record_workspace != self._workspace_id:
            raise MemberCliRuntimeError("request belongs to a different workspace")
        assignee = record.get("created_by")
        if not isinstance(assignee, str) or not assignee:
            raise MemberCliRuntimeError("the persisted request has no creator to assign the stage to")

        context = {
            "request_id": request.request_id,
            "role": request.role,
            "prompt": request.prompt,
            "timeout_seconds": int(request.timeout_seconds),
            "max_output_bytes": int(request.max_output_bytes),
        }
        content = json.dumps(context, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        digest = canonical_digest(context)
        deadline = _deadline_from(request.timeout_seconds)
        job = self._service.open_stage(
            workspace_id=self._workspace_id, request_id=request.request_id, role=request.role,
            assignee_actor_id=assignee, prompt=content, context_digest=digest,
            deadline_at=deadline, now=_utcnow(),
        )
        progress(RuntimeProgress(stage=request.role, message="waiting for the member CLI worker"))

        started = self._monotonic()
        while True:
            if cancelled():
                self._persist_cancel(job.id, assignee)
                raise RuntimeCancelled("the member-local stage was cancelled while waiting")
            state = self._service.metadata(job_id=job.id, workspace_id=self._workspace_id, actor_id=assignee)
            if state["state"] == "done":
                return self._result(job.id, request, assignee)
            if state["state"] in ("quarantined", "cancelled"):
                self._uncertain(job.id, assignee, progress,
                                "the member-local stage ended as uncertain and needs review")
                raise RuntimePermissionRequired("member-local stage is uncertain")
            if self._monotonic() - started >= request.timeout_seconds:
                if state["state"] in ("claimed", "cancelling"):
                    self._uncertain(job.id, assignee, progress,
                                    "the claimed stage stopped responding; review the member CLI run")
                    raise RuntimePermissionRequired("member-local stage is uncertain")
                self._quarantine(job.id, assignee, "stage deadline exceeded before any claim")
                raise TimeoutError("member-local stage exceeded its absolute deadline")
            self._sleep(self._poll_seconds)

    # -- helpers ---------------------------------------------------------------
    def _result(self, job_id: str, request: RuntimeRequest, assignee: str) -> RuntimeResult:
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

    def _persist_cancel(self, job_id: str, assignee: str) -> None:
        try:
            self._service.request_cancel(job_id=job_id, workspace_id=self._workspace_id,
                                         actor_id=assignee, now=_utcnow())
        except Exception:  # noqa: BLE001 - a cancel intent that is already terminal is fine
            pass

    def _uncertain(self, job_id: str, assignee: str, progress: Callable[[RuntimeProgress], None], message: str) -> None:
        self._quarantine(job_id, assignee, message)
        try:
            progress(RuntimeProgress(stage="member_local", message=message, permission_required=True))
        except RuntimePermissionRequired:
            return

    def _quarantine(self, job_id: str, assignee: str, message: str) -> None:
        try:
            self._service.quarantine(job_id=job_id, workspace_id=self._workspace_id, actor_id=assignee,
                                     reason=message, now=_utcnow())
        except Exception:  # noqa: BLE001 - already-quarantined is the same closed outcome
            pass


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _deadline_from(timeout_seconds: int) -> str:
    from datetime import timedelta
    return iso(_utcnow() + timedelta(seconds=int(timeout_seconds)))