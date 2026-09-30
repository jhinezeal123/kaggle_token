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


class JobQueue(Protocol):
    def enqueue(self, kind: str, payload: dict[str, Any]) -> Job: ...
    def dequeue(self) -> Job | None: ...
    def ack(self, job: Job) -> None: ...
    def fail(self, job: Job, error: str, *, retry: bool = True) -> None: ...
