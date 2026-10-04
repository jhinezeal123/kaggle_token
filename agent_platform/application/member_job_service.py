"""Member-local stage job service: bounded, fenced, never executed twice."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from agent_platform.ports.member_jobs import (
    MemberJobBounds,
    MemberJobConflict,
    MemberJobsStore,
    MemberStageJob,
)

DEFAULT_PROMPT_MAX_BYTES = 64 * 1024
DEFAULT_RESULT_MAX_BYTES = 256 * 1024
LEASE_SECONDS = 60
SAFE_SUFFIXES = (".py", ".md", ".json", ".txt", ".diff", ".patch", ".cfg", ".toml", ".yaml", ".yml")


def canonical_digest(payload: object) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _safe_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or ".." in name.split("/"):
        return False
    if "/" in name[:-1] and name.rsplit("/", 1)[0].startswith("."):
        return False
    return name.endswith(SAFE_SUFFIXES)


class MemberJobService:
    def __init__(self, store: MemberJobsStore, *, prompt_max_bytes: int = DEFAULT_PROMPT_MAX_BYTES,
                 result_max_bytes: int = DEFAULT_RESULT_MAX_BYTES, lease_seconds: int = LEASE_SECONDS) -> None:
        self._store = store
        self._prompt_max = prompt_max_bytes
        self._result_max = result_max_bytes
        self._lease_seconds = lease_seconds

    def open_stage(self, *, workspace_id: str, request_id: str, role: str, assignee_actor_id: str,
                   prompt: str, context_digest: str, deadline_at: str, now: datetime) -> MemberStageJob:
        if len(prompt.encode("utf-8")) > self._prompt_max:
            raise MemberJobBounds("prompt exceeds the bounded transfer budget")
        if role not in ("planner", "coder", "checker", "analyst"):
            raise MemberJobConflict("unknown stage role")
        stamp = _iso(now)
        job = MemberStageJob(
            id=str(uuid.uuid4()), workspace_id=workspace_id, request_id=request_id, role=role,
            actor_id=assignee_actor_id, prompt=prompt, context_digest=context_digest,
            deadline_at=deadline_at, state="queued", created_at=stamp, updated_at=stamp,
        )
        self._store.insert(job)
        self._store.note(job.id, event_type="member_stage_job.queued", actor_id=assignee_actor_id,
                         payload={"at": stamp, "role": role, "request_id": request_id})
        return job

    def claim(self, *, workspace_id: str, actor_id: str, now: datetime) -> MemberStageJob | None:
        return self._store.claim_oldest(
            workspace_id=workspace_id, actor_id=actor_id, nonce=uuid.uuid4().hex,
            leased_until=_iso(now + timedelta(seconds=self._lease_seconds)),
        )

    def status(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str | None = None) -> dict:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id or job.actor_id != actor_id:
            raise MemberJobConflict("job is not visible to this actor and workspace")
        return {"job_id": job.id, "state": job.state, "role": job.role, "request_id": job.request_id,
                "cancel_requested": job.state == "cancelling",
                "deadline_at": job.deadline_at, "updated_at": job.updated_at, "result_digest": job.result_digest}

    def heartbeat(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str, now: datetime) -> dict:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id or job.actor_id != actor_id:
            raise MemberJobConflict("job is not visible to this actor and workspace")
        renewed = self._store.renew(job_id, nonce=nonce, leased_until=_iso(now + timedelta(seconds=self._lease_seconds)))
        if renewed is None:
            raise MemberJobConflict("lease is not held by this nonce")
        return {"state": renewed.state, "cancel_requested": renewed.state == "cancelling",
                "leased_until": renewed.leased_until}

    def request_cancel(self, *, job_id: str, workspace_id: str, actor_id: str, now: datetime) -> dict:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id:
            raise MemberJobConflict("job is not in this workspace")
        mark = self._store.mark_cancelling(job_id)
        if mark is None:
            raise MemberJobConflict("job cannot be cancelled from its current state")
        self._store.note(job_id, event_type="member_stage_job.cancel_requested", actor_id=actor_id,
                         payload={"at": _iso(now)})
        return {"state": mark.state}

    def submit_result(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str,
                      context_digest: str, payload: dict, now: datetime) -> dict:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id or job.actor_id != actor_id:
            raise MemberJobConflict("job is not visible to this actor and workspace")
        if job.context_digest != context_digest:
            raise MemberJobConflict("frozen request context changed")
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        if len(text.encode("utf-8")) > self._result_max:
            raise MemberJobBounds("result exceeds the bounded transfer budget")
        files = payload.get("files") or {}
        if not isinstance(files, dict) or any(not _safe_name(name) for name in files):
            raise MemberJobConflict("result carries an unsafe file name")
        if payload.get("role") != job.role:
            raise MemberJobConflict("result role does not match the claimed stage")
        try:
            stored, replayed = self._store.finish(job_id, nonce=nonce, digest=canonical_digest(payload), payload=text)
        except PermissionError as exc:
            raise MemberJobConflict(str(exc)) from exc
        if replayed:
            return {"state": stored.state, "replayed": True, "result_digest": stored.result_digest}
        self._store.note(job_id, event_type="member_stage_job.done", actor_id=actor_id,
                         payload={"at": _iso(now), "result_digest": stored.result_digest})
        return {"state": stored.state, "replayed": False, "result_digest": stored.result_digest}

    def confirm_cancel(self, *, job_id: str, workspace_id: str, actor_id: str, nonce: str, now: datetime) -> dict:
        job = self._store.get(job_id)
        if job is None or job.workspace_id != workspace_id or job.actor_id != actor_id:
            raise MemberJobConflict("job is not visible to this actor and workspace")
        if job.state != "cancelling":
            raise MemberJobConflict("cancel was not requested for this job")
        done = self._store.confirm_cancel(job_id, nonce=nonce)
        if done is None:
            raise MemberJobConflict("lease is not held by this nonce")
        self._store.note(job_id, event_type="member_stage_job.cancelled", actor_id=actor_id,
                         payload={"at": _iso(now)})
        return {"state": done.state}

    def quarantine_expired(self, *, now: datetime) -> list[str]:
        return self._store.quarantine_expired(_iso(now))

    def quarantine_on_startup(self) -> list[str]:
        return self._store.quarantine_claimed("claim survived a coordinator restart; review required")

    def quarantine(self, *, job_id: str, reason: str, now: datetime) -> dict:
        job = self._store.quarantine(job_id, reason)
        if job is None:
            raise MemberJobConflict("job cannot be quarantined from its current state")
        self._store.note(job_id, event_type="member_stage_job.quarantined", actor_id=None,
                         payload={"at": _iso(now), "reason": reason})
        return {"state": job.state, "reason": reason}


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()