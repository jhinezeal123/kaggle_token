"""Durable, workspace-local state for the redacted Notion run-log delta mirror.

Every mutation is fenced by the live job claim, the binding revision and the
row identity, and every method opens its own short transaction. No method here
performs network I/O; the service calls into the transport strictly between
these transactions.
"""

from datetime import datetime, timezone
import json

from agent_platform.ports.errors import ConflictError
from agent_platform.ports.jobs import Job
from agent_platform.ports.notion_logs import (
    MAX_DELTA_CANDIDATES, PENDING_PHASES, DeltaQueueResult, NotionLogBinding, NotionLogSync,
    log_toggle_marker,
)


JOB_KIND = "notion.logs.sync"
_TOGGLE_PHASES = {"PREPARED", "SEND_INTENT", "UNCERTAIN", "READY", "WAITING_USER", "ERROR"}
_PENDING_PHASES = set(PENDING_PHASES)
_SELECT = """
    SELECT s.*, m.create_marker AS run_page_marker
      FROM notion_log_syncs AS s
      LEFT JOIN notion_run_mirrors AS m
        ON m.binding_version = s.binding_version AND m.local_run_id = s.local_run_id
"""
# Fixed SQL fragment (never user input). "Unsettled" means the queue still has
# this run's intent on its books: a `pending` job, or a `running` job the queue
# may still settle or re-claim — including one whose lease has already expired,
# because `dequeue` re-claims exactly that row. The predicate deliberately does
# not inspect the lease; the lease is fenced where it matters, at dispatch time,
# by this store's `begin`. An absent, `failed` or `done` job row is settled.
_UNSETTLED_JOB_SQL = """EXISTS (SELECT 1 FROM jobs AS j WHERE j.id = s.job_id
                                AND j.state IN ('pending','running'))"""
# The bounded automatic candidate read. It is deliberately narrow: current
# binding revision only, an ACKed page mapping, an unacknowledged retained delta
# measured from the raw `run_logs` primary-key index, and only rows that are new,
# cleanly synced, or still owned by an unsettled queue intent. Parked, ambiguous,
# dispatched-but-unconfirmed and settled-claim rows are excluded so nothing is
# ever re-sent or reset by this path. Runs without an unsettled intent are
# ordered first.
_CANDIDATE_SQL = f"""
    SELECT m.local_run_id AS local_run_id,
           CASE WHEN s.local_run_id IS NULL THEN 0
                WHEN {_UNSETTLED_JOB_SQL} THEN 1
                ELSE 0 END AS has_unsettled_job
      FROM notion_run_mirrors AS m
      LEFT JOIN notion_log_syncs AS s
             ON s.binding_version = m.binding_version AND s.local_run_id = m.local_run_id
     WHERE m.binding_version = ?
       AND m.create_state = 'ACK'
       AND m.remote_page_id IS NOT NULL
       AND COALESCE((SELECT MAX(sequence) FROM run_logs WHERE run_id = m.local_run_id), 0)
           > COALESCE(s.acknowledged_through, 0)
       AND (
            s.local_run_id IS NULL
            OR (
                 s.state IN ('PENDING','RUNNING','SYNCED')
                 AND s.pending_phase IS NULL
                 AND s.toggle_phase IN ('PREPARED','READY')
                 AND (s.state = 'SYNCED' OR {_UNSETTLED_JOB_SQL})
               )
           )
     ORDER BY has_unsettled_job, m.updated_at, m.local_run_id
     LIMIT ?
"""


def _bounded_limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_DELTA_CANDIDATES:
        raise ValueError(f"Delta queue limit must be an integer between 1 and {MAX_DELTA_CANDIDATES}")
    return limit


