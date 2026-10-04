"""Narrow member-local stage job port (owner-declared storage contract)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

MEMBER_JOB_STATES = ("queued", "claimed", "cancelling", "cancelled", "done", "quarantined")


class MemberJobError(Exception):
    """Base class for member stage job storage failures."""


class MemberJobConflict(MemberJobError):
    """A fenced write was refused: wrong nonce, actor, scope or digest."""


class MemberJobBounds(MemberJobError):
    """A payload exceeded the bounded transfer budget."""


@dataclass
class MemberStageJob:
    id: str
    workspace_id: str
    request_id: str
    role: str
    actor_id: str
    prompt: str
    context_digest: str
    deadline_at: str
    state: str
    lease_nonce: str | None = None
    leased_until: str | None = None
    result_digest: str | None = None
    result_payload: str | None = None
    cancel_requested: bool = False
    last_error: str | None = None
    created_at: str = ""
    updated_at: str = ""


class MemberJobsStore(Protocol):
    def insert(self, job: MemberStageJob) -> MemberStageJob: ...
    def claim_oldest(self, *, workspace_id: str, actor_id: str, nonce: str, leased_until: str) -> MemberStageJob | None: ...
    def renew(self, job_id: str, *, nonce: str, leased_until: str) -> MemberStageJob | None: ...
    def get(self, job_id: str) -> MemberStageJob | None: ...
    def mark_cancelling(self, job_id: str) -> MemberStageJob | None: ...
    def finish(self, job_id: str, *, nonce: str, digest: str, payload: str) -> tuple[MemberStageJob, bool]: ...
    def confirm_cancel(self, job_id: str, *, nonce: str) -> MemberStageJob | None: ...
    def quarantine(self, job_id: str, reason: str) -> MemberStageJob | None: ...
    def quarantine_expired(self, now: str) -> list[str]: ...
    def quarantine_claimed(self, reason: str) -> list[str]: ...
    def note(self, job_id: str, *, event_type: str, actor_id: str | None, payload: dict[str, Any]) -> None: ...
    def count_events(self, job_id: str) -> int: ...