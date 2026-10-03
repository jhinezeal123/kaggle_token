"""Durable, workspace-local state for the imported Notion team-notes history.

Every mutation is fenced by the live job claim, the binding revision, the run's
acknowledged page mapping and the row identity, and every method opens its own
short transaction. No method here performs network I/O: the service calls the
transport strictly between these transactions.

Two tables carry the state. `notion_run_notes` is the narrow per-run/binding
refresh state (current accepted revision, latest bounded diagnostic observation,
the explicit conflict baseline and the cached control fields);
`notion_run_note_revisions` is the append-only observed history, so a third or
fourth remote edit can never erase an earlier human revision.

Deduplication is deliberate and narrow: a new revision is appended only when the
observed digest differs from the *latest observed* revision — which may be a
partial diagnostic, not only the accepted complete value. A repeat of the same
observation, a restart, a re-queued job or a page edit that does not change the
normalized value therefore append nothing, while a genuine revert to an earlier
value is still recorded as a new revision instead of being blocked by a global
digest constraint. The latest observed revision is derived from the append-only
history itself (`ORDER BY revision DESC LIMIT 1`), so it can never disagree with
the history it describes.
"""

from datetime import datetime, timezone
import hashlib
import json

from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion_notes import (
    HISTORY_DEFAULT_LIMIT, NotesAttempt, NotesBinding, NotesIdentity, NotesObservation,
    NotesRevision, NotesState, SavedObservation, canonical_uuid, history_after, history_limit,
)


