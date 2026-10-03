"""Concrete sqlite3 repositories behind the application Protocols."""

from datetime import datetime
import json
import sqlite3

from agent_platform.domain.entities import Comment, Experiment, Run
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.errors import ConflictError, PermissionDeniedError
from .serialization import decode, encode


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class _VersionedRepository:
    """Shared local mechanics for the two records with optimistic versions."""

    def __init__(self, session, table, cls):
        self.session, self.table, self.cls = session, table, cls

    def get(self, key):
        with self.session.connection() as connection:
            row = connection.execute(
                f"SELECT payload FROM {self.table} WHERE id=? AND workspace_id=?",
                (key, self.session.workspace_id),
            ).fetchone()
        return decode(self.cls, row["payload"]) if row else None

    def save(self, value):
        if value.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace write rejected")
        next_version = value.version + 1
        payload = {**encode(value), "version": next_version}
        try:
            with self.session.transaction(), self.session.connection() as connection:
                if value.version == 0:
                    extra_columns, extra_values = "", ()
                    if isinstance(value, Run):
                        extra_columns = ",experiment_id,request_key"
                        extra_values = (value.experiment_id, value.request_key)
                    parameters = (value.id, value.workspace_id, value.status.value, value.created_at.isoformat(),
                                  next_version, _json(payload), *extra_values)
                    placeholders = ",".join("?" for _ in parameters)
                    connection.execute(
                        f"INSERT INTO {self.table} (id,workspace_id,status,created_at,version,payload{extra_columns}) "
                        f"VALUES ({placeholders})", parameters,
                    )
                else:
                    identity_sql, identity_values = "", ()
                    if isinstance(value, Run):
                        identity_sql = " AND experiment_id=? AND request_key IS ?"
                        identity_values = (value.experiment_id, value.request_key)
                    cursor = connection.execute(
                        f"""UPDATE {self.table} SET status=?,version=?,payload=?
                            WHERE id=? AND workspace_id=? AND version=?{identity_sql}""",
                        (value.status.value, next_version, _json(payload), value.id,
                         value.workspace_id, value.version, *identity_values),
                    )
                    if cursor.rowcount != 1:
                        raise ConflictError("Record changed concurrently; reload before retrying")
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Record identity, request key or experiment reference conflicts") from exc
        value.version = next_version
        return value


class ExperimentRepository(_VersionedRepository):
    def __init__(self, session):
        super().__init__(session, "experiments", Experiment)

    def save(self, value):
        current = self.get(value.id)
        if current and current.frozen:
            immutable = (
                "name", "objective", "change_summary", "code_ref", "notebook_path", "dataset_version",
                "validation_scope", "config", "target_metrics", "tags", "base_experiment_id", "idea_id",
            )
            if not value.frozen or any(getattr(current, key) != getattr(value, key) for key in immutable):
                raise ConflictError("Launched experiment specification is immutable; create a new variant")
        return super().save(value)

    def list(self, workspace_id, *, limit=100):
        if workspace_id != self.session.workspace_id:
            return []
        with self.session.connection() as connection:
            rows = connection.execute(
                "SELECT payload FROM experiments WHERE workspace_id=? ORDER BY created_at DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
        return [decode(Experiment, row["payload"]) for row in rows]


class RunRepository(_VersionedRepository):
    def __init__(self, session):
        super().__init__(session, "runs", Run)

    def find_by_request_key(self, request_key):
        with self.session.connection() as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE request_key=? AND workspace_id=?",
                (request_key, self.session.workspace_id),
            ).fetchone()
        return decode(Run, row["payload"]) if row else None

    def list_for_research_request(self, request_id, *, workspace_id, after=None, limit=25):
        """Runs whose frozen, immutable spec pins this research request.

        The relation is read from the persisted snapshot
        (``execution_spec.research_proposal.request_id``), never from the
        experiment, the creation time or the global run list, so two approved
        attempts of one request stay two rows and an unrelated manual run of the
        same experiment is never linked. The workspace is an explicit argument so
        the session-bound adapter and the global in-memory adapter answer the same
        question; a foreign workspace returns nothing. Ordered like ``list_page``
        so the same ``(created_at, id)`` cursor keeps paging stable.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Run page size must be between 1 and 100")
        if workspace_id != self.session.workspace_id:
            return []
        sql = ("SELECT payload FROM runs WHERE workspace_id=?"
               " AND json_extract(payload,'$.spec_snapshot.execution_spec.research_proposal.request_id')=?")
        values: tuple = (workspace_id, request_id)
        if after is not None:
            created_at, run_id = after
            sql += " AND (created_at>? OR (created_at=? AND id>?))"
            values += (created_at, created_at, run_id)
        sql += " ORDER BY created_at,id LIMIT ?"
        values += (limit,)
        with self.session.connection() as connection:
            rows = connection.execute(sql, values).fetchall()
        return [decode(Run, row["payload"]) for row in rows]

    def list(self, *, workspace_id=None, status: RunStatus | None = None, limit=100):
        if workspace_id and workspace_id != self.session.workspace_id:
            return []
        sql = "SELECT payload FROM runs WHERE workspace_id=?"
        values: tuple = (self.session.workspace_id,)
        if status is not None:
            sql += " AND status=?"
            values += (status.value,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        values += (limit,)
        with self.session.connection() as connection:
            rows = connection.execute(sql, values).fetchall()
        return [decode(Run, row["payload"]) for row in rows]

    def list_page(self, *, after=None, limit=25):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Run page size must be between 1 and 100")
        sql = "SELECT payload FROM runs WHERE workspace_id=?"
        values: tuple = (self.session.workspace_id,)
        if after is not None:
            created_at, run_id = after
            sql += " AND (created_at>? OR (created_at=? AND id>?))"
            values += (created_at, created_at, run_id)
        sql += " ORDER BY created_at,id LIMIT ?"
        values += (limit,)
        with self.session.connection() as connection:
            rows = connection.execute(sql, values).fetchall()
        return [decode(Run, row["payload"]) for row in rows]


class CommentRepository:
    def __init__(self, session):
        self.session = session

    def save(self, value):
        if value.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace comment rejected")
        try:
            with self.session.transaction(), self.session.connection() as connection:
                connection.execute(
                    "INSERT INTO comments(id,workspace_id,run_id,created_at,payload) VALUES(?,?,?,?,?)",
                    (value.id, value.workspace_id, value.run_id, value.created_at.isoformat(), _json(encode(value))),
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Comment identity or run reference conflicts") from exc
        return value

    def list_for_run(self, run_id, after=0, limit=100):
        with self.session.connection() as connection:
            rows = connection.execute(
                "SELECT payload FROM comments WHERE run_id=? AND workspace_id=? ORDER BY created_at,id LIMIT ? OFFSET ?",
                (run_id, self.session.workspace_id,limit,after),
            ).fetchall()
        return [decode(Comment, row["payload"]) for row in rows]


class EventStore:
    def __init__(self, session):
        self.session = session

    def publish(self, event):
        if event.workspace_id != self.session.workspace_id:
            raise PermissionDeniedError("Cross-workspace event rejected")
        try:
            with self.session.transaction(), self.session.connection() as connection:
                cursor = connection.execute(
                    """INSERT INTO events
                       (id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,created_at,payload)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (event.id, event.workspace_id, event.event_type, event.aggregate_type, event.aggregate_id,
                     event.actor_id, event.created_at.isoformat(), _json(event.payload)),
                )
                event.sequence = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Event identity conflicts") from exc
        return event

    def list(self, workspace_id, *, after_sequence=0, limit=200, aggregate_id=None):
        if workspace_id != self.session.workspace_id:
            return []
        with self.session.connection() as connection:
            rows = connection.execute(
                """SELECT sequence,id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,created_at,payload
                   FROM events WHERE workspace_id=? AND sequence>? AND (? IS NULL OR aggregate_id=?)
                   ORDER BY sequence LIMIT ?""",
                (workspace_id, after_sequence, aggregate_id, aggregate_id, limit),
            ).fetchall()
        result = []
        for row in rows:
            result.append(DomainEvent(
                sequence=row["sequence"], id=row["id"], workspace_id=row["workspace_id"],
                event_type=row["event_type"], aggregate_type=row["aggregate_type"],
                aggregate_id=row["aggregate_id"], actor_id=row["actor_id"],
                created_at=datetime.fromisoformat(row["created_at"]), payload=json.loads(row["payload"]),
            ))
        return result