def _ready(binding):
    return binding.enabled and binding.collection_state == "READY" and bool(binding.data_source_id)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SQLiteNotionLogStore:
    def __init__(self, session, jobs):
        self.session, self.jobs = session, jobs

    @staticmethod
    def _binding(row):
        if row is None:
            return NotionLogBinding(enabled=False, version=0, collection_state="DISABLED", data_source_id=None)
        return NotionLogBinding(
            enabled=bool(row["enabled"]), version=row["binding_version"],
            collection_state=row["collection_state"], data_source_id=row["data_source_id"],
        )

    @staticmethod
    def _sync(row):
        if row is None:
            return None
        payload = row["pending_payload"]
        return NotionLogSync(
            run_id=row["local_run_id"], binding_version=row["binding_version"],
            remote_page_id=row["remote_page_id"], run_page_marker=row["run_page_marker"],
            toggle_block_id=row["toggle_block_id"], toggle_marker=row["toggle_marker"],
            toggle_phase=row["toggle_phase"], acknowledged_through=row["acknowledged_through"],
            pending_first_sequence=row["pending_first_sequence"],
            pending_last_sequence=row["pending_last_sequence"], pending_sha256=row["pending_sha256"],
            pending_marker=row["pending_marker"],
            pending_payload=json.loads(payload) if payload is not None else None,
            pending_phase=row["pending_phase"], recovery_reason=row["recovery_reason"],
            state=row["state"], error_category=row["error_category"],
            required_action=row["required_action"], updated_at=row["updated_at"],
        )

    def _binding_row(self, db):
        return db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()

    def _row(self, db, binding_version, run_id):
        return db.execute(
            _SELECT + " WHERE s.binding_version=? AND s.local_run_id=?", (binding_version, run_id)
        ).fetchone()

    def _job_state(self, db, job_id):
        if not job_id:
            return None
        row = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row["state"] if row else None

    @staticmethod
    def _claim_active(db, job_id, lease_token):
        if not job_id or not lease_token:
            return False
        return db.execute(
            "SELECT 1 FROM jobs WHERE id=? AND state='running' AND lease_token=? AND leased_until>?",
            (job_id, lease_token, _now()),
        ).fetchone() is not None

    def _new_job(self, binding_version, run_id):
        job = self.jobs.enqueue(JOB_KIND, {"binding_version": binding_version, "run_id": run_id})
        return job.id

    def binding(self):
        with self.session.connection() as db:
            return self._binding(self._binding_row(db))

    def get(self, run_id):
        """Read the newest persisted log-mirror row for one local run."""
        with self.session.connection() as db:
            row = db.execute(
                _SELECT + " WHERE s.local_run_id=? ORDER BY s.binding_version DESC LIMIT 1", (run_id,)
            ).fetchone()
        return self._sync(row)

    def local_log_bounds(self, run_id):
        """Retained local sequence bounds; a read-only view of the raw log rows."""
        with self.session.connection() as db:
            row = db.execute(
                "SELECT MIN(sequence) AS first,MAX(sequence) AS last FROM run_logs WHERE run_id=?", (run_id,)
            ).fetchone()
        return int(row["first"] or 0), int(row["last"] or 0)

    def ready_delta_run_ids(self, *, limit=MAX_DELTA_CANDIDATES):
        """Read-only bounded list of runs whose retained delta is not acknowledged.

        Runs without an unsettled queue intent come first, so a pass that finds
        only runs that are already queued reports them without creating anything.
        """
        bound = _bounded_limit(limit)
        with self.session.connection() as db:
            binding = self._binding(self._binding_row(db))
            if not _ready(binding):
                return ()
            rows = db.execute(_CANDIDATE_SQL, (binding.version, bound)).fetchall()
        return tuple(row["local_run_id"] for row in rows)

    def queue_changed_logs(self, *, limit=MAX_DELTA_CANDIDATES):
        """Queue or coalesce at most `limit` runs with an unacknowledged delta.

        The candidate read and every job intent it produces share one short
        workspace transaction; this store performs no network I/O, so no provider
        call can ever happen inside it. A missing, disabled or non-READY binding,
        a run without a current ACKed page mapping, a parked or ambiguous row and
        a settled or absent job behind a queued-looking row all produce no job
        and no error.
        """
        bound = _bounded_limit(limit)
        candidates, queued, coalesced = [], [], []
        with self.session.transaction(), self.session.connection() as db:
            binding = self._binding(self._binding_row(db))
            if not _ready(binding):
                return DeltaQueueResult()
            for row in db.execute(_CANDIDATE_SQL, (binding.version, bound)).fetchall():
                run_id = row["local_run_id"]
                candidates.append(run_id)
                if row["has_unsettled_job"]:
                    # The queue already holds this run's intent (pending, or
                    # running even with an expired lease): coalesce it, whatever
                    # its lease says, and leave the row and the claim untouched.
                    coalesced.append(run_id)
                    continue
                self.queue_sync(run_id=run_id)
                queued.append(run_id)
        return DeltaQueueResult(tuple(candidates), tuple(queued), tuple(coalesced))

    def queue_sync(self, *, run_id):
        with self.session.transaction(), self.session.connection() as db:
            binding = self._binding(self._binding_row(db))
            if not binding.enabled or binding.collection_state != "READY" or not binding.data_source_id:
                raise ConflictError("Initialize the bound Notion run collection before syncing logs")
            mirror = db.execute(
                "SELECT remote_page_id,create_marker,create_state FROM notion_run_mirrors "
                "WHERE binding_version=? AND local_run_id=?", (binding.version, run_id),
            ).fetchone()
            if mirror is None or mirror["create_state"] != "ACK" or not mirror["remote_page_id"]:
                raise ConflictError("Mirror this run's Notion page before syncing its logs")
            row = self._row(db, binding.version, run_id)
            current_job = row["job_id"] if row is not None else None
            if self._job_state(db, current_job) in {"pending", "running"}:
                return self._sync(row), current_job
            job_id = self._new_job(binding.version, run_id)
            marker = log_toggle_marker(self.session.workspace_id, run_id, binding.version)
            if row is None:
                db.execute(
                    """INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,toggle_block_id,
                       toggle_marker,toggle_phase,acknowledged_through,pending_first_sequence,pending_last_sequence,
                       pending_sha256,pending_marker,pending_payload,pending_phase,job_id,recovery_reason,state,
                       error_category,required_action,updated_at)
                       VALUES(?,?,?,NULL,?,'PREPARED',0,NULL,NULL,NULL,NULL,NULL,NULL,?,NULL,'PENDING',NULL,NULL,?)""",
                    (binding.version, run_id, mirror["remote_page_id"], marker, job_id, _now()),
                )
            else:
                db.execute(
                    """UPDATE notion_log_syncs SET job_id=?,state='PENDING',error_category=NULL,required_action=NULL,
                       updated_at=? WHERE binding_version=? AND local_run_id=?""",
                    (job_id, _now(), binding.version, run_id),
                )
            return self._sync(self._row(db, binding.version, run_id)), job_id

    def owns_active_claim(self, job_id, lease_token):
        with self.session.connection() as db:
            return self._claim_active(db, job_id, lease_token)

    def renew_claim(self, job_id, lease_token, kind):
        """Extend the live lease before an external write; a lost lease returns False."""
        try:
            self.jobs.renew(Job(kind=kind, payload={}, id=job_id, lease_token=lease_token))
        except ConflictError:
            return False
        return True

    def begin(self, job_id, binding_version, lease_token, run_id):
        """Fence one attempt and hand back the durable state it must act on."""
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return None
            row = self._binding_row(db)
            binding = self._binding(row)
            if (row is None or binding.version != binding_version or not binding.enabled
                    or binding.collection_state != "READY" or not binding.data_source_id):
                return None
            mirror = db.execute(
                "SELECT remote_page_id,create_marker,create_state FROM notion_run_mirrors "
                "WHERE binding_version=? AND local_run_id=?", (binding_version, run_id),
            ).fetchone()
            if mirror is None or mirror["create_state"] != "ACK" or not mirror["remote_page_id"]:
                return None
            marker = log_toggle_marker(self.session.workspace_id, run_id, binding_version)
            existing = self._row(db, binding_version, run_id)
            if existing is not None and existing["remote_page_id"] != mirror["remote_page_id"]:
                # The run was re-mapped under this revision; the cached page is stale.
                return None
            if existing is None:
                db.execute(
                    """INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,toggle_block_id,
                       toggle_marker,toggle_phase,acknowledged_through,pending_first_sequence,pending_last_sequence,
                       pending_sha256,pending_marker,pending_payload,pending_phase,job_id,recovery_reason,state,
                       error_category,required_action,updated_at)
                       VALUES(?,?,?,NULL,?,'PREPARED',0,NULL,NULL,NULL,NULL,NULL,NULL,?,NULL,'RUNNING',NULL,NULL,?)""",
                    (binding_version, run_id, mirror["remote_page_id"], marker, job_id, _now()),
                )
            else:
                # A phase still marked SEND_INTENT means this attempt's predecessor
                # died between persisting intent and recording the outcome. The
                # request may or may not have been applied, so it becomes UNCERTAIN
                # and is only ever resolved by a bounded positive readback.
                db.execute(
                    """UPDATE notion_log_syncs SET
                       toggle_phase=CASE WHEN toggle_phase='SEND_INTENT' THEN 'UNCERTAIN' ELSE toggle_phase END,
                       pending_phase=CASE WHEN pending_phase='SEND_INTENT' THEN 'UNCERTAIN' ELSE pending_phase END,
                       state='RUNNING',job_id=?,error_category=NULL,required_action=NULL,updated_at=?
                       WHERE binding_version=? AND local_run_id=?""",
                    (job_id, _now(), binding_version, run_id),
                )
            return binding, self._sync(self._row(db, binding_version, run_id))

    def _fenced(self, db, job_id, binding_version, lease_token, run_id):
        """The fence every durable transition must pass.

        It re-proves, on each transition: the live claim, that this row belongs to
        this job, that the current binding is still enabled, READY, at the same
        revision and data source, and that the run's page mapping still points at
        this row's page. A stale mapping can therefore never be acknowledged.
        """
        if not self._claim_active(db, job_id, lease_token):
            return None
        row = self._row(db, binding_version, run_id)
        if row is None or row["job_id"] != job_id:
            return None
        if not self._binding_matches(db, binding_version, row["remote_page_id"], run_id):
            return None
        return row

    def _binding_matches(self, db, binding_version, remote_page_id, run_id):
        """Prove the *current* binding and page mapping still justify this row.

        What this does prove: the binding row exists, is enabled, is `READY`, has a
        non-empty data source, and its revision equals `binding_version`; and the
        run's mirror row is `ACK` with a page id equal to this row's page.

        What it does not prove: equality to a separately persisted snapshot of the
        data source, because the binding DTO does not store one. A public `configure`
        increments the revision, so a re-configuration is caught; an out-of-band SQL
        edit of the data source at the same revision is not.
        """
        row = self._binding_row(db)
        binding = self._binding(row)
        if (row is None or not binding.enabled or binding.version != binding_version
                or binding.collection_state != "READY" or not binding.data_source_id):
            return False
        mirror = db.execute(
            "SELECT remote_page_id,create_state FROM notion_run_mirrors "
            "WHERE binding_version=? AND local_run_id=?", (binding_version, run_id),
        ).fetchone()
        return (mirror is not None and mirror["create_state"] == "ACK"
                and mirror["remote_page_id"] is not None
                and mirror["remote_page_id"] == remote_page_id)

    def attempt_fence(self, binding_version, run_id, job_id, lease_token):
        """Read-only fence check used immediately before each external call."""
        with self.session.connection() as db:
            return self._fenced(db, job_id, binding_version, lease_token, run_id) is not None

    def mark_toggle_intent(self, job_id, binding_version, lease_token, run_id):
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET toggle_phase='SEND_INTENT',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=? AND toggle_phase='PREPARED'""",
                (_now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def reset_toggle_intent(self, job_id, binding_version, lease_token, run_id):
        """Clear an intent only after the provider proved that the create was rejected."""
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET toggle_phase='PREPARED',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=? AND toggle_phase='SEND_INTENT'""",
                (_now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def save_toggle(self, job_id, binding_version, lease_token, run_id, toggle_block_id):
        if not isinstance(toggle_block_id, str) or not toggle_block_id:
            raise ValueError("A verified logs toggle block ID is required")
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET toggle_block_id=?,toggle_phase='READY',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=? AND toggle_phase<>'READY'""",
                (toggle_block_id, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def pin_batch(self, job_id, binding_version, lease_token, run_id, *, first_sequence, last_sequence, digest,
                  marker, payload):
        """Durably pin one redacted batch. An existing pin is immutable.

        Any pinned batch — including one still in PREPARED — may only be confirmed
        by an identical marker and digest; a different batch raises instead of
        overwriting what an earlier attempt already decided to send.
        """
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return False
            pinned = (row["pending_marker"] is not None or row["pending_payload"] is not None
                      or row["pending_phase"] is not None or row["pending_sha256"] is not None)
            if pinned:
                if row["pending_marker"] == marker and row["pending_sha256"] == digest:
                    return True
                raise ConflictError("A different Notion log batch is already pinned for this run")
            cursor = db.execute(
                """UPDATE notion_log_syncs SET pending_first_sequence=?,pending_last_sequence=?,pending_sha256=?,
                   pending_marker=?,pending_payload=?,pending_phase='PREPARED',state='PENDING',
                   updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?
                     AND pending_marker IS NULL AND pending_phase IS NULL
                     AND acknowledged_through<?""",
                (first_sequence, last_sequence, digest, marker, encoded, _now(), binding_version, run_id, job_id,
                 first_sequence),
            )
            return cursor.rowcount == 1

    def mark_send_intent(self, job_id, binding_version, lease_token, run_id, digest):
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET pending_phase='SEND_INTENT',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=? AND pending_phase='PREPARED'
                     AND pending_sha256=?""",
                (_now(), binding_version, run_id, job_id, digest),
            )
            return cursor.rowcount == 1

    def reset_send_intent(self, job_id, binding_version, lease_token, run_id, digest):
        """Clear an append intent only after the provider proved that the write did not happen."""
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET pending_phase='PREPARED',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=? AND pending_phase='SEND_INTENT'
                     AND pending_sha256=?""",
                (_now(), binding_version, run_id, job_id, digest),
            )
            return cursor.rowcount == 1

    def mark_uncertain(self, job_id, binding_version, lease_token, run_id, *, phase, category):
        if phase not in {"toggle", "batch"}:
            raise ValueError("Invalid Notion log ambiguity phase")
        column = "toggle_phase" if phase == "toggle" else "pending_phase"
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                f"""UPDATE notion_log_syncs SET {column}='UNCERTAIN',state='WAITING_USER',error_category=?,
                    updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (category, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def acknowledge(self, job_id, binding_version, lease_token, run_id, digest):
        """Advance the cursor by exactly the acknowledged batch range; never further."""
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None or row["pending_sha256"] != digest or row["pending_marker"] is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET acknowledged_through=pending_last_sequence,pending_first_sequence=NULL,
                   pending_last_sequence=NULL,pending_sha256=NULL,pending_marker=NULL,pending_payload=NULL,
                   pending_phase=NULL,recovery_reason=NULL,state='SYNCED',error_category=NULL,required_action=NULL,
                   updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=? AND pending_sha256=?""",
                (_now(), binding_version, run_id, job_id, digest),
            )
            return cursor.rowcount == 1

    def fail(self, job_id, binding_version, lease_token, run_id, *, state, category, action=None,
             toggle_phase=None, pending_phase=None):
        if state not in {"WAITING_USER", "ERROR"}:
            raise ValueError("Invalid Notion log mirror state")
        if toggle_phase is not None and toggle_phase not in _TOGGLE_PHASES:
            raise ValueError("Invalid Notion log toggle phase")
        if pending_phase is not None and pending_phase not in _PENDING_PHASES:
            raise ValueError("Invalid Notion log pending phase")
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET state=?,error_category=?,required_action=?,
                   toggle_phase=COALESCE(?,toggle_phase),pending_phase=COALESCE(?,pending_phase),updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (state, category, action, toggle_phase, pending_phase, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def defer(self, job_id, binding_version, lease_token, run_id, *, category):
        """Keep this attempt's durable intent while the same job is requeued."""
        with self.session.transaction(), self.session.connection() as db:
            if self._fenced(db, job_id, binding_version, lease_token, run_id) is None:
                return False
            cursor = db.execute(
                """UPDATE notion_log_syncs SET state='PENDING',error_category=?,required_action=NULL,updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (category, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def finish(self, job_id, binding_version, lease_token, run_id, *, has_more):
        """Settle one attempt: queue a durable continuation or report a clean sync.

        A pinned batch that was never acknowledged refuses to settle: an unresolved
        intent may not be cleared by finishing, so `False` means "still unresolved"
        and nothing was written.
        """
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return None
            if (row["pending_phase"] is not None or row["pending_marker"] is not None
                    or row["pending_sha256"] is not None or row["pending_payload"] is not None):
                return False
            if has_more:
                next_job = self._new_job(binding_version, run_id)
                db.execute(
                    """UPDATE notion_log_syncs SET state='PENDING',job_id=?,error_category=NULL,required_action=NULL,
                       updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                    (next_job, _now(), binding_version, run_id, job_id),
                )
                return next_job
            db.execute(
                """UPDATE notion_log_syncs SET state='SYNCED',job_id=NULL,error_category=NULL,required_action=NULL,
                   updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (_now(), binding_version, run_id, job_id),
            )
            return None

    def confirm_absent(self, run_id, reason):
        """Owner recovery: clear one ambiguous phase only with a recorded reason.

        This is deliberately not reachable from a background attempt, and it is
        serialized against one: an attempt whose job is still running refuses,
        even when its lease looks expired, because only the worker that owns the
        claim may settle it. Nothing here issues a provider call, rewrites a
        claim, or treats absence as proof that a dispatched write did not land.
        """
        if (not isinstance(reason, str) or not 0 < len(reason) <= 200
                or any(ord(char) < 0x20 or ord(char) == 0x7F for char in reason)):
            raise ValueError("A bounded, single-line recovery reason is required")
        with self.session.transaction(), self.session.connection() as db:
            binding = self._binding(self._binding_row(db))
            if not binding.enabled or binding.collection_state != "READY":
                raise ConflictError("Enable and initialize the bound Notion run collection first")
            row = self._row(db, binding.version, run_id)
            if row is None:
                raise ConflictError("That run has no Notion log mirror in the current binding")
            if not self._binding_matches(db, binding.version, row["remote_page_id"], run_id):
                raise ConflictError("That run's Notion page mapping changed; sync it again first")
            if row["pending_phase"] == "SEND_INTENT" or row["toggle_phase"] == "SEND_INTENT":
                raise ConflictError("A Notion write may still be in flight for that run")
            if row["pending_phase"] != "UNCERTAIN" and row["toggle_phase"] != "UNCERTAIN":
                raise ConflictError("That run has no ambiguous Notion log write to confirm")
            current_job = row["job_id"]
            if self._job_state(db, current_job) == "running":
                raise ConflictError("A Notion log attempt is still running for that run")
            db.execute(
                """UPDATE notion_log_syncs SET recovery_reason=?,
                   toggle_phase=CASE WHEN toggle_phase='UNCERTAIN' THEN 'PREPARED' ELSE toggle_phase END,
                   pending_phase=CASE WHEN pending_phase='UNCERTAIN' THEN 'PREPARED' ELSE pending_phase END,
                   state='PENDING',error_category=NULL,required_action=NULL,updated_at=?
                   WHERE binding_version=? AND local_run_id=?""",
                (reason, _now(), binding.version, run_id),
            )
            job_id = current_job
            if self._job_state(db, current_job) != "pending":
                # Only a queued attempt may be reused; anything else gets a fresh job.
                job_id = self._new_job(binding.version, run_id)
                db.execute(
                    "UPDATE notion_log_syncs SET job_id=? WHERE binding_version=? AND local_run_id=?",
                    (job_id, binding.version, run_id),
                )
            return self._sync(self._row(db, binding.version, run_id)), job_id
