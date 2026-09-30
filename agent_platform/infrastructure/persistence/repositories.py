from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from agent_platform.domain.entities import Comment, Experiment, Run
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.errors import ConflictError, PermissionDeniedError
from . import schema
from .serialization import decode, encode


class _VersionedRepository:
    """Shared SQL mechanics, not a public generic repository contract."""
    def __init__(self, session, table, cls):
        self.session, self.table, self.cls = session, table, cls

    def get(self, key):
        with self.session.connection() as conn:
            payload = conn.execute(select(self.table.c.payload).where(
                self.table.c.id == key, self.table.c.workspace_id == self.session.workspace_id,
            )).scalar_one_or_none()
        return decode(self.cls, payload) if payload is not None else None

    def save(self, value):
        if value.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace write rejected")
        version = value.version + 1
        payload = {**encode(value), "version": version}
        values = dict(status=value.status.value, version=version, payload=payload)
        if isinstance(value, Run):
            values.update(experiment_id=value.experiment_id, request_key=value.request_key)
        try:
            with self.session.transaction(), self.session.connection() as conn:
                if value.version == 0:
                    conn.execute(insert(self.table).values(
                        id=value.id, workspace_id=value.workspace_id, created_at=value.created_at, **values,
                    ))
                else:
                    result = conn.execute(update(self.table).where(
                        self.table.c.id == value.id, self.table.c.workspace_id == value.workspace_id,
                        self.table.c.version == value.version,
                    ).values(**values))
                    if result.rowcount != 1:
                        raise ConflictError("Record changed concurrently; reload before retrying")
        except IntegrityError as exc:
            raise ConflictError("Record identity, request key or experiment reference conflicts") from exc
        value.version = version
        return value


class ExperimentRepository(_VersionedRepository):
    def __init__(self, session):
        super().__init__(session, schema.experiments, Experiment)

    def save(self, value):
        current = self.get(value.id)
        if current and current.frozen:
            immutable = ("name", "objective", "change_summary", "code_ref", "notebook_path", "dataset_version",
                         "validation_scope", "config", "target_metrics", "tags", "base_experiment_id", "idea_id")
            if not value.frozen or any(getattr(current, key) != getattr(value, key) for key in immutable):
                raise ConflictError("Launched experiment specification is immutable; create a new variant")
        return super().save(value)

    def list(self, workspace_id, *, limit=100):
        if workspace_id != self.session.workspace_id:
            return []
        with self.session.connection() as conn:
            return [decode(Experiment, row) for row in conn.execute(select(schema.experiments.c.payload).where(
                schema.experiments.c.workspace_id == workspace_id
            ).order_by(schema.experiments.c.created_at.desc()).limit(limit)).scalars()]


class RunRepository(_VersionedRepository):
    def __init__(self, session):
        super().__init__(session, schema.runs, Run)

    def find_by_request_key(self, request_key):
        with self.session.connection() as conn:
            row = conn.execute(select(schema.runs.c.payload).where(
                schema.runs.c.request_key == request_key, schema.runs.c.workspace_id == self.session.workspace_id,
            )).scalar_one_or_none()
        return decode(Run, row) if row is not None else None

    def list(self, *, workspace_id=None, status: RunStatus | None = None, limit=100):
        if workspace_id and workspace_id != self.session.workspace_id:
            return []
        statement = select(schema.runs.c.payload).where(schema.runs.c.workspace_id == self.session.workspace_id)
        if status is not None:
            statement = statement.where(schema.runs.c.status == status.value)
        with self.session.connection() as conn:
            return [decode(Run, row) for row in conn.execute(
                statement.order_by(schema.runs.c.created_at.desc()).limit(limit)
            ).scalars()]


class CommentRepository:
    def __init__(self, session):
        self.session = session

    def save(self, value):
        if value.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace comment rejected")
        with self.session.transaction(), self.session.connection() as conn:
            conn.execute(insert(schema.comments).values(
                id=value.id, workspace_id=value.workspace_id, run_id=value.run_id,
                created_at=value.created_at, payload=encode(value),
            ))
        return value

    def list_for_run(self, run_id):
        with self.session.connection() as conn:
            return [decode(Comment, row) for row in conn.execute(select(schema.comments.c.payload).where(
                schema.comments.c.run_id == run_id, schema.comments.c.workspace_id == self.session.workspace_id,
            ).order_by(schema.comments.c.created_at)).scalars()]


class EventStore:
    def __init__(self, session):
        self.session = session

    def publish(self, event):
        if event.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace event rejected")
        with self.session.transaction(), self.session.connection() as conn:
            event.sequence = conn.execute(insert(schema.events).values(
                id=event.id, workspace_id=event.workspace_id, event_type=event.event_type,
                aggregate_type=event.aggregate_type, aggregate_id=event.aggregate_id,
                actor_id=event.actor_id, created_at=event.created_at, payload=event.payload,
            ).returning(schema.events.c.sequence)).scalar_one()
        return event

    def list(self, workspace_id, *, after_sequence=0, limit=200):
        if workspace_id != self.session.workspace_id:
            return []
        with self.session.connection() as conn:
            return [DomainEvent(**dict(row)) for row in conn.execute(select(schema.events).where(
                schema.events.c.workspace_id == workspace_id, schema.events.c.sequence > after_sequence,
            ).order_by(schema.events.c.sequence).limit(limit)).mappings()]
