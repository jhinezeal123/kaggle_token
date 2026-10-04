"""SQLite member stage jobs, living beside the existing workspace tables."""
from __future__ import annotations

from typing import Any, Callable, ContextManager
import json
import sqlite3
import uuid

from agent_platform.ports.member_jobs import MemberStageJob


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)

TABLE = "member_stage_jobs"
COLUMNS = (
    "id,workspace_id,request_id,role,actor_id,prompt,context_digest,deadline_at,state,"
    "lease_nonce,leased_until,result_digest,result_payload,cancel_requested,last_error,"
    "created_at,updated_at"
)


class SqliteMemberJobsStore:
    """Concrete store. `session()` yields a connection with `sqlite3.Row` rows."""

    def __init__(self, session: Callable[[], ContextManager[sqlite3.Connection]]) -> None:
        self._session = session

    @staticmethod
    def _row(row: sqlite3.Row) -> MemberStageJob:
        return MemberStageJob(
            id=row["id"], workspace_id=row["workspace_id"], request_id=row["request_id"],
            role=row["role"], actor_id=row["actor_id"], prompt=row["prompt"],
            context_digest=row["context_digest"], deadline_at=row["deadline_at"],
            state=row["state"], lease_nonce=row["lease_nonce"], leased_until=row["leased_until"],
            result_digest=row["result_digest"], result_payload=row["result_payload"],
            cancel_requested=bool(row["cancel_requested"]), last_error=row["last_error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def insert(self, job: MemberStageJob) -> MemberStageJob:
        with self._session() as connection:
            connection.execute(
                f"INSERT INTO {TABLE} ({COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job.id, job.workspace_id, job.request_id, job.role, job.actor_id, job.prompt,
                 job.context_digest, job.deadline_at, job.state, job.lease_nonce, job.leased_until,
                 job.result_digest, job.result_payload, int(job.cancel_requested), job.last_error,
                 job.created_at, job.updated_at),
            )
        return job

    def claim_oldest(self, *, workspace_id: str, actor_id: str, nonce: str, leased_until: str) -> MemberStageJob | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT id FROM {TABLE} WHERE workspace_id=? AND actor_id=? AND state='queued' "
                "ORDER BY created_at,id LIMIT 1",
                (workspace_id, actor_id),
            ).fetchone()
            if row is None:
                return None
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='claimed',lease_nonce=?,leased_until=?,updated_at=? "
                "WHERE id=? AND state='queued'",
                (nonce, leased_until, leased_until, row["id"]),
            )
            if updated.rowcount != 1:
                return None
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (row["id"],)).fetchone())

    def renew(self, job_id: str, *, nonce: str, leased_until: str) -> MemberStageJob | None:
        with self._session() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET leased_until=?,updated_at=? WHERE id=? AND lease_nonce=? "
                "AND state IN ('claimed','cancelling')",
                (leased_until, leased_until, job_id, nonce),
            )
            if updated.rowcount != 1:
                return None
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone())

    def get(self, job_id: str) -> MemberStageJob | None:
        with self._session() as connection:
            row = connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone()
        return None if row is None else self._row(row)

    def mark_cancelling(self, job_id: str) -> MemberStageJob | None:
        with self._session() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='cancelling',cancel_requested=1,updated_at=? "
                "WHERE id=? AND state IN ('queued','claimed')",
                (job_id, job_id),
            )
            if updated.rowcount != 1:
                return None
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone())

    def finish(self, job_id: str, *, nonce: str, digest: str, payload: str) -> tuple[MemberStageJob, bool]:
        with self._session() as connection:
            current = connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone()
            if current is None:
                raise KeyError(job_id)
            if current["state"] == "done":
                if current["lease_nonce"] == nonce and current["result_digest"] == digest:
                    return self._row(current), True
                raise PermissionError("fenced replay")
            if current["state"] != "claimed" or current["lease_nonce"] != nonce:
                raise PermissionError("fenced result")
            connection.execute(
                f"UPDATE {TABLE} SET state='done',result_digest=?,result_payload=?,updated_at=? "
                "WHERE id=? AND lease_nonce=? AND state='claimed'",
                (digest, payload, digest, job_id, nonce),
            )
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone()), False

    def confirm_cancel(self, job_id: str, *, nonce: str) -> MemberStageJob | None:
        with self._session() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='cancelled',updated_at=? WHERE id=? AND state='cancelling' "
                "AND lease_nonce=?",
                (nonce, job_id, nonce),
            )
            if updated.rowcount != 1:
                return None
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone())

    def quarantine(self, job_id: str, reason: str) -> MemberStageJob | None:
        with self._session() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='quarantined',last_error=?,updated_at=? "
                "WHERE id=? AND state IN ('queued','claimed','cancelling')",
                (reason, reason, job_id),
            )
            if updated.rowcount != 1:
                return None
            return self._row(connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone())

    def quarantine_expired(self, now: str) -> list[str]:
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT id FROM {TABLE} WHERE state IN ('claimed','cancelling') AND leased_until<=?",
                (now,),
            ).fetchall()
            for row in rows:
                connection.execute(
                    f"UPDATE {TABLE} SET state='quarantined',last_error=?,updated_at=? WHERE id=?",
                    ("claim expired; execution may have started", now, row["id"]),
                )
        return [row["id"] for row in rows]

    def quarantine_claimed(self, reason: str) -> list[str]:
        with self._session() as connection:
            rows = connection.execute(f"SELECT id FROM {TABLE} WHERE state='claimed'").fetchall()
            for row in rows:
                connection.execute(
                    f"UPDATE {TABLE} SET state='quarantined',last_error=? WHERE id=?", (reason, row["id"])
                )
        return [row["id"] for row in rows]

    def note(self, job_id: str, *, event_type: str, actor_id: str | None, payload: dict[str, Any]) -> None:
        with self._session() as connection:
            job = connection.execute(
                f"SELECT workspace_id,request_id FROM {TABLE} WHERE id=?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            connection.execute(
                "INSERT INTO events (id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,"
                "created_at,payload) VALUES(?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), job["workspace_id"], event_type, "member_stage_job", job_id,
                 actor_id, payload.get("at", ""), _json(payload)),
            )

    def count_events(self, job_id: str) -> int:
        with self._session() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM events WHERE aggregate_type='member_stage_job' AND aggregate_id=?",
                (job_id,),
            ).fetchone()[0])