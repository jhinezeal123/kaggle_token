"""SQLite member stage jobs: small compare-and-set statements on the workspace DB."""
from __future__ import annotations

import json
import uuid
from typing import Any

from agent_platform.infrastructure.persistence.session import SQLiteSession
from agent_platform.ports.member_jobs import MemberStageJob

TABLE = "member_stage_jobs"
COLUMNS = (
    "id,workspace_id,request_id,role,actor_id,prompt,context_digest,deadline_at,state,"
    "lease_nonce,leased_until,result_digest,result_payload,cancel_requested,last_error,"
    "created_at,updated_at"
)


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class SqliteMemberJobsStore:
    def __init__(self, session: SQLiteSession) -> None:
        self._session = session

    @staticmethod
    def _row(row: Any) -> MemberStageJob:
        return MemberStageJob(
            id=row["id"], workspace_id=row["workspace_id"], request_id=row["request_id"],
            role=row["role"], actor_id=row["actor_id"], prompt=row["prompt"],
            context_digest=row["context_digest"], deadline_at=row["deadline_at"], state=row["state"],
            lease_nonce=row["lease_nonce"], leased_until=row["leased_until"],
            result_digest=row["result_digest"], result_payload=row["result_payload"],
            cancel_requested=bool(row["cancel_requested"]), last_error=row["last_error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def _one(self, connection: Any, job_id: str) -> MemberStageJob | None:
        row = connection.execute(f"SELECT {COLUMNS} FROM {TABLE} WHERE id=?", (job_id,)).fetchone()
        return None if row is None else self._row(row)

    def insert(self, job: MemberStageJob, *, now: str) -> MemberStageJob:
        with self._session.transaction(), self._session.connection() as connection:
            connection.execute(
                f"INSERT INTO {TABLE} ({COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job.id, job.workspace_id, job.request_id, job.role, job.actor_id, job.prompt,
                 job.context_digest, job.deadline_at, job.state, None, None, None, None,
                 int(job.cancel_requested), None, now, now),
            )
        return job

    def claim_oldest(self, *, workspace_id: str, actor_id: str, nonce: str, now: str, leased_until: str) -> MemberStageJob | None:
        with self._session.transaction(), self._session.connection() as connection:
            row = connection.execute(
                f"SELECT id FROM {TABLE} WHERE workspace_id=? AND actor_id=? AND state='queued' "
                "AND deadline_at>? ORDER BY created_at,id LIMIT 1",
                (workspace_id, actor_id, now),
            ).fetchone()
            if row is None:
                return None
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='claimed',lease_nonce=?,updated_at=?,"
                "leased_until=MIN(?,deadline_at) "
                "WHERE id=? AND state='queued' AND deadline_at>?",
                (nonce, now, leased_until, row["id"], now),
            )
            if updated.rowcount != 1:
                return None
            return self._one(connection, row["id"])

    def renew(self, job_id: str, *, nonce: str, now: str, leased_until: str) -> MemberStageJob | None:
        with self._session.transaction(), self._session.connection() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET leased_until=?,updated_at=? WHERE id=? AND lease_nonce=? "
                "AND state IN ('claimed','cancelling') AND leased_until>? AND deadline_at>?",
                (leased_until, now, job_id, nonce, now, now),
            )
            if updated.rowcount != 1:
                return None
            return self._one(connection, job_id)

    def get(self, job_id: str) -> MemberStageJob | None:
        with self._session.connection() as connection:
            return self._one(connection, job_id)

    def cancel_unclaimed(self, job_id: str, *, now: str) -> MemberStageJob | None:
        with self._session.transaction(), self._session.connection() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='cancelled',cancel_requested=1,updated_at=? "
                "WHERE id=? AND state='queued' AND lease_nonce IS NULL",
                (now, job_id),
            )
            if updated.rowcount != 1:
                return None
            return self._one(connection, job_id)

    def mark_cancelling(self, job_id: str, *, now: str) -> MemberStageJob | None:
        with self._session.transaction(), self._session.connection() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='cancelling',cancel_requested=1,updated_at=? "
                "WHERE id=? AND state='claimed' AND lease_nonce IS NOT NULL",
                (now, job_id),
            )
            if updated.rowcount != 1:
                return None
            return self._one(connection, job_id)

    def finish(self, job_id: str, *, nonce: str, now: str, digest: str, payload: str) -> tuple[MemberStageJob | None, bool]:
        with self._session.transaction(), self._session.connection() as connection:
            current = self._one(connection, job_id)
            if current is None:
                return None, False
            if current.state == "done":
                if current.lease_nonce == nonce and current.result_digest == digest:
                    return current, True
                return None, False
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='done',result_digest=?,result_payload=?,updated_at=? "
                "WHERE id=? AND lease_nonce=? AND state='claimed' AND leased_until>? AND deadline_at>?",
                (digest, payload, now, job_id, nonce, now, now),
            )
            if updated.rowcount != 1:
                latest = self._one(connection, job_id)
                if latest is not None and latest.state == "done" and latest.result_digest == digest and latest.lease_nonce == nonce:
                    return latest, True
                return None, False
            return self._one(connection, job_id), False

    def fail(self, job_id: str, *, nonce: str, context_digest: str, now: str, digest: str, payload: str,
             error: str) -> tuple[MemberStageJob | None, bool]:
        """Fenced failed receipt: the claim must still be live, and the outcome is quarantine only.

        The compare-and-set requires the held nonce, the frozen context digest, a live lease and an
        unexpired absolute deadline, so a late or forged receipt writes nothing. An identical
        terminal receipt replays without a write; the row never reaches `done`. `digest` fences the
        worker's bounded incoming receipt (identical replays, different conflicts) while `payload`
        and `error` hold only the documented failure code and its fixed operator hint.
        """
        with self._session.transaction(), self._session.connection() as connection:
            current = self._one(connection, job_id)
            if current is None:
                return None, False
            if self._is_identical_failure(current, nonce=nonce, digest=digest):
                return current, True
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='quarantined',result_digest=?,result_payload=?,last_error=?,updated_at=? "
                "WHERE id=? AND lease_nonce=? AND context_digest=? AND state IN ('claimed','cancelling') "
                "AND leased_until>? AND deadline_at>?",
                (digest, payload, error, now, job_id, nonce, context_digest, now, now),
            )
            if updated.rowcount != 1:
                latest = self._one(connection, job_id)
                if latest is not None and self._is_identical_failure(latest, nonce=nonce, digest=digest):
                    return latest, True
                return None, False
            return self._one(connection, job_id), False

    @staticmethod
    def _is_identical_failure(job: MemberStageJob, *, nonce: str, digest: str) -> bool:
        return (job.state == "quarantined" and job.lease_nonce == nonce
                and job.result_digest == digest)

    def confirm_cancel(self, job_id: str, *, nonce: str, now: str) -> tuple[MemberStageJob | None, bool]:
        """The worker's proven stop acknowledgement, recorded once.

        A second acknowledgement from the same held nonce is a replay: the persisted cancellation is
        returned without another write, so a retrying worker cannot duplicate the terminal event.
        """
        with self._session.transaction(), self._session.connection() as connection:
            current = self._one(connection, job_id)
            if current is None:
                return None, False
            if self._already_acknowledged(current, nonce=nonce):
                return current, True
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='cancelled',updated_at=? WHERE id=? AND state='cancelling' "
                "AND lease_nonce=?",
                (now, job_id, nonce),
            )
            if updated.rowcount != 1:
                latest = self._one(connection, job_id)
                if latest is not None and self._already_acknowledged(latest, nonce=nonce):
                    return latest, True
                return None, False
            return self._one(connection, job_id), False

    @staticmethod
    def _already_acknowledged(job: MemberStageJob, *, nonce: str) -> bool:
        return job.state == "cancelled" and job.lease_nonce == nonce and bool(job.cancel_requested)

    def quarantine(self, job_id: str, reason: str, *, now: str) -> MemberStageJob | None:
        with self._session.transaction(), self._session.connection() as connection:
            updated = connection.execute(
                f"UPDATE {TABLE} SET state='quarantined',last_error=?,updated_at=? "
                "WHERE id=? AND state IN ('queued','claimed','cancelling')",
                (reason, now, job_id),
            )
            if updated.rowcount != 1:
                return None
            return self._one(connection, job_id)

    def quarantine_expired(self, now: str) -> list[str]:
        with self._session.transaction(), self._session.connection() as connection:
            rows = connection.execute(
                f"SELECT id FROM {TABLE} WHERE (state='queued' AND deadline_at<=?) "
                "OR (state IN ('claimed','cancelling') AND (leased_until<=? OR deadline_at<=?))",
                (now, now, now),
            ).fetchall()
            ids = [row["id"] for row in rows]
            for job_id in ids:
                connection.execute(
                    f"UPDATE {TABLE} SET state='quarantined',last_error=?,updated_at=? WHERE id=?",
                    ("deadline or lease expired; execution may have started", now, job_id),
                )
        return ids

    def quarantine_outstanding_on_startup(self, reason: str, *, now: str) -> list[str]:
        """Every still-outstanding job becomes reviewable; a restart never leaves one claimable.

        A queued job is included: once its parent request has been parked by the restart, nothing in
        this process will run that stage, so an unclaimed row would only sit there waiting for a
        worker that must not pick it up. Terminal rows are never touched.
        """
        with self._session.transaction(), self._session.connection() as connection:
            rows = connection.execute(
                f"SELECT id FROM {TABLE} WHERE state IN ('queued','claimed','cancelling')"
            ).fetchall()
            ids = [row["id"] for row in rows]
            for job_id in ids:
                connection.execute(
                    f"UPDATE {TABLE} SET state='quarantined',last_error=?,updated_at=? WHERE id=?",
                    (reason, now, job_id),
                )
        return ids

    def append_event(self, job_id: str, *, event_type: str, actor_id: str | None, payload: dict[str, Any]) -> None:
        with self._session.transaction(), self._session.connection() as connection:
            job = connection.execute(
                f"SELECT workspace_id,updated_at FROM {TABLE} WHERE id=?", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            connection.execute(
                "INSERT INTO events (id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,"
                "created_at,payload) VALUES(?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), job["workspace_id"], event_type, "member_stage_job", job_id,
                 actor_id, payload["at"], _dumps(payload)),
            )

    def event_count(self, job_id: str) -> int:
        """Test-only helper: production code never counts events through the protocol."""
        with self._session.connection() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM events WHERE aggregate_type='member_stage_job' AND aggregate_id=?",
                (job_id,),
            ).fetchone()[0])

    def event_types(self, job_id: str) -> list[str]:
        """Test-only helper."""
        with self._session.connection() as connection:
            return [row[0] for row in connection.execute(
                "SELECT event_type FROM events WHERE aggregate_type='member_stage_job' AND aggregate_id=? "
                "ORDER BY sequence", (job_id,),
            )]