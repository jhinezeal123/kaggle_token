from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from agent_platform.domain.entities import utcnow
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.jobs import Job
from .schema import jobs


class JobQueue:
    def __init__(self, session, *, lease_seconds=60, max_attempts=3):
        self.session, self.lease_seconds, self.max_attempts = session, lease_seconds, max_attempts

    @staticmethod
    def _job(row):
        return Job(**{key: row[key] for key in (
            "id", "kind", "payload", "attempts", "available_at", "last_error", "lease_token",
        )})

    def enqueue(self, kind, payload, *, dedup_key=None):
        job = Job(kind=kind, payload=payload)
        with self.session.transaction(), self.session.connection() as conn:
            statement = insert(jobs).values(
                id=job.id, kind=kind, payload=payload, state="pending", attempts=0,
                available_at=job.available_at, dedup_key=dedup_key,
            ).on_conflict_do_nothing(index_elements=[jobs.c.dedup_key]).returning(jobs)
            row = conn.execute(statement).mappings().first()
            if row is None:
                row = conn.execute(select(jobs).where(jobs.c.dedup_key == dedup_key)).mappings().one()
                if row["kind"] != kind or row["payload"] != payload:
                    raise ConflictError("Job deduplication key used for a different operation")
        return self._job(row)

    def dequeue(self):
        now = utcnow()
        with self.session.transaction(), self.session.connection() as conn:
            # Exhausted crashed jobs are retained as failed, never silently dropped.
            conn.execute(update(jobs).where(
                jobs.c.state == "running", jobs.c.leased_until <= now, jobs.c.attempts >= self.max_attempts,
            ).values(state="failed", lease_token=None, leased_until=None, last_error="Worker lease expired at retry limit"))
            row = conn.execute(select(jobs).where(
                jobs.c.attempts < self.max_attempts,
                or_(and_(jobs.c.state == "pending", jobs.c.available_at <= now),
                    and_(jobs.c.state == "running", jobs.c.leased_until <= now)),
            ).order_by(case((jobs.c.kind == "run.cancel", 0), else_=1), jobs.c.available_at)
                .with_for_update(skip_locked=True).limit(1)).mappings().first()
            if not row:
                return None
            row = conn.execute(update(jobs).where(jobs.c.id == row["id"]).values(
                state="running", attempts=row["attempts"] + 1, lease_token=uuid4().hex,
                leased_until=now + timedelta(seconds=self.lease_seconds),
            ).returning(jobs)).mappings().one()
        return self._job(row)

    def _complete(self, job, **values):
        if not job.lease_token:
            raise ConflictError("Job has no active lease")
        with self.session.transaction(), self.session.connection() as conn:
            result = conn.execute(update(jobs).where(
                jobs.c.id == job.id, jobs.c.state == "running", jobs.c.lease_token == job.lease_token,
                jobs.c.leased_until > utcnow(),
            ).values(**values))
            if result.rowcount != 1:
                raise ConflictError("Job lease expired or was reclaimed by another worker")

    def ack(self, job):
        self._complete(job, state="done", lease_token=None, leased_until=None)

    def renew(self, job):
        self._complete(job, leased_until=utcnow() + timedelta(seconds=self.lease_seconds))

    def fail(self, job, error, *, retry=True):
        retry = retry and job.attempts < self.max_attempts
        self._complete(
            job, state="pending" if retry else "failed", last_error=error,
            available_at=utcnow() + timedelta(seconds=min(2 ** job.attempts, 60)),
            lease_token=None, leased_until=None,
        )
