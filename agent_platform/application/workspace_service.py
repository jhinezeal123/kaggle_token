from agent_platform.domain.entities import Workspace
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.repositories import WorkspaceRepository


class WorkspaceService:
    def __init__(self, repo: WorkspaceRepository, events: EventPublisher) -> None:
        self._repo = repo
        self._events = events

    def create(self, *, name: str, slug: str, actor_id: str, description: str = "") -> Workspace:
        workspace = Workspace(name=name, slug=slug, created_by=actor_id, description=description)
        self._repo.save(workspace)
        self._events.publish(DomainEvent(
            workspace_id=workspace.id,
            event_type="workspace.created",
            aggregate_type="workspace",
            aggregate_id=workspace.id,
            actor_id=actor_id,
            payload={"name": name, "slug": slug},
        ))
        return workspace

    def list(self):
        return self._repo.list()