JOB_KIND = "notion.notes.sync"
_ACTIVE_JOB_STATES = {"pending", "running"}
_SELECT = """
    SELECT n.*, m.create_marker AS run_page_marker
      FROM notion_run_notes AS n
      LEFT JOIN notion_run_mirrors AS m
        ON m.binding_version = n.binding_version AND m.local_run_id = n.local_run_id
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _ready(binding):
    return binding.enabled and binding.collection_state == "READY" and bool(binding.data_source_id)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class SQLiteNotionNotesStore:
    def __init__(self, session, jobs):
        self.session, self.jobs = session, jobs

    @staticmethod
    def _binding(row):
        if row is None:
            return NotesBinding(enabled=False, version=0, collection_state="DISABLED", data_source_id=None)
        return NotesBinding(
            enabled=bool(row["enabled"]), version=row["binding_version"],
            collection_state=row["collection_state"], data_source_id=row["data_source_id"],
        )

    @staticmethod
    def _state(row):
        if row is None:
            return None
        refs = row["conflict_refs"]
        # A handle is only surfaced once it is a well-formed provider UUID, so no
        # projection can ever carry an opaque or injected value.
        return NotesState(
            binding_version=row["binding_version"], run_id=row["local_run_id"],
            remote_page_id=canonical_uuid(row["remote_page_id"]), state=row["state"],
            current_revision=row["current_revision"], current_digest=row["current_digest"],
            current_complete=None if row["current_complete"] is None else bool(row["current_complete"]),
            current_truncated=bool(row["current_truncated"]),
            partial_revision=row["partial_revision"], baseline_revision=row["baseline_revision"],
            baseline_platform_revision=row["baseline_platform_revision"],
            conflict=bool(row["conflict"]),
            conflict_refs=json.loads(refs) if isinstance(refs, str) else None,
            observed_at=row["observed_at"], page_last_edited_time=row["page_last_edited_time"],
            page_editor_id=row["page_editor_id"], job_id=row["job_id"],
            error_category=row["error_category"], required_action=row["required_action"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _revision(row):
        if row is None:
            return None
        return NotesRevision(
            revision=row["revision"], digest=row["digest"], source=row["source"],
            complete=bool(row["complete"]), truncated=bool(row["truncated"]), text=row["text"],
            text_chars=row["text_chars"], mentions=row["mentions"], partial_reason=row["partial_reason"],
            observed_at=row["observed_at"], page_last_edited_time=row["page_last_edited_time"],
            page_editor_id=row["page_editor_id"], platform_revision=row["platform_revision"],
            created_at=row["created_at"],
        )

    def _binding_row(self, db):
        return db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()

    def _row(self, db, binding_version, run_id):
        return db.execute(
            _SELECT + " WHERE n.binding_version=? AND n.local_run_id=?", (binding_version, run_id)
        ).fetchone()

    def _newest_row(self, db, run_id):
        return db.execute(
            _SELECT + " WHERE n.local_run_id=? ORDER BY n.binding_version DESC LIMIT 1", (run_id,)
        ).fetchone()

    @staticmethod
    def _mirror(db, binding_version, run_id):
        """The acknowledged page mapping this import is allowed to read.

        `create_state='ACK'` alone is not enough: the mapped handle must be a
        well-formed provider UUID, so an unvalidated value can never become a
        provider path or a cached "current page".
        """
        row = db.execute(
            "SELECT remote_page_id,create_marker,create_state FROM notion_run_mirrors "
            "WHERE binding_version=? AND local_run_id=?", (binding_version, run_id),
        ).fetchone()
        if row is None or row["create_state"] != "ACK" or not canonical_uuid(row["remote_page_id"]):
            return None
        return row

    @staticmethod
    def _run_exists(db, run_id):
        return db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is not None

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

    @staticmethod
    def _claim_matches(db, job_id, lease_token, binding_version, run_id):
        """The whole ownership proof for one attempt, from the claim and its payload.

        A live lease alone is not ownership: the claimed job must be exactly this
        durable kind and its own stored payload must name this binding revision and
        this run. The payload is read from the jobs row, so a caller cannot present
        arguments that disagree with the intent that was actually queued, and a
        valid claim of some other job can neither begin nor advance this run's
        state.
        """
        if not SQLiteNotionNotesStore._claim_active(db, job_id, lease_token):
            return False
        row = db.execute("SELECT kind,payload FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["kind"] != JOB_KIND:
            return False
        try:
            payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        queued_version, queued_run = payload.get("binding_version"), payload.get("run_id")
        if type(queued_version) is not int or not isinstance(queued_run, str) or not queued_run:
            # An empty or malformed payload is not a notes intent at all.
            return False
        return queued_version == binding_version and queued_run == run_id

    def _new_job(self, binding_version, run_id, actor_id=None):
        payload = {"binding_version": binding_version, "run_id": run_id}
        if isinstance(actor_id, str) and actor_id:
            # The requesting owner is captured server-side, so the lane can
            # re-check the permission before any provider I/O.
            payload["actor_id"] = actor_id
        job = self.jobs.enqueue(JOB_KIND, payload)
        return job.id

    @staticmethod
    def _platform_revision(db, run_id):
        """Digest of the platform-owned note text and comment watermark for one run.

        This is the local side of the conflict baseline. It reads the run's own
        bounded note text — the field the platform owns — plus a cheap watermark of
        the append-only comment history: the row count, the highest insertion
        order and the latest timestamp, all served from the existing
        `comments_run_created` index. Comment bodies are never read or marshalled
        here, so a cached status read stays cheap however long the discussion
        grows.

        The scope is therefore exactly the released comment surface: comments are
        append-only (there is no edit or delete route), and every supported append
        changes the count, and therefore this digest. If an edit or delete path is
        ever added, this marker must be revisited in the same change.
        """
        row = db.execute("SELECT payload FROM runs WHERE id=?", (run_id,)).fetchone()
        payload = json.loads(row["payload"]) if row is not None else {}
        notes = payload.get("notes") if isinstance(payload.get("notes"), str) else ""
        watermark = db.execute(
            "SELECT COUNT(*) AS total, MAX(rowid) AS inserted, MAX(created_at) AS latest "
            "FROM comments WHERE run_id=?", (run_id,),
        ).fetchone()
        total = int(watermark["total"] or 0)
        comments = None if not total else [total, watermark["inserted"], watermark["latest"]]
        return hashlib.sha256(_canonical({"notes": notes, "comments": comments}).encode("utf-8")).hexdigest()

    @staticmethod
    def _last_observed(db, binding_version, run_id):
        """The latest observed revision of this run, accepted or diagnostic.

        Deduplication compares against this row rather than against the accepted
        revision pointer, so a repeated partial read dedups exactly like a repeated
        complete read while a genuine revert still appends.
        """
        return db.execute(
            "SELECT revision,digest,source,complete FROM notion_run_note_revisions "
            "WHERE binding_version=? AND local_run_id=? ORDER BY revision DESC LIMIT 1",
            (binding_version, run_id),
        ).fetchone()

    @staticmethod
    def _append_revision(db, binding_version, run_id, observation, platform_revision):
        row = db.execute(
            "SELECT MAX(revision) AS last FROM notion_run_note_revisions "
            "WHERE binding_version=? AND local_run_id=?", (binding_version, run_id),
        ).fetchone()
        revision = int(row["last"] or 0) + 1
        db.execute(
            """INSERT INTO notion_run_note_revisions(binding_version,local_run_id,revision,digest,source,
               complete,truncated,text,text_chars,mentions,partial_reason,observed_at,page_last_edited_time,
               page_editor_id,platform_revision,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (binding_version, run_id, revision, observation.digest, observation.source,
             1 if observation.complete else 0, 1 if observation.truncated else 0, observation.text,
             observation.text_chars, observation.mentions, observation.partial_reason,
             observation.observed_at, observation.page_last_edited_time, observation.page_editor_id,
             platform_revision, _now()),
        )
        return revision

    def binding(self):
        with self.session.connection() as db:
            return self._binding(self._binding_row(db))

    def state(self, run_id):
        """Cached state of the newest persisted binding revision for one run."""
        with self.session.connection() as db:
            return self._state(self._newest_row(db, run_id))

    def revision(self, run_id, revision):
        """One stored revision by number, or None; never a provider call."""
        with self.session.connection() as db:
            row = self._newest_row(db, run_id)
            if row is None:
                return None
            stored = db.execute(
                "SELECT * FROM notion_run_note_revisions WHERE binding_version=? AND local_run_id=? "
                "AND revision=?", (row["binding_version"], run_id, revision),
            ).fetchone()
        return self._revision(stored)

    def history(self, run_id, *, after_revision=0, limit=HISTORY_DEFAULT_LIMIT):
        """A bounded page of observed revisions, oldest first, cached only."""
        after = history_after(after_revision)
        bound = history_limit(limit)
        with self.session.connection() as db:
            row = self._newest_row(db, run_id)
            if row is None:
                return []
            rows = db.execute(
                "SELECT * FROM notion_run_note_revisions WHERE binding_version=? AND local_run_id=? "
                "AND revision>? ORDER BY revision LIMIT ?",
                (row["binding_version"], run_id, after, bound),
            ).fetchall()
        return [self._revision(item) for item in rows]

    def run_identity(self, run_id, binding_version):
        """The acknowledged page and create marker of one run, or None."""
        with self.session.connection() as db:
            mirror = self._mirror(db, binding_version, run_id)
        return None if mirror is None else (mirror["remote_page_id"], mirror["create_marker"])

    def queue_refresh(self, run_id, *, actor_id=None):
        """Queue or coalesce exactly one durable import job for one run.

        A missing, disabled or non-READY binding, an unknown run and a run without
        a current acknowledged page mapping all refuse with an explicit message,
        create no job row and reach no transport: the cached projection is the
        only thing the caller can act on. A coalesced click leaves the original
        intent, and its recorded actor, untouched.
        """
        with self.session.transaction(), self.session.connection() as db:
            binding = self._binding(self._binding_row(db))
            if not _ready(binding):
                raise ConflictError("Initialize the bound Notion run collection before importing team notes")
            if not self._run_exists(db, run_id):
                raise ConflictError("Unknown run for Notion team-notes import")
            mirror = self._mirror(db, binding.version, run_id)
            if mirror is None:
                raise ConflictError("Mirror this run's Notion page before importing its team notes")
            row = self._row(db, binding.version, run_id)
            current_job = row["job_id"] if row is not None else None
            if self._job_state(db, current_job) in _ACTIVE_JOB_STATES:
                return self._state(row), current_job
            job_id = self._new_job(binding.version, run_id, actor_id)
            if row is None:
                db.execute(
                    """INSERT INTO notion_run_notes(binding_version,local_run_id,remote_page_id,state,
                       current_revision,current_digest,current_complete,current_truncated,partial_revision,
                       baseline_revision,baseline_platform_revision,conflict,conflict_refs,observed_at,
                       page_last_edited_time,page_editor_id,job_id,error_category,required_action,updated_at)
                       VALUES(?,?,?,'PENDING',NULL,NULL,NULL,0,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL,?,NULL,NULL,?)""",
                    (binding.version, run_id, mirror["remote_page_id"], job_id, _now()),
                )
            else:
                db.execute(
                    """UPDATE notion_run_notes SET remote_page_id=?,job_id=?,state='PENDING',error_category=NULL,
                       required_action=NULL,updated_at=? WHERE binding_version=? AND local_run_id=?""",
                    (mirror["remote_page_id"], job_id, _now(), binding.version, run_id),
                )
            return self._state(self._row(db, binding.version, run_id)), job_id

    def owns_active_claim(self, job_id, lease_token):
        with self.session.connection() as db:
            return self._claim_active(db, job_id, lease_token)

    def platform_revision(self, run_id):
        """Read-only digest of the platform-owned note and comment history."""
        with self.session.connection() as db:
            return self._platform_revision(db, run_id)

    def begin(self, job_id, binding_version, lease_token, run_id):
        """Fence one attempt and hand back the identity it may read.

        The claim must be this durable kind with a payload naming exactly this
        binding revision and run, and an existing state row must either be
        unassigned (a retry returning after a defer) or already assigned to this
        same job. A job that was superseded by a newer queued refresh is refused
        before it can take over, and no state is written for it.
        """
        with self.session.transaction(), self.session.connection() as db:
            if not self._claim_matches(db, job_id, lease_token, binding_version, run_id):
                return None
            row = self._binding_row(db)
            binding = self._binding(row)
            if row is None or binding.version != binding_version or not _ready(binding):
                return None
            mirror = self._mirror(db, binding_version, run_id)
            if mirror is None:
                return None
            existing = self._row(db, binding_version, run_id)
            if existing is not None and existing["job_id"] not in (None, job_id):
                # A newer refresh owns this row; this claim must not steal it.
                return None
            if existing is not None and existing["remote_page_id"] not in (None, mirror["remote_page_id"]):
                # The run was re-mapped under this revision; the cached page is stale.
                return None
            if existing is None:
                db.execute(
                    """INSERT INTO notion_run_notes(binding_version,local_run_id,remote_page_id,state,
                       current_revision,current_digest,current_complete,current_truncated,partial_revision,
                       baseline_revision,baseline_platform_revision,conflict,conflict_refs,observed_at,
                       page_last_edited_time,page_editor_id,job_id,error_category,required_action,updated_at)
                       VALUES(?,?,?,'RUNNING',NULL,NULL,NULL,0,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL,?,NULL,NULL,?)""",
                    (binding_version, run_id, mirror["remote_page_id"], job_id, _now()),
                )
            else:
                db.execute(
                    """UPDATE notion_run_notes SET remote_page_id=?,state='RUNNING',job_id=?,error_category=NULL,
                       required_action=NULL,updated_at=? WHERE binding_version=? AND local_run_id=?""",
                    (mirror["remote_page_id"], job_id, _now(), binding_version, run_id),
                )
            stored = self._row(db, binding_version, run_id)
            return NotesAttempt(
                binding_version=binding_version, run_id=run_id,
                remote_page_id=mirror["remote_page_id"],
                identity=NotesIdentity(run_id=run_id, marker=mirror["create_marker"],
                                       data_source_id=binding.data_source_id),
                state=self._state(stored),
            )

    def _fenced(self, db, job_id, binding_version, lease_token, run_id):
        """The fence every durable transition must pass.

        It re-proves, on each transition: the live claim *and* that the claim is
        this durable kind naming this binding revision and run, that this row
        belongs to this job, that the current binding is still enabled, READY and
        at the same revision and data source, and that the run's page mapping still
        points at this row's page. A stale mapping, a foreign job or a superseded
        claim can therefore never advance a revision.
        """
        if not self._claim_matches(db, job_id, lease_token, binding_version, run_id):
            return None
        row = self._row(db, binding_version, run_id)
        if row is None or row["job_id"] != job_id:
            return None
        binding = self._binding(self._binding_row(db))
        if binding.version != binding_version or not _ready(binding):
            return None
        mirror = self._mirror(db, binding_version, run_id)
        if mirror is None or row["remote_page_id"] != mirror["remote_page_id"]:
            return None
        return row

    def save_observation(self, job_id, binding_version, lease_token, run_id, observation):
        """Record one observation, or nothing when the fence no longer holds."""
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return None
            now = _now()
            platform_revision = self._platform_revision(db, run_id)
            current_revision = row["current_revision"]
            observed = self._last_observed(db, binding_version, run_id)
            observed_digest = observed["digest"] if observed is not None else None
            baseline_platform = row["baseline_platform_revision"]
            conflict, refs = bool(row["conflict"]), row["conflict_refs"]
            outcome = "unchanged"
            if observation.complete:
                # One uniform rule for both kinds of observation: append exactly
                # when this observation differs from the latest *observed* one. A
                # repeat of the same value — complete or partial, after a restart
                # or a re-queued job — appends nothing, while a revert to a value
                # that is no longer the latest observation is a real transition and
                # is recorded, because the accepted pointer alone cannot see it.
                revision = current_revision
                if observation.digest != observed_digest:
                    revision = self._append_revision(db, binding_version, run_id, observation,
                                                     platform_revision)
                    outcome = "revision"
                    if current_revision is not None and baseline_platform is not None \
                            and platform_revision != baseline_platform:
                        # Both sides moved between two observations. The record is
                        # durable and is never recomputed after the baseline moves.
                        conflict, refs = True, _canonical({
                            "kind": "edited_in_both_places",
                            "remote_before": current_revision, "remote_after": revision,
                            "platform_before": baseline_platform, "platform_after": platform_revision,
                            "observed_at": now,
                        })
                db.execute(
                    """UPDATE notion_run_notes SET current_revision=?,current_digest=?,current_complete=1,
                       current_truncated=0,baseline_revision=?,baseline_platform_revision=?,conflict=?,
                       conflict_refs=?,state='IMPORTED',observed_at=?,page_last_edited_time=?,page_editor_id=?,
                       error_category=NULL,required_action=NULL,updated_at=?
                       WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                    (revision, observation.digest, revision, platform_revision, 1 if conflict else 0, refs,
                     observation.observed_at, observation.page_last_edited_time, observation.page_editor_id,
                     now, binding_version, run_id, job_id),
                )
            else:
                partial = row["partial_revision"]
                if observation.digest != observed_digest:
                    # A repeated diagnostic — the same partial value observed again
                    # after a refresh or a restart — is the same observation and
                    # appends nothing, exactly like a repeated complete value.
                    partial = self._append_revision(db, binding_version, run_id, observation, platform_revision)
                    outcome = "diagnostic"
                db.execute(
                    """UPDATE notion_run_notes SET partial_revision=?,state=?,observed_at=?,
                       page_last_edited_time=?,page_editor_id=?,error_category=?,required_action=?,updated_at=?
                       WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                    (partial, "WAITING_USER" if current_revision is None else "STALE",
                     observation.observed_at, observation.page_last_edited_time, observation.page_editor_id,
                     observation.partial_reason, observation.required_action, now,
                     binding_version, run_id, job_id),
                )
            return SavedObservation(outcome, self._state(self._row(db, binding_version, run_id)))

    def refuse(self, job_id, binding_version, lease_token, run_id, *, category, action):
        """Park one attempt as WAITING_USER with an explicit sanitized action.

        Nothing is appended: a missing property, a wrong property type, a refused
        capability or an identity mismatch is never recorded as an empty or
        synced revision.
        """
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return False
            cursor = db.execute(
                """UPDATE notion_run_notes SET state='WAITING_USER',job_id=NULL,error_category=?,
                   required_action=?,updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (category, action, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def fail(self, job_id, binding_version, lease_token, run_id, *, category, action):
        """Record a terminal, non-retryable read failure for one attempt."""
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return False
            cursor = db.execute(
                """UPDATE notion_run_notes SET state='ERROR',job_id=NULL,error_category=?,
                   required_action=?,updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (category, action, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1

    def defer(self, job_id, binding_version, lease_token, run_id, *, category):
        """Return one retryable attempt to the queue without touching content.

        Only control fields move: no revision, no digest, no baseline and no
        conflict state is written by a retry. The lane settles the durable job's
        own retry and backoff from the returned disposition.
        """
        with self.session.transaction(), self.session.connection() as db:
            row = self._fenced(db, job_id, binding_version, lease_token, run_id)
            if row is None:
                return False
            cursor = db.execute(
                """UPDATE notion_run_notes SET state='PENDING',job_id=NULL,error_category=?,
                   required_action=NULL,updated_at=? WHERE binding_version=? AND local_run_id=? AND job_id=?""",
                (category, _now(), binding_version, run_id, job_id),
            )
            return cursor.rowcount == 1
