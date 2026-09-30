from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .entities import new_id, utcnow


@dataclass(slots=True)
class DomainEvent:
    workspace_id: str
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    actor_id: str | None = None
    id: str = field(default_factory=lambda: new_id("evt"))
    sequence: int | None = None
    created_at: datetime = field(default_factory=utcnow)
