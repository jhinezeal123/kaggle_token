"""Narrow member-local stage job port: storage, service contract and the transaction boundary.

The three terminal-receipt writes -- `finish`, `fail` and `confirm_cancel` -- are compare-and-set
operations answering `(job, replayed)`: the returned job is the persisted row, and `replayed` is true
when the identical receipt was already recorded and nothing was written. A `None` job means the write
was refused and the database was left unchanged. Every other method keeps the plain return type
declared below.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

MEMBER_JOB_STATES = ("queued", "claimed", "cancelling", "cancelled", "done", "quarantined")
STAGE_ROLES = ("planner", "coder", "checker", "analyst")
LIVE_STATES = ("claimed", "cancelling")
# The one agent profile the coordinator's member-local research service is authorized for, and the
# two honest member actions: one when the connector is not running, one when the owner has not
# enabled it at all. Neither promises that an earlier stage job will still execute.
MEMBER_LOCAL_PROFILE = "member-local"
MEMBER_WORKER_HINT = ("Start the foreground member connector for this workspace on your own machine, then "
                      "submit this request again: the coordinator never runs this stage itself, and no "
                      "earlier stage job will execute.")
MEMBER_WORKER_ENABLE = ("Owner must enable the member-local connector for this coordinator "
                        "(MEMBER_CLI_ENABLED=true) and restart it, then the workspace writer starts the "
                        "foreground member connector and submits this request again: nothing ran here and "
                        "no coordinator runtime was used.")


class MemberJobError(Exception):
    """Base class for member stage job failures."""


class MemberJobConflict(MemberJobError):
    """A fenced or unauthorised write was refused; nothing changed."""


class MemberJobBounds(MemberJobError):
    """A prompt or result exceeded the bounded transfer budget."""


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
    def insert(self, job: MemberStageJob, *, now: str) -> MemberStageJob: ...
    def claim_oldest(self, *, workspace_id: str, actor_id: str, nonce: str, now: str, leased_until: str) -> MemberStageJob | None: ...
    def renew(self, job_id: str, *, nonce: str, now: str, leased_until: str) -> MemberStageJob | None: ...
    def get(self, job_id: str) -> MemberStageJob | None: ...
    def cancel_unclaimed(self, job_id: str, *, now: str) -> MemberStageJob | None: ...
    def mark_cancelling(self, job_id: str, *, now: str) -> MemberStageJob | None: ...
    def finish(self, job_id: str, *, nonce: str, now: str, digest: str, payload: str) -> tuple[MemberStageJob | None, bool]: ...
    def fail(self, job_id: str, *, nonce: str, context_digest: str, now: str, digest: str, payload: str,
             error: str) -> tuple[MemberStageJob | None, bool]: ...
    def confirm_cancel(self, job_id: str, *, nonce: str, now: str) -> tuple[MemberStageJob | None, bool]: ...
    def quarantine(self, job_id: str, reason: str, *, now: str) -> MemberStageJob | None: ...
    def quarantine_expired(self, now: str) -> list[str]: ...
    def quarantine_outstanding_on_startup(self, reason: str, *, now: str) -> list[str]: ...
    def append_event(self, job_id: str, *, event_type: str, actor_id: str | None, payload: dict[str, Any]) -> None: ...