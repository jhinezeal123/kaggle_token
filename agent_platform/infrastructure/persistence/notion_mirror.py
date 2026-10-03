"""Durable, workspace-local state for the optional Notion run mirror."""

from datetime import datetime, timezone
import json
import uuid

from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion import NotionBinding, NotionRunMirror, RemoteCollection, RemotePage


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SQLiteNotionMirrorStore:
    def __init__(self, session, jobs):
        self.session, self.jobs = session, jobs

    def _row(self, db):
        return db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()

    def _binding(self, row=None):
        if row is None:
            return NotionBinding(
                enabled=False, version=0, parent_page_id=None, collection_marker=None,
                collection_state="DISABLED", database_id=None, data_source_id=None, database_url=None,
                collection_job_id=None, collection_create_attempted=False, sync_state="IDLE",
                sync_requested_version=0, sync_processing_version=None, sync_acknowledged_version=0,
                sync_job_id=None, sync_cursor_created_at=None, sync_cursor_run_id=None, last_sync_at=None,
                error_category=None, required_action=None,
            )
        return NotionBinding(
            enabled=bool(row["enabled"]), version=row["binding_version"],
            parent_page_id=row["parent_page_id"], collection_marker=row["collection_marker"],
            collection_state=row["collection_state"], database_id=row["database_id"],
            data_source_id=row["data_source_id"], database_url=row["database_url"],
            collection_job_id=row["collection_job_id"],
            collection_create_attempted=bool(row["collection_create_attempted"]),
            sync_state=row["sync_state"], sync_requested_version=row["sync_requested_version"],
            sync_processing_version=row["sync_processing_version"],
            sync_acknowledged_version=row["sync_acknowledged_version"], sync_job_id=row["sync_job_id"],
            sync_cursor_created_at=row["sync_cursor_created_at"], sync_cursor_run_id=row["sync_cursor_run_id"],
            last_sync_at=row["last_sync_at"], error_category=row["error_category"],
            required_action=row["required_action"],
        )

    @staticmethod
    def _run_mirror(row):
        if row is None:
            return None
        return NotionRunMirror(
            run_id=row["local_run_id"], binding_version=row["binding_version"],
            remote_page_id=row["remote_page_id"], create_marker=row["create_marker"],
            create_state=row["create_state"], desired_version=row["desired_version"],
            desired_hash=row["desired_hash"], desired_snapshot=json.loads(row["desired_snapshot"]),
            acknowledged_version=row["acknowledged_version"], acknowledged_hash=row["acknowledged_hash"],
            state=row["state"], error_category=row["error_category"],
        )

    def status(self):
        with self.session.connection() as db:
            return self._binding(self._row(db))

    def get_run_mirror(self, run_id):
        """Read the newest persisted binding snapshot for one local run."""
        with self.session.connection() as db:
            row = db.execute(
                "SELECT * FROM notion_run_mirrors WHERE local_run_id=? ORDER BY binding_version DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return self._run_mirror(row)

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
            """SELECT 1 FROM jobs WHERE id=? AND state='running' AND lease_token=? AND leased_until>?""",
            (job_id, lease_token, _now()),
        ).fetchone() is not None

    def _new_job(self, kind, payload):
        job_id = "job_" + uuid.uuid4().hex
        job = self.jobs.enqueue(kind, payload, dedup_key=f"{kind}:{job_id}")
        return job.id

    def _cancel_pending_jobs(self, db):
        # Every Notion job kind of the superseded revision is retired together.
        # The durable log rows keep their pins, acknowledged cursor and
        # ambiguity evidence, and the durable notes rows keep their observed
        # revisions: a rebind never rewrites or deletes proof.
        db.execute(
            """UPDATE jobs SET state='failed',last_error='Notion binding revision changed',
                 lease_token=NULL,leased_until=NULL
               WHERE kind IN ('notion.collection.initialize','notion.runs.sync','notion.logs.sync',
                              'notion.notes.sync')
                 AND state='pending'"""
        )

    def configure(self, parent_page_id):
        with self.session.transaction(), self.session.connection() as db:
            row = self._row(db)
            current = self._binding(row)
            if current.enabled and current.parent_page_id == parent_page_id:
                return current
            if current.collection_create_attempted and current.collection_state in {"CREATE_INTENT", "WAITING_USER"}:
                raise ConflictError("Resolve the pending Notion collection create before changing its parent page")
            running = db.execute(
                # Any live Notion job of any kind — including a run-log delta job
                # or a team-notes import, and including one whose lease already
                # looks expired but which no worker has settled — refuses a
                # binding change: a dispatched remote read or write must never
                # race a rebind.
                "SELECT 1 FROM jobs WHERE kind IN ('notion.collection.initialize','notion.runs.sync',"
                "'notion.logs.sync','notion.notes.sync') AND state='running' LIMIT 1"
            ).fetchone()
            if running:
                raise ConflictError("A Notion job is running; retry the binding change after it settles")
            self._cancel_pending_jobs(db)
            version = current.version + 1
            marker = f"ailab:workspace:{self.session.workspace_id}:binding:{version}"
            values = (
                version, parent_page_id, marker, "CONFIGURED", None, None, None, None, 0,
                "IDLE", 0, None, 0, None, None, None, None, None, None,
            )
            db.execute(
                """INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_marker,
                   collection_state,database_id,data_source_id,database_url,collection_job_id,collection_create_attempted,
                   sync_state,sync_requested_version,sync_processing_version,sync_acknowledged_version,sync_job_id,
                   sync_cursor_created_at,sync_cursor_run_id,last_sync_at,error_category,required_action)
                   VALUES(1,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(singleton) DO UPDATE SET enabled=1,binding_version=excluded.binding_version,
                   parent_page_id=excluded.parent_page_id,collection_marker=excluded.collection_marker,
                   collection_state=excluded.collection_state,database_id=NULL,data_source_id=NULL,database_url=NULL,
                   collection_job_id=NULL,collection_create_attempted=0,sync_state='IDLE',sync_requested_version=0,
                   sync_processing_version=NULL,sync_acknowledged_version=0,sync_job_id=NULL,
                   sync_cursor_created_at=NULL,sync_cursor_run_id=NULL,last_sync_at=NULL,error_category=NULL,required_action=NULL""",
                values,
            )
            return self._binding(self._row(db))

    def _queue_if_inactive(self, db, column, kind, payload):
        row = self._row(db)
        current_id = row[column] if row else None
        if self._job_state(db, current_id) in {"pending", "running"}:
            return current_id
        job_id = self._new_job(kind, payload)
        return job_id

    def queue_collection_init(self, *, confirm_absent=False):
        with self.session.transaction(), self.session.connection() as db:
            row = self._row(db)
            current = self._binding(row)
            if not current.enabled or not current.parent_page_id:
                raise ConflictError("Bind a Notion parent page before initializing the run collection")
            if current.collection_state == "READY":
                return current, None
            if current.collection_create_attempted and confirm_absent:
                db.execute(
                    "UPDATE notion_mirror SET collection_state='CONFIGURED',collection_create_attempted=0,error_category=NULL,required_action=NULL WHERE singleton=1 AND binding_version=?",
                    (current.version,),
                )
                row = self._row(db)
                current = self._binding(row)
            job_id = self._queue_if_inactive(
                db, "collection_job_id", "notion.collection.initialize",
                {"binding_version": current.version, "confirm_absent": bool(confirm_absent)},
            )
            if job_id == current.collection_job_id:
                return current, job_id
            db.execute(
                "UPDATE notion_mirror SET collection_state='QUEUED',collection_job_id=?,error_category=NULL,required_action=NULL WHERE singleton=1 AND binding_version=?",
                (job_id, current.version),
            )
            return self._binding(self._row(db)), job_id

    def queue_sync(self, *, confirm_absent_run_id=None):
        with self.session.transaction(), self.session.connection() as db:
            row = self._row(db)
            current = self._binding(row)
            if not current.enabled or current.collection_state != "READY" or not current.data_source_id:
                raise ConflictError("Initialize the bound Notion run collection before syncing runs")
            if confirm_absent_run_id:
                cursor = db.execute(
                    """UPDATE notion_run_mirrors SET create_state='PREPARED',state='PENDING',error_category=NULL,updated_at=?
                       WHERE binding_version=? AND local_run_id=? AND create_state='UNCERTAIN' AND remote_page_id IS NULL""",
                    (_now(), current.version, confirm_absent_run_id),
                )
                if cursor.rowcount != 1:
                    raise ConflictError("That run has no ambiguous Notion page create to confirm")
            requested = current.sync_requested_version + 1
            active = self._job_state(db, current.sync_job_id) in {"pending", "running"}
            if active:
                db.execute(
                    "UPDATE notion_mirror SET sync_requested_version=?,error_category=NULL,required_action=NULL WHERE singleton=1 AND binding_version=?",
                    (requested, current.version),
                )
                return self._binding(self._row(db)), current.sync_job_id
            db.execute(
                "UPDATE notion_mirror SET sync_requested_version=?,sync_processing_version=NULL,sync_state='QUEUED',sync_cursor_created_at=NULL,sync_cursor_run_id=NULL,error_category=NULL,required_action=NULL WHERE singleton=1 AND binding_version=?",
                (requested, current.version),
            )
            job_id = self._new_job("notion.runs.sync", {"binding_version": current.version})
            db.execute(
                "UPDATE notion_mirror SET sync_job_id=? WHERE singleton=1 AND binding_version=?",
                (job_id, current.version),
            )
            return self._binding(self._row(db)), job_id

    def owns_active_claim(self, job_id, lease_token):
        with self.session.connection() as db:
            return self._claim_active(db, job_id, lease_token)

    def begin_collection(self, job_id, binding_version, lease_token):
        with self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return None
            row = self._row(db)
            if not row or row["binding_version"] != binding_version or row["collection_job_id"] != job_id:
                return None
            if row["collection_state"] == "READY":
                return self._binding(row)
            if row["collection_state"] not in {"QUEUED", "CREATE_INTENT"}:
                return None
            return self._binding(row)

    def mark_collection_create_intent(self, job_id, binding_version, lease_token):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET collection_state='CREATE_INTENT',collection_create_attempted=1
                   WHERE singleton=1 AND binding_version=? AND collection_job_id=? AND collection_state='QUEUED'
                     AND collection_create_attempted=0""",
                (binding_version, job_id),
            )
            return cursor.rowcount == 1

    def reset_collection_create_intent(self, job_id, binding_version, lease_token):
        """Clear an intent only after the provider proved that CREATE was rejected."""
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET collection_state='QUEUED',collection_create_attempted=0
                   WHERE singleton=1 AND binding_version=? AND collection_job_id=?
                     AND collection_state='CREATE_INTENT' AND collection_create_attempted=1""",
                (binding_version, job_id),
            )
            return cursor.rowcount == 1

    def save_collection(self, job_id, binding_version, lease_token, remote: RemoteCollection):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET collection_state='READY',database_id=?,data_source_id=?,database_url=?,
                   collection_job_id=NULL,error_category=NULL,required_action=NULL
                   WHERE singleton=1 AND binding_version=? AND collection_job_id=? AND parent_page_id=? AND collection_marker=?""",
                (remote.database_id, remote.data_source_id, remote.url, binding_version, job_id,
                 remote.parent_page_id, remote.marker),
            )
            return cursor.rowcount == 1

    def fail_collection(self, job_id, binding_version, lease_token, *, state, category, action=None):
        if state not in {"WAITING_USER", "ERROR"}:
            raise ValueError("Invalid collection mirror state")
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET collection_state=?,collection_job_id=NULL,error_category=?,required_action=?
                   WHERE singleton=1 AND binding_version=? AND collection_job_id=?""",
                (state, category, action, binding_version, job_id),
            )
            return cursor.rowcount == 1

    def defer_job(self, job_id, binding_version, lease_token, kind, category, *, run_id=None, create_state=None):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            if kind == "notion.collection.initialize":
                db.execute(
                    """UPDATE notion_mirror SET collection_state='QUEUED',error_category=?
                       WHERE singleton=1 AND binding_version=? AND collection_job_id=?""",
                    (category, binding_version, job_id),
                )
            else:
                db.execute(
                    """UPDATE notion_mirror SET sync_state='QUEUED',error_category=?
                       WHERE singleton=1 AND binding_version=? AND sync_job_id=?""",
                    (category, binding_version, job_id),
                )
                if run_id is not None:
                    db.execute(
                        """UPDATE notion_run_mirrors SET create_state=COALESCE(?,create_state),
                           state='PENDING',error_category=?,updated_at=?
                           WHERE binding_version=? AND local_run_id=?
                             AND EXISTS(SELECT 1 FROM notion_mirror WHERE singleton=1
                               AND binding_version=? AND sync_job_id=?)""",
                        (create_state, category, _now(), binding_version, run_id, binding_version, job_id),
                    )
            return True

    def begin_sync(self, job_id, binding_version, lease_token):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return None
            row = self._row(db)
            current = self._binding(row)
            if (not row or current.version != binding_version or current.sync_job_id != job_id
                    or current.collection_state != "READY"):
                return None
            processing = current.sync_processing_version
            cursor_created, cursor_run = current.sync_cursor_created_at, current.sync_cursor_run_id
            if processing is None or (current.sync_state == "QUEUED" and processing is None):
                processing = current.sync_requested_version
                cursor_created = cursor_run = None
            elif current.sync_state == "QUEUED" and current.sync_requested_version > processing:
                processing = current.sync_requested_version
                cursor_created = cursor_run = None
            db.execute(
                """UPDATE notion_mirror SET sync_state='RUNNING',sync_processing_version=?,
                   sync_cursor_created_at=?,sync_cursor_run_id=?,error_category=NULL,required_action=NULL
                   WHERE singleton=1 AND binding_version=? AND sync_job_id=?""",
                (processing, cursor_created, cursor_run, binding_version, job_id),
            )
            return self._binding(self._row(db))

    def _get_run_mirror(self, db, binding_version, run_id):
        return self._run_mirror(db.execute(
            "SELECT * FROM notion_run_mirrors WHERE binding_version=? AND local_run_id=?",
            (binding_version, run_id),
        ).fetchone())

    def prepare_run(self, job_id, binding_version, lease_token, run_id, version, marker, snapshot, digest):
        encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return None
            row = self._row(db)
            if not row or row["binding_version"] != binding_version or row["sync_job_id"] != job_id:
                return None
            current = self._get_run_mirror(db, binding_version, run_id)
            if current is None:
                db.execute(
                    """INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,create_state,
                       desired_version,desired_hash,desired_snapshot,acknowledged_version,acknowledged_hash,state,error_category,updated_at)
                       VALUES(?,?,NULL,?,'PREPARED',?,?,?,NULL,NULL,'RUNNING',NULL,?)""",
                    (binding_version, run_id, marker, version, digest, encoded, _now()),
                )
            elif version > current.desired_version:
                db.execute(
                    """UPDATE notion_run_mirrors SET desired_version=?,desired_hash=?,desired_snapshot=?,state='RUNNING',
                       error_category=NULL,updated_at=? WHERE binding_version=? AND local_run_id=?""",
                    (version, digest, encoded, _now(), binding_version, run_id),
                )
            elif version == current.desired_version and digest != current.desired_hash:
                raise ConflictError("Run snapshot changed without a newer persisted run version")
            elif version == current.desired_version:
                db.execute(
                    "UPDATE notion_run_mirrors SET state='RUNNING',error_category=NULL,updated_at=? WHERE binding_version=? AND local_run_id=?",
                    (_now(), binding_version, run_id),
                )
            return self._get_run_mirror(db, binding_version, run_id)

    def mark_run_create_intent(self, job_id, binding_version, lease_token, run_id, version, digest):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_run_mirrors SET create_state='CREATE_INTENT',state='RUNNING',updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND desired_version=? AND desired_hash=?
                     AND create_state='PREPARED' AND remote_page_id IS NULL
                     AND EXISTS(SELECT 1 FROM notion_mirror WHERE singleton=1 AND binding_version=? AND sync_job_id=?)""",
                (_now(), binding_version, run_id, version, digest, binding_version, job_id),
            )
            return cursor.rowcount == 1

    def save_run_page(self, job_id, binding_version, lease_token, run_id, page: RemotePage):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_run_mirrors SET remote_page_id=?,create_state='ACK',state='RUNNING',
                   error_category=NULL,updated_at=? WHERE binding_version=? AND local_run_id=?
                   AND EXISTS(SELECT 1 FROM notion_mirror WHERE singleton=1 AND binding_version=? AND sync_job_id=?)""",
                (page.page_id, _now(), binding_version, run_id, binding_version, job_id),
            )
            return cursor.rowcount == 1

    def acknowledge_run(self, job_id, binding_version, lease_token, run_id, version, digest, page: RemotePage, created_at):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            current = db.execute(
                """SELECT 1 FROM notion_mirror WHERE singleton=1 AND binding_version=? AND sync_job_id=?
                   AND sync_state='RUNNING'""",
                (binding_version, job_id),
            ).fetchone()
            if current is None:
                return False
            cursor = db.execute(
                """UPDATE notion_run_mirrors SET remote_page_id=?,create_state='ACK',acknowledged_version=?,
                   acknowledged_hash=?,state='SYNCED',error_category=NULL,updated_at=?
                   WHERE binding_version=? AND local_run_id=? AND desired_version=? AND desired_hash=?
                     AND EXISTS(SELECT 1 FROM notion_mirror WHERE singleton=1 AND binding_version=?
                       AND sync_job_id=? AND sync_state='RUNNING')""",
                (page.page_id, version, digest, _now(), binding_version, run_id, version, digest, binding_version, job_id),
            )
            if cursor.rowcount != 1:
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET sync_cursor_created_at=?,sync_cursor_run_id=?
                   WHERE singleton=1 AND binding_version=? AND sync_job_id=? AND sync_state='RUNNING'""",
                (created_at, run_id, binding_version, job_id),
            )
            if cursor.rowcount != 1:
                raise ConflictError("Notion sync job changed before its run acknowledgement committed")
            return True

    def fail_run(self, job_id, binding_version, lease_token, run_id, *, state, category, create_state=None, action=None):
        if state not in {"WAITING_USER", "ERROR"}:
            raise ValueError("Invalid run mirror state")
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_run_mirrors SET state=?,create_state=COALESCE(?,create_state),error_category=?,updated_at=?
                   WHERE binding_version=? AND local_run_id=?
                     AND EXISTS(SELECT 1 FROM notion_mirror WHERE singleton=1 AND binding_version=? AND sync_job_id=?)""",
                (state, create_state, category, _now(), binding_version, run_id, binding_version, job_id),
            )
            if cursor.rowcount != 1:
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET sync_state='ERROR',sync_job_id=NULL,error_category=?,required_action=?
                   WHERE singleton=1 AND binding_version=? AND sync_job_id=?""",
                (category, action, binding_version, job_id),
            )
            return cursor.rowcount == 1

    def fail_sync(self, job_id, binding_version, lease_token, *, category, action=None):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return False
            cursor = db.execute(
                """UPDATE notion_mirror SET sync_state='ERROR',sync_job_id=NULL,error_category=?,required_action=?
                   WHERE singleton=1 AND binding_version=? AND sync_job_id=?""",
                (category, action, binding_version, job_id),
            )
            return cursor.rowcount == 1

    def finish_sync_batch(self, job_id, binding_version, lease_token, *, has_more):
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_active(db, job_id, lease_token):
                return None
            row = self._row(db)
            current = self._binding(row)
            if not row or current.version != binding_version or current.sync_job_id != job_id:
                return None
            processing = current.sync_processing_version or current.sync_requested_version
            restart = current.sync_requested_version > processing
            if has_more or restart:
                if restart:
                    db.execute(
                        "UPDATE notion_mirror SET sync_processing_version=?,sync_cursor_created_at=NULL,sync_cursor_run_id=NULL WHERE singleton=1 AND binding_version=?",
                        (current.sync_requested_version, binding_version),
                    )
                next_job = self._new_job("notion.runs.sync", {"binding_version": binding_version})
                db.execute(
                    "UPDATE notion_mirror SET sync_state='QUEUED',sync_job_id=? WHERE singleton=1 AND binding_version=? AND sync_job_id=?",
                    (next_job, binding_version, job_id),
                )
                return next_job
            db.execute(
                """UPDATE notion_mirror SET sync_state='READY',sync_acknowledged_version=?,sync_job_id=NULL,
                   sync_processing_version=NULL,sync_cursor_created_at=NULL,sync_cursor_run_id=NULL,last_sync_at=?,
                   error_category=NULL,required_action=NULL
                   WHERE singleton=1 AND binding_version=? AND sync_job_id=?""",
                (processing, _now(), binding_version, job_id),
            )
            return None
