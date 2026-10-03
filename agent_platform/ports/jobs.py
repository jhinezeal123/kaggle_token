from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import uuid4

from agent_platform.domain.entities import utcnow


@dataclass(slots=True)
class Job:
    kind: str
    payload: dict[str, Any]
    id: str = field(default_factory=lambda: f"job_{uuid4().hex}")
    attempts: int = 0
    available_at: datetime = field(default_factory=utcnow)
    last_error: str | None = None
    lease_token: str | None = None
    leased_until: datetime | None = None


class JobQueue(Protocol):
    """A dedup key keeps one intent: same kind/payload returns its job; conflicting reuse fails."""
    def counts_by_state(self) -> dict[str, int]:
        """Return read-only state counts without exposing queued payloads or error text."""
        ...
    def enqueue(self, kind: str, payload: dict[str, Any], *, dedup_key: str | None = None) -> Job: ...
    def dequeue(self, *, kind: str | None = None, require_execution: bool = False) -> Job | None: ...
    def ack(self, job: Job) -> None: ...
    def fail(self, job: Job, error: str, *, retry: bool = True, retry_after_seconds: int | None = None) -> None: ...
    def quarantine_submission(self, run_id: str, reason: str) -> None:
        """Make any possibly launched run.submit intent permanently non-runnable."""
        ...
    def adopt_submission(self, run_id: str) -> Job | None:
        """Fence the old submit claim under the unique startup coordinator, for the same attempt only."""
        ...
    def reconcile_submission(self, run_id: str) -> Job | None:
        """Reclaim a quarantined submit only after its exact adapter handle is verified."""
        ...
    def settle_submission(self, run_id: str) -> int:
        """Settle this run's submit intent after exact terminal output validation; never requeue it."""
        ...
