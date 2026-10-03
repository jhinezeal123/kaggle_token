"""Durable SQLite job intents with transactionally fenced claims."""

from datetime import datetime, timedelta
import json
import uuid

from agent_platform.domain.entities import utcnow
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.jobs import Job


def _stamp(value):
    return value.isoformat(timespec="microseconds")


def _job(row):
    return Job(
        id=row["id"], kind=row["kind"], payload=json.loads(row["payload"]),
        attempts=row["attempts"], available_at=datetime.fromisoformat(row["available_at"]),
        last_error=row["last_error"], lease_token=row["lease_token"],
        leased_until=datetime.fromisoformat(row["leased_until"]) if row["leased_until"] else None,
    )


class JobQueue:
    def __init__(self, session, *, lease_seconds=60, max_attempts=3):
        self.session = session
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts

    def counts_by_state(self):
        """Count durable jobs for this workspace without reading payloads or errors."""
        counts = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        with self.session.connection() as connection:
            rows = connection.execute("SELECT state,COUNT(*) AS count FROM jobs GROUP BY state").fetchall()
        for row in rows:
            if row["state"] in counts:
                counts[row["state"]] = row["count"]
        return counts

    def enqueue(self, kind, payload, *, dedup_key=None):
        job = Job(kind=kind, payload=payload)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.session.transaction(), self.session.connection() as connection:
            cursor = connection.execute(
                """INSERT INTO jobs(id,kind,payload,state,attempts,available_at,dedup_key)
                   VALUES(?,?,?,'pending',0,?,?)
                   ON CONFLICT(dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING""",
                (job.id, kind, encoded, _stamp(job.available_at), dedup_key),
            )
            if cursor.rowcount == 0:
                row = connection.execute("SELECT * FROM jobs WHERE dedup_key=?", (dedup_key,)).fetchone()
                if row is None or row["kind"] != kind or row["payload"] != encoded:
                    raise ConflictError("Job deduplication key used for a different operation")
                job = _job(row)
        return job

    def dequeue(self, *, kind=None, require_execution=False):
        now = utcnow()
        with self.session.transaction(), self.session.connection() as connection:
            connection.execute(
                """UPDATE jobs SET state='failed',lease_token=NULL,leased_until=NULL,
                     last_error='Worker lease expired at retry limit'
                   WHERE state='running' AND kind!='run.submit' AND leased_until<=? AND attempts>=?""",
                (_stamp(now), self.max_attempts),
            )
            # A tracking refresh is a bounded read, but a lost worker lease
            # still leaves its external request outcome ambiguous. Quarantine
            # it; only a new owner request can create another refresh job.
            connection.execute(
                """UPDATE tracking_sync_state SET status='ERROR',active_job_id=NULL,
                     last_attempt_at=?,error_category='INTERRUPTED'
                   WHERE status IN ('QUEUED','RUNNING') AND active_job_id IN (
                     SELECT id FROM jobs WHERE kind='tracking.refresh' AND state='running' AND leased_until<=?)""",
                (_stamp(now), _stamp(now)),
            )
            connection.execute(
                """UPDATE jobs SET state='failed',lease_token=NULL,leased_until=NULL,
                     last_error='Tracking refresh interrupted; explicit refresh required'
                   WHERE kind='tracking.refresh' AND state='running' AND leased_until<=?""",
                (_stamp(now),),
            )
            executable_clause = ""
            if require_execution:
                executable_clause = " AND json_type(jobs.payload,'$.execution_spec')='object'"
            row = connection.execute(
                """SELECT * FROM jobs WHERE attempts<? AND
                     ((state='pending' AND available_at<=?) OR
                      (state='running' AND kind!='run.submit' AND leased_until<=?))
                      AND (? IS NULL OR kind=?)""" + executable_clause + " ORDER BY CASE WHEN kind='run.cancel' THEN 0 ELSE 1 END, available_at, id LIMIT 1",
                (self.max_attempts, _stamp(now), _stamp(now), kind, kind),
            ).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            attempts = row["attempts"] + 1
            leased_until = _stamp(now + timedelta(seconds=self.lease_seconds))
            connection.execute(
                """UPDATE jobs SET state='running',attempts=?,lease_token=?,leased_until=? WHERE id=?""",
                (attempts, token, leased_until, row["id"]),
            )
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
            return _job(row)

    def expired_submission_run_ids(self):
        """List ambiguous expired submit claims without making them runnable again."""
        with self.session.connection() as connection:
            rows = connection.execute(
                """SELECT payload FROM jobs WHERE kind='run.submit' AND state='running' AND leased_until<=?""",
                (_stamp(utcnow()),),
            ).fetchall()
        return [json.loads(row["payload"]).get("run_id") for row in rows
                if json.loads(row["payload"]).get("run_id")]

    def quarantine_submission(self, run_id, reason):
        """Remove a possibly submitted intent from all future worker claims."""
        with self.session.transaction(), self.session.connection() as connection:
            connection.execute(
                """UPDATE jobs SET state='failed',last_error=?,lease_token=NULL,leased_until=NULL
                   WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?
                     AND state IN ('pending','running')""",
                (reason, run_id),
            )

    def adopt_submission(self, run_id):
        """Replace an interrupted worker lease while this process owns the coordinator lock."""
        token=uuid.uuid4().hex;leased_until=_stamp(utcnow()+timedelta(seconds=self.lease_seconds))
        with self.session.transaction(),self.session.connection() as connection:
            row=connection.execute("SELECT * FROM jobs WHERE kind='run.submit' AND state='running' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
            if row is None:return None
            connection.execute("UPDATE jobs SET lease_token=?,leased_until=? WHERE id=? AND state='running'",(token,leased_until,row["id"]))
            return _job(connection.execute("SELECT * FROM jobs WHERE id=?",(row["id"],)).fetchone())

    def reconcile_submission(self, run_id):
        """Reclaim only the same quarantined intent after adapter verification."""
        token=uuid.uuid4().hex;leased_until=_stamp(utcnow()+timedelta(seconds=self.lease_seconds))
        with self.session.transaction(),self.session.connection() as connection:
            row=connection.execute("SELECT * FROM jobs WHERE kind='run.submit' AND state='failed' AND json_extract(payload,'$.run_id')=? ORDER BY available_at DESC LIMIT 1",(run_id,)).fetchone()
            if row is None:return None
            connection.execute("UPDATE jobs SET state='running',lease_token=?,leased_until=?,last_error=NULL WHERE id=? AND state='failed'",(token,leased_until,row["id"]))
            return _job(connection.execute("SELECT * FROM jobs WHERE id=?",(row["id"],)).fetchone())

    def settle_submission(self,run_id):
        """Mark the exact submit intent done after its terminal result was collected and validated."""
        with self.session.transaction(),self.session.connection() as connection:
            cursor=connection.execute(
                """UPDATE jobs SET state='done',last_error=NULL,lease_token=NULL,leased_until=NULL
                   WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?
                     AND state IN ('pending','running','failed')""",(run_id,))
            return cursor.rowcount

    def _complete(self, job, *, state, error=None, available_at=None, renew_until=None):
        if not job.lease_token:
            raise ConflictError("Job has no active lease")
        with self.session.transaction(), self.session.connection() as connection:
            if renew_until is not None:
                cursor = connection.execute(
                    """UPDATE jobs SET leased_until=? WHERE id=? AND state='running'
                       AND lease_token=? AND leased_until>?""",
                    (_stamp(renew_until), job.id, job.lease_token, _stamp(utcnow())),
                )
            else:
                cursor = connection.execute(
                    """UPDATE jobs SET state=?,last_error=?,available_at=COALESCE(?,available_at),
                       lease_token=NULL,leased_until=NULL WHERE id=? AND state='running'
                       AND lease_token=? AND leased_until>?""",
                    (state, error, _stamp(available_at) if available_at else None,
                     job.id, job.lease_token, _stamp(utcnow())),
                )
            if cursor.rowcount != 1:
                raise ConflictError("Job lease expired or was reclaimed by another worker")

    def ack(self, job):
        self._complete(job, state="done")

    def renew(self, job):
        self._complete(job, state="running", renew_until=utcnow() + timedelta(seconds=self.lease_seconds))

    def fail(self, job, error, *, retry=True, retry_after_seconds=None):
        # A submit may have reached an external provider before the worker
        # failed or lost its lease. Retrying here could create a duplicate run.
        if job.kind in {"run.submit", "tracking.refresh"}:
            retry = False
        retry = retry and job.attempts < self.max_attempts
        if retry_after_seconds is not None:
            if type(retry_after_seconds) is not int:
                raise ValueError("Retry delay must be an integer number of seconds")
            delay = min(max(1, retry_after_seconds), 3600)
        else:
            delay = min(2 ** job.attempts, 60)
        available = utcnow() + timedelta(seconds=delay) if retry else None
        self._complete(job, state="pending" if retry else "failed", error=error, available_at=available)
