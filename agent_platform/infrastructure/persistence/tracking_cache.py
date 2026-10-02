"""Per-workspace SQLite cache for explicitly bound W&B run metadata."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from agent_platform.domain.entities import utcnow
from agent_platform.ports.errors import ConflictError, NotFoundError
from agent_platform.ports.tracking import TrackingBinding, TrackingCursor, TrackingHistoryPage


SUMMARY_PREVIEW_LIMIT = 1000
HISTORY_PREVIEW_LIMIT = 500
ARTIFACT_PREVIEW_LIMIT = 100
HISTORY_METRIC_KEY_PREVIEW_LIMIT = 100


def _stamp(value=None):
    return (value or utcnow()).isoformat(timespec="microseconds")


class SQLiteTrackingCache:
    def __init__(self, session):
        self.session = session

    def bind(self, local_run_id, entity, project, remote_run_id, actor_id):
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            run = connection.execute("SELECT id FROM runs WHERE id=?", (local_run_id,)).fetchone()
            if run is None:
                raise NotFoundError("Local run was not found in this workspace")
            existing = connection.execute("SELECT * FROM tracking_bindings WHERE local_run_id=?", (local_run_id,)).fetchone()
            if existing:
                same = (existing["entity"], existing["project"], existing["remote_run_id"]) == (entity, project, remote_run_id)
                if not same:
                    raise ConflictError("A local run's W&B reference is immutable once bound")
                return self._binding_dict(existing)
            try:
                connection.execute(
                    """INSERT INTO tracking_bindings(local_run_id,entity,project,remote_run_id,bound_by,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (local_run_id, entity, project, remote_run_id, actor_id, now),
                )
            except Exception as exc:
                if "UNIQUE constraint failed" in str(exc):
                    raise ConflictError("That W&B run is already bound to another local run") from exc
                raise
            connection.execute(
                "INSERT INTO tracking_sync_state(local_run_id,status) VALUES(?,'IDLE')", (local_run_id,)
            )
            row = connection.execute("SELECT * FROM tracking_bindings WHERE local_run_id=?", (local_run_id,)).fetchone()
            return self._binding_dict(row)

    def snapshot(self, local_run_id):
        with self.session.connection() as connection:
            run = connection.execute("SELECT id FROM runs WHERE id=?", (local_run_id,)).fetchone()
            if run is None:
                raise NotFoundError("Local run was not found in this workspace")
            row = connection.execute(
                """SELECT b.*,s.status,s.history_traversed_end,s.history_complete,s.artifact_cursor,
                          s.artifact_has_more,s.last_attempt_at,s.last_success_at,s.error_category
                   FROM tracking_bindings b LEFT JOIN tracking_sync_state s USING(local_run_id)
                   WHERE b.local_run_id=?""", (local_run_id,),
            ).fetchone()
            if row is None:
                return {"local_run_id": local_run_id, "status": "UNBOUND", "binding": None,
                        "history": [], "summary": [], "artifacts": [], "error_category": None,
                        "summary_truncated": False, "history_truncated": False, "artifacts_truncated": False,
                        "history_metric_keys": [], "history_metric_keys_truncated": False}
            metrics = connection.execute(
                """SELECT metric_key,value FROM tracking_metrics
                   WHERE local_run_id=? AND source='summary' AND step=-1
                   ORDER BY metric_key LIMIT ?""",
                (local_run_id, SUMMARY_PREVIEW_LIMIT + 1),
            ).fetchall()
            history_rows = connection.execute(
                """SELECT metric_key,step,value FROM tracking_metrics
                   WHERE local_run_id=? AND source='history'
                   ORDER BY step DESC,metric_key DESC LIMIT ?""",
                (local_run_id, HISTORY_PREVIEW_LIMIT + 1),
            ).fetchall()
            artifacts = connection.execute(
                """SELECT remote_artifact_id,artifact_type,name,version,state,size_bytes,digest,created_at
                   FROM tracking_artifacts WHERE local_run_id=? ORDER BY created_at DESC LIMIT ?""",
                (local_run_id, ARTIFACT_PREVIEW_LIMIT + 1),
            ).fetchall()
            metric_keys = connection.execute(
                """SELECT DISTINCT metric_key FROM tracking_metrics
                   WHERE local_run_id=? AND source='history'
                   ORDER BY metric_key LIMIT ?""",
                (local_run_id, HISTORY_METRIC_KEY_PREVIEW_LIMIT + 1),
            ).fetchall()
        binding = self._binding_dict(row)
        summary_truncated = len(metrics) > SUMMARY_PREVIEW_LIMIT
        history_truncated = len(history_rows) > HISTORY_PREVIEW_LIMIT
        artifacts_truncated = len(artifacts) > ARTIFACT_PREVIEW_LIMIT
        history_metric_keys_truncated = len(metric_keys) > HISTORY_METRIC_KEY_PREVIEW_LIMIT
        summary = [{"key": item["metric_key"], "value": item["value"]}
                   for item in metrics[:SUMMARY_PREVIEW_LIMIT]]
        # The query takes the newest bounded window; reverse it for ascending chart order.
        history = [{"key": item["metric_key"], "step": item["step"], "value": item["value"]}
                   for item in reversed(history_rows[:HISTORY_PREVIEW_LIMIT])]
        return {
            "local_run_id": local_run_id, "binding": binding, "status": row["status"],
            "history_traversed_end": row["history_traversed_end"],
            "history_complete": bool(row["history_complete"]),
            "summary_truncated": summary_truncated, "history_truncated": history_truncated,
            "artifact_has_more": bool(row["artifact_has_more"]),
            "last_attempt_at": row["last_attempt_at"], "last_success_at": row["last_success_at"],
            "error_category": row["error_category"], "summary": summary, "history": history,
            "artifacts_truncated": artifacts_truncated,
            "artifacts": [dict(item) for item in reversed(artifacts[:ARTIFACT_PREVIEW_LIMIT])],
            "history_metric_keys": [item["metric_key"] for item in metric_keys[:HISTORY_METRIC_KEY_PREVIEW_LIMIT]],
            "history_metric_keys_truncated": history_metric_keys_truncated,
        }

    def history_page(self, local_run_id, metric_key, before_step, limit):
        with self.session.connection() as connection:
            run = connection.execute("SELECT id FROM runs WHERE id=?", (local_run_id,)).fetchone()
            if run is None:
                raise NotFoundError("Local run was not found in this workspace")
            binding = connection.execute(
                "SELECT 1 FROM tracking_bindings WHERE local_run_id=?", (local_run_id,)
            ).fetchone()
            if binding is None:
                raise ConflictError("Bind this local run to an exact W&B run before reading cached history")
            if before_step is None:
                rows = connection.execute(
                    """SELECT step,value FROM tracking_metrics
                       WHERE local_run_id=? AND source='history' AND metric_key=?
                       ORDER BY step DESC LIMIT ?""",
                    (local_run_id, metric_key, limit + 1),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT step,value FROM tracking_metrics
                       WHERE local_run_id=? AND source='history' AND metric_key=? AND step<?
                       ORDER BY step DESC LIMIT ?""",
                    (local_run_id, metric_key, before_step, limit + 1),
                ).fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_before_step = page_rows[-1]["step"] if has_more else None
        points = tuple((row["step"], row["value"]) for row in reversed(page_rows))
        return TrackingHistoryPage(points, has_more, next_before_step)

    def request_refresh(self, local_run_id):
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            binding = connection.execute("SELECT 1 FROM tracking_bindings WHERE local_run_id=?", (local_run_id,)).fetchone()
            if binding is None:
                raise ConflictError("Bind this local run to an exact W&B run before refreshing")
            row = connection.execute(
                """SELECT id,state FROM jobs WHERE kind='tracking.refresh'
                   AND json_extract(payload,'$.local_run_id')=? AND state IN ('pending','running')
                   ORDER BY available_at LIMIT 1""", (local_run_id,),
            ).fetchone()
            if row:
                connection.execute(
                    "UPDATE tracking_sync_state SET status=?,active_job_id=? WHERE local_run_id=?",
                    ("RUNNING" if row["state"] == "running" else "QUEUED", row["id"], local_run_id),
                )
                return {"job_id": row["id"], "status": row["state"], "reused": True}
            job_id = uuid.uuid4().hex
            payload = json.dumps({"local_run_id": local_run_id}, sort_keys=True, separators=(",", ":"))
            connection.execute(
                """INSERT INTO jobs(id,kind,payload,state,attempts,available_at)
                   VALUES(?, 'tracking.refresh', ?, 'pending', 0, ?)""", (job_id, payload, now),
            )
            connection.execute(
                """UPDATE tracking_sync_state SET status='QUEUED',active_job_id=?,last_attempt_at=?,error_category=NULL
                   WHERE local_run_id=?""", (job_id, now, local_run_id),
            )
            return {"job_id": job_id, "status": "pending", "reused": False}

    def begin_refresh(self, local_run_id, job_id, lease_token):
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            cursor = connection.execute(
                """UPDATE tracking_sync_state SET status='RUNNING',last_attempt_at=?
                   WHERE local_run_id=? AND active_job_id=? AND status='QUEUED'
                     AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND state='running'
                                 AND lease_token=? AND leased_until>?)""",
                (now, local_run_id, job_id, job_id, lease_token, now),
            )
            return cursor.rowcount == 1

    def refresh_context(self, local_run_id):
        with self.session.connection() as connection:
            row = connection.execute(
                """SELECT b.*,s.history_traversed_end,s.history_complete,s.artifact_cursor,s.artifact_has_more
                   FROM tracking_bindings b JOIN tracking_sync_state s USING(local_run_id)
                   WHERE b.local_run_id=?""", (local_run_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError("W&B binding was removed before refresh")
        binding = TrackingBinding(local_run_id, row["entity"], row["project"], row["remote_run_id"], row["bound_by"])
        cursor = TrackingCursor(row["history_traversed_end"], bool(row["history_complete"]),
                                row["artifact_cursor"], bool(row["artifact_has_more"]))
        return binding, cursor

    def commit_batch(self, local_run_id, job_id, lease_token, batch):
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            state = connection.execute(
                "SELECT status,active_job_id FROM tracking_sync_state WHERE local_run_id=?", (local_run_id,)
            ).fetchone()
            job = connection.execute(
                "SELECT state,lease_token,leased_until FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if (state is None or state["status"] != "RUNNING" or state["active_job_id"] != job_id
                    or job is None or job["state"] != "running" or job["lease_token"] != lease_token
                    or not job["leased_until"] or job["leased_until"] <= now):
                raise ConflictError("Tracking refresh lost its active cache claim")
            connection.execute("DELETE FROM tracking_metrics WHERE local_run_id=? AND source='summary'", (local_run_id,))
            connection.executemany(
                """INSERT INTO tracking_metrics(local_run_id,source,metric_key,step,value)
                   VALUES(?,'summary',?,-1,?) ON CONFLICT(local_run_id,source,metric_key,step)
                   DO UPDATE SET value=excluded.value""",
                [(local_run_id, key, value) for key, value in batch.summary],
            )
            connection.executemany(
                """INSERT INTO tracking_metrics(local_run_id,source,metric_key,step,value)
                   VALUES(?,'history',?,?,?) ON CONFLICT(local_run_id,source,metric_key,step)
                   DO UPDATE SET value=excluded.value""",
                [(local_run_id, key, step, value) for key, step, value in batch.history],
            )
            connection.executemany(
                """INSERT INTO tracking_artifacts(local_run_id,remote_artifact_id,artifact_type,name,version,state,size_bytes,digest,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(local_run_id,remote_artifact_id) DO UPDATE SET
                   artifact_type=excluded.artifact_type,name=excluded.name,version=excluded.version,state=excluded.state,
                   size_bytes=excluded.size_bytes,digest=excluded.digest,created_at=excluded.created_at""",
                [(local_run_id, item["remote_artifact_id"], item.get("artifact_type"), item.get("name"),
                  item.get("version"), item.get("state"), item.get("size_bytes"), item.get("digest"),
                  item.get("created_at")) for item in batch.artifacts],
            )
            connection.execute(
                """UPDATE tracking_sync_state SET status='READY',active_job_id=NULL,
                   history_traversed_end=?,history_complete=?,artifact_cursor=?,artifact_has_more=?,
                   last_success_at=?,error_category=NULL WHERE local_run_id=?""",
                (batch.history_traversed_end, int(batch.history_complete), batch.artifact_cursor,
                 int(batch.artifact_has_more), now, local_run_id),
            )

    def fail_refresh(self, local_run_id, job_id, lease_token, category):
        allowed = {"CONFIGURED_UNAVAILABLE", "DEPENDENCY_MISSING", "TIMEOUT", "REMOTE_AUTH",
                   "RATE_LIMITED", "INVALID_RESPONSE", "REMOTE_UNAVAILABLE", "BUDGET_EXHAUSTED", "INTERRUPTED"}
        safe = category if category in allowed else "REMOTE_UNAVAILABLE"
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            job = connection.execute(
                "SELECT state,lease_token,leased_until FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if (job is None or job["state"] != "running" or job["lease_token"] != lease_token
                    or not job["leased_until"] or job["leased_until"] <= now):
                return False
            cursor = connection.execute(
                """UPDATE tracking_sync_state SET status='ERROR',active_job_id=NULL,
                   last_attempt_at=?,error_category=? WHERE local_run_id=? AND active_job_id=?
                     AND status IN ('QUEUED','RUNNING')""",
                (now, safe, local_run_id, job_id),
            )
            return cursor.rowcount == 1

    def recover_interrupted(self):
        now = _stamp()
        with self.session.transaction(), self.session.connection() as connection:
            connection.execute(
                """UPDATE jobs SET state='failed',last_error='Tracking refresh interrupted by coordinator restart',
                   lease_token=NULL,leased_until=NULL WHERE kind='tracking.refresh' AND state IN ('pending','running')"""
            )
            cursor = connection.execute(
                """UPDATE tracking_sync_state SET status='ERROR',active_job_id=NULL,last_attempt_at=?,
                   error_category='INTERRUPTED' WHERE status IN ('QUEUED','RUNNING')""", (now,),
            )
            return cursor.rowcount

    @staticmethod
    def _binding_dict(row):
        return {"local_run_id": row["local_run_id"], "entity": row["entity"], "project": row["project"],
                "remote_run_id": row["remote_run_id"], "bound_by": row["bound_by"], "created_at": row["created_at"]}
