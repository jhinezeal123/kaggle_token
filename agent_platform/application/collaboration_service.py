from contextlib import nullcontext
from agent_platform.application.run_service import RunService
from agent_platform.domain.entities import Comment
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.repositories import CommentRepository
from agent_platform.ports.transactions import UnitOfWork


class CollaborationService:
    def __init__(self, comments: CommentRepository, runs: RunService, events: EventPublisher, uow: UnitOfWork | None = None) -> None:
        self._comments = comments
        self._runs = runs
        self._events = events
        self._transaction = uow.transaction if uow else nullcontext

    def comment_on_run(self, run_id: str, *, author_id: str, body: str) -> Comment:
        run = self._runs.require(run_id)
        text = body.strip()
        if not text:
            raise ValueError("comment body cannot be empty")
        comment = Comment(
            workspace_id=run.workspace_id,
            run_id=run.id,
            experiment_id=run.experiment_id,
            author_id=author_id,
            body=text,
        )
        with self._transaction():
            self._comments.save(comment)
            self._events.publish(DomainEvent(
                workspace_id=run.workspace_id,
                event_type="comment.created",
                aggregate_type="run",
                aggregate_id=run.id,
                actor_id=author_id,
                payload={"comment_id": comment.id, "body": text},
            ))
        return comment

    def list_run_comments(self, run_id: str, *, after: int = 0, limit: int = 100):
        if type(after) is not int or not 0<=after<=1_000_000_000 or type(limit) is not int or not 1<=limit<=500:
            raise ValueError("Comment page bounds are invalid")
        self._runs.require(run_id)
        return self._comments.list_for_run(run_id,after=after,limit=limit)
