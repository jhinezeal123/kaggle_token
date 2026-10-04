"""Member-local stage job service: bounded, fenced, deadline-aware, single transaction per use case."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_platform.domain.text_safety import SECRET_TEXT
from agent_platform.ports.member_jobs import (
    LIVE_STATES,
    STAGE_ROLES,
    MemberJobBounds,
    MemberJobConflict,
    MemberJobsStore,
    MemberStageJob,
)
from agent_platform.ports.transactions import UnitOfWork

DEFAULT_PROMPT_MAX_BYTES = 64 * 1024
DEFAULT_RESULT_MAX_BYTES = 256 * 1024
DEFAULT_LEASE_SECONDS = 60
ALLOWED_SUFFIXES = (".py", ".md", ".json", ".txt", ".diff", ".patch", ".cfg", ".toml", ".yaml", ".yml")
MAX_SEGMENT = 64
MAX_PATH = 180
SAFE_METADATA_FIELDS = ("job_id", "state", "role", "request_id", "cancel_requested", "deadline_at", "updated_at")


def _canonical_text(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_digest(payload: object) -> str:
    return hashlib.sha256(_canonical_text(payload).encode("utf-8")).hexdigest()


def iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def safe_relative_name(value: object) -> bool:
    """Reject absolute, drive, colon, backslash, dot and control-character file names."""
    if not isinstance(value, str) or not value:
        return False
    if len(value) > MAX_PATH or value.startswith(("/", "\\")):
        return False
    if "\\" in value or ":" in value:
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    segments = value.split("/")
    if any(segment in ("", ".", "..") or len(segment) > MAX_SEGMENT for segment in segments):
        return False
    return value.endswith(ALLOWED_SUFFIXES)


class MemberJobService:
    def __init__(self, uow: UnitOfWork, store: MemberJobsStore, *,
                 prompt_max_bytes: int = DEFAULT_PROMPT_MAX_BYTES,
                 result_max_bytes: int = DEFAULT_RESULT_MAX_BYTES,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS) -> None:
        self._uow = uow
        self._store = store
        self._prompt_max = prompt_max_bytes
        self._result_max = result_max_bytes
        self._lease_seconds = lease_seconds

    # -- owner/coordinator side -------------------------------------------------
    def open_stage(self, *, workspace_id: str, request_id: str, role: str, assignee_actor_id: str,
                   prompt: str, context_digest: str, deadline_at: str, now: datetime) -> MemberStageJob:
        if not isinstance(prompt, str):
            raise MemberJobConflict("prompt must be text")
        if len(prompt.encode("utf-8")) > self._prompt_max:
            raise MemberJobBounds("prompt exceeds the bounded transfer budget")
        if role not in STAGE_ROLES:
            raise MemberJobConflict("unknown stage role")
        deadline_at = canonical_deadline(deadline_at)
        stamp = iso(now)
        job = MemberStageJob(
            id=str(uuid.uuid4()), workspace_id=workspace_id, request_id=request_id, role=role,
            actor_id=assignee_actor_id, prompt=prompt, context_digest=context_digest,
            deadline_at=deadline_at, state="queued", created_at=stamp, updated_at=stamp,
        )
        with self._uow.transaction():
            self._store.insert(job, now=stamp)
            self._store.append_event(job.id, event_type="member_stage_job.queued",
                                     actor_id=assignee_actor_id,
                                     payload={"at": stamp, "role": role, "request_id": request_id})
        return job

    def request_cancel(self, *, job_id: str, workspace_id: str, actor_id: str, now: datetime) -> dict:
        job = self._visible(job_id, workspace_id, actor_id)
        stamp = iso(now)
        with self._uow.transaction():
            if job.state == "queued" and job.lease_nonce is None:
                done = self._store.cancel_unclaimed(job_id, now=stamp)
                if done is None:
                    raise MemberJobConflict("job state changed while cancelling")
                self._store.append_event(job_id, event_type="member_stage_job.cancelled", actor_id=actor_id,
                                         payload={"at": stamp, "reason": "cancelled before any claim"})
                return {"state": done.state, "proven_unsent": True}
            mark = self._store.mark_cancelling(job_id, now=stamp)
            if mark is None:
                raise MemberJobConflict("job cannot be cancelled from its current state")
            self._store.append_event(job_id, event_type="member_stage_job.cancel_requested", actor_id=actor_id,
                                     payload={"at": stamp})
            return {"state": mark.state, "proven_unsent": False}

    def quarantine_expired(self, *, now: datetime) -> list[str]:
        stamp = iso(now)
        with self._uow.transaction():
            ids = self._store.quarantine_expired(stamp)
            for job_id in ids:
                self._store.append_event(job_id, event_type="member_stage_job.quarantined", actor_id=None,
                                         payload={"at": stamp, "reason": "deadline or lease expired"})
        return ids

    def quarantine_on_startup(self, *, now: datetime) -> list[str]:
        """Every outstanding job is quarantined for review: nothing is claimable after a restart."""
        stamp = iso(now)
        reason = "stage job survived a coordinator restart; review required"
        with self._uow.transaction():
            ids = self._store.quarantine_outstanding_on_startup(reason, now=stamp)
            for job_id in ids:
                self._store.append_event(job_id, event_type="member_stage_job.quarantined", actor_id=None,
                                         payload={"at": stamp, "reason": reason})
        return ids

    # -- worker side ------------------------------------------------------------
    def claim(self, *, workspace_id: str, actor_id: str, now: datetime) -> MemberStageJob | None:
        stamp = iso(now)
        upper = iso(now + timedelta(seconds=self._lease_seconds))
        job = self._store.claim_oldest(workspace_id=workspace_id, actor_id=actor_id,
                                       nonce=uuid.uuid4().hex, now=stamp, leased_until=upper)
        if job is None:
            return None
        return job


    def status(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str | None = None) -> dict:
        job = self._visible(job_id, workspace_id, actor_id)
        if nonce is not None and job.lease_nonce is not None and nonce != job.lease_nonce:
            raise MemberJobConflict("status nonce does not match the held lease")
        if nonce is None and job.state in LIVE_STATES:
            raise MemberJobConflict("a live claim requires its lease nonce")
        return {"job_id": job.id, "state": job.state, "role": job.role, "request_id": job.request_id,
                "cancel_requested": job.state == "cancelling" or bool(job.cancel_requested),
                "deadline_at": job.deadline_at, "updated_at": job.updated_at,
                "result_digest": job.result_digest}

    def metadata(self, *, job_id: str, workspace_id: str, actor_id: str) -> dict:
        """Authorised human read: safe fields only, explicitly not a nonce check."""
        job = self._visible(job_id, workspace_id, actor_id)
        full = {"job_id": job.id, "state": job.state, "role": job.role, "request_id": job.request_id,
                "cancel_requested": job.state == "cancelling" or bool(job.cancel_requested),
                "deadline_at": job.deadline_at, "updated_at": job.updated_at}
        return {key: full[key] for key in SAFE_METADATA_FIELDS}

    def heartbeat(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str, now: datetime) -> dict:
        job = self._visible(job_id, workspace_id, actor_id)
        stamp = iso(now)
        deadline = _parse(job.deadline_at)
        leased_until = iso(min(now + timedelta(seconds=self._lease_seconds), deadline))
        renewed = self._store.renew(job_id, nonce=nonce, now=stamp, leased_until=leased_until)
        if renewed is None:
            raise MemberJobConflict("lease is not held by this nonce, or it expired")
        return {"state": renewed.state, "cancel_requested": renewed.state == "cancelling",
                "leased_until": renewed.leased_until, "updated_at": renewed.updated_at}

    def submit_result(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str,
                      context_digest: str, payload: Any, now: datetime) -> dict:
        job = self._visible(job_id, workspace_id, actor_id)
        if not isinstance(context_digest, str) or not context_digest:
            raise MemberJobConflict("a frozen context digest is required")
        if job.context_digest != context_digest:
            raise MemberJobConflict("frozen request context changed")
        if job.state == "done":
            if job.lease_nonce == nonce and job.result_digest == self._canonical_or_conflict(payload):
                return {"state": "done", "replayed": True, "result_digest": job.result_digest}
            raise MemberJobConflict("a different result was already finalised")
        text = _validated_result(payload, job, self._result_max)
        stamp = iso(now)
        digest = canonical_digest(payload)
        with self._uow.transaction():
            stored, replayed = self._store.finish(job_id, nonce=nonce, now=stamp, digest=digest, payload=text)
            if stored is None:
                raise MemberJobConflict("result is fenced: wrong nonce, expired lease or cancelled job")
            if not replayed:
                self._store.append_event(job_id, event_type="member_stage_job.done", actor_id=actor_id,
                                         payload={"at": stamp, "result_digest": stored.result_digest})
        return {"state": stored.state, "replayed": replayed, "result_digest": stored.result_digest}

    def submit_failure(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str,
                       context_digest: str, error: Any, now: datetime) -> dict:
        """Record one fenced failed worker receipt: quarantine for review, never success.

        The receipt is accepted only from the actor that holds the live claim, with the frozen
        context digest and an unexpired lease and absolute deadline. The code must be one of the
        documented ``FAILURE_CODES`` and the published record carries that code and its fixed
        operator hint only: the worker's raw message is bounded and hashed for replay/conflict
        fencing, and is never written to the job row, the timeline or the response. Nothing here
        marks the job done, reports success or queues another attempt.
        """
        job = self._visible(job_id, workspace_id, actor_id)
        if not isinstance(context_digest, str) or not context_digest:
            raise MemberJobConflict("a frozen context digest is required")
        if job.context_digest != context_digest:
            raise MemberJobConflict("frozen request context changed")
        code, hint, digest = failure_receipt(error)
        text = failure_text(code)
        receipt = {"outcome": "failed", "code": code, "hint": hint}
        stamp = iso(now)
        with self._uow.transaction():
            stored, replayed = self._store.fail(job_id, nonce=nonce, context_digest=context_digest,
                                                now=stamp, digest=digest,
                                                payload=_canonical_text(receipt), error=text)
            if stored is None:
                raise MemberJobConflict(
                    "failed receipt is fenced: wrong nonce or context, or the claim is no longer live")
            if not replayed:
                self._store.append_event(job_id, event_type="member_stage_job.quarantined",
                                         actor_id=actor_id,
                                         payload={"at": stamp, "reason": "worker reported a failed stage",
                                                  "result_digest": stored.result_digest, "code": code,
                                                  "hint": hint})
        return {"state": stored.state, "replayed": replayed, "result_digest": stored.result_digest,
                "code": code, "hint": hint}

    def confirm_cancel(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str, now: datetime) -> dict:
        self._visible(job_id, workspace_id, actor_id)
        stamp = iso(now)
        with self._uow.transaction():
            done, replayed = self._store.confirm_cancel(job_id, nonce=nonce, now=stamp)
            if done is None:
                raise MemberJobConflict(
                    "stop acknowledgement does not match a pending cancellation on the held lease")
            if not replayed:
                self._store.append_event(job_id, event_type="member_stage_job.cancelled", actor_id=actor_id,
                                         payload={"at": stamp})
        return {"state": done.state, "replayed": replayed}

    def quarantine(self, *, job_id: str, workspace_id: str, actor_id: str, reason: str, now: datetime) -> dict:
        self._visible(job_id, workspace_id, actor_id)
        stamp = iso(now)
        with self._uow.transaction():
            job = self._store.quarantine(job_id, reason, now=stamp)
            if job is None:
                raise MemberJobConflict("job cannot be quarantined from its current state")
            self._store.append_event(job_id, event_type="member_stage_job.quarantined", actor_id=None,
                                     payload={"at": stamp, "reason": reason})
        return {"state": job.state, "reason": reason}

    # -- helpers ---------------------------------------------------------------
    def _visible(self, job_id: str, workspace_id: str, actor_id: str) -> MemberStageJob:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id or job.actor_id != actor_id:
            raise MemberJobConflict("job is not visible to this actor and workspace")
        return job

    def _canonical_or_conflict(self, payload: Any) -> str:
        try:
            return canonical_digest(payload)
        except (TypeError, ValueError) as exc:
            raise MemberJobConflict("result payload is not serialisable") from exc


def _validated_result(payload: Any, job: MemberStageJob, result_max_bytes: int) -> str:
    if not isinstance(payload, dict):
        raise MemberJobConflict("result payload must be an object")
    if payload.get("role") != job.role:
        raise MemberJobConflict("result role does not match the claimed stage")
    text = payload.get("text", "")
    if not isinstance(text, str):
        raise MemberJobConflict("result text must be text")
    if SECRET_TEXT.search(text):
        raise MemberJobConflict("result text appears to carry a credential or private key")
    files = payload.get("files") or {}
    if not isinstance(files, dict):
        raise MemberJobConflict("result files must be an object")
    for name, content in files.items():
        if not safe_relative_name(name):
            raise MemberJobConflict("result carries an unsafe file name")
        if not isinstance(content, str):
            raise MemberJobConflict("result file contents must be encoded text")
        # The same strict decode the runtime applies to the persisted payload, so nothing the
        # coordinator stores can be content this guard never inspected.
        try:
            decoded = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MemberJobConflict("result file contents are not valid base64") from exc
        if SECRET_TEXT.search(decoded.decode("utf-8", errors="ignore")):
            raise MemberJobConflict("a result file appears to carry a credential or private key")
    try:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MemberJobConflict("result payload is not serialisable") from exc
    if len(body.encode("utf-8")) > result_max_bytes:
        raise MemberJobBounds("result exceeds the bounded transfer budget")
    return body


FAILURE_CODES = ("agent_not_authenticated", "cli_exit", "cli_timeout", "invalid_output", "worker_error")
FAILURE_HINTS = {
    "agent_not_authenticated": "the agent CLI is not signed in on the member machine",
    "cli_exit": "the agent CLI exited with a failure status on the member machine",
    "cli_timeout": "the agent CLI passed this stage's timeout on the member machine",
    "invalid_output": "the agent CLI produced output this stage cannot accept",
    "worker_error": "the member worker could not complete this stage",
}
FAILURE_MESSAGE_MAX_BYTES = 512


def failure_code(error: object) -> str:
    """Validate one failed worker receipt and answer its documented failure code.

    The accepted shape is exactly ``{"code": "<documented code>", "message": "<bounded raw text>"}``.
    The code is matched by exact membership of ``FAILURE_CODES`` -- no pattern, so a trailing newline
    or a near-miss spelling can never pass -- and the raw message is only bounded here; it is never
    persisted, returned or published, so the worker's stderr stays on the member machine.
    """
    if not isinstance(error, dict):
        raise MemberJobConflict("failed receipt error must be an object")
    if set(error) - {"code", "message"}:
        raise MemberJobConflict("failed receipt error carries an unknown field")
    code = error.get("code")
    if not isinstance(code, str) or code not in FAILURE_CODES:
        raise MemberJobConflict("failed receipt error code is not one of the documented failure codes")
    message = error.get("message", "")
    if not isinstance(message, str):
        raise MemberJobConflict("failed receipt error message must be text")
    if len(message.encode("utf-8")) > FAILURE_MESSAGE_MAX_BYTES:
        raise MemberJobConflict("failed receipt error message exceeds the bounded digest budget")
    return code


def failure_receipt(error: object) -> tuple[str, str, str]:
    """``(documented code, fixed operator hint, digest of the bounded incoming error object)``.

    The digest is computed over the worker's own bounded receipt, so an identical raw receipt replays
    and a different raw receipt conflicts. Only the code and its fixed hint travel any further.
    """
    code = failure_code(error)
    digest = canonical_digest({"outcome": "failed", "code": code, "message": error.get("message", "")})
    return code, FAILURE_HINTS[code], digest


def failure_text(code: str) -> str:
    """The one safe operator line for a documented failure code."""
    return f"{code}: {FAILURE_HINTS[code]}"


def canonical_deadline(value: object) -> str:
    """Normalize an absolute stage deadline to the canonical UTC ISO form the SQL compares."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise MemberJobConflict("stage deadline must carry a timezone")
        return iso(value)
    if not isinstance(value, str) or not value:
        raise MemberJobConflict("stage deadline is required")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise MemberJobConflict("stage deadline is not a valid timestamp") from exc
    if moment.tzinfo is None:
        raise MemberJobConflict("stage deadline must carry a timezone")
    return iso(moment)


def _parse(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)