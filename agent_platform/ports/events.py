from typing import Protocol, Sequence

from agent_platform.domain.events import DomainEvent


class EventPublisher(Protocol):
    def publish(self, event: DomainEvent) -> DomainEvent: ...


class EventReader(Protocol):
    def list(self, workspace_id: str, *, after_sequence: int = 0, limit: int = 200,
             aggregate_id: str | None = None) -> Sequence[DomainEvent]: ...
