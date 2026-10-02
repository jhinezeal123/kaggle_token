"""Owner-controlled cached tracking reads and bounded refresh orchestration."""
from __future__ import annotations

import math
import re

from agent_platform.ports.tracking import TrackingBatch


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_SENSITIVE_METRIC_NAMES = {"token", "password", "secret", "apikey", "authorization", "credential", "cookie"}
_SENSITIVE_LABEL = re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|password|secret|authorization|bearer)\s*[:=]|https?://")
_ERRORS = {
    "CONFIGURED_UNAVAILABLE", "DEPENDENCY_MISSING", "TIMEOUT", "REMOTE_AUTH",
    "RATE_LIMITED", "INVALID_RESPONSE", "REMOTE_UNAVAILABLE", "BUDGET_EXHAUSTED",
    "INTERRUPTED",
}


class TrackingReadError(RuntimeError):
    def __init__(self, category: str):
        self.category = category if category in _ERRORS else "REMOTE_UNAVAILABLE"
        super().__init__(self.category)


class TrackingService:
    """Application boundary; concrete SQL and SDK work stays in infrastructure."""

    def __init__(self, cache, reader):
        self.cache = cache
        self.reader = reader

    def bind(self, local_run_id: str, entity: str, project: str, remote_run_id: str, actor_id: str):
        if not all(isinstance(item, str) for item in (local_run_id, entity, project, remote_run_id, actor_id)):
            raise ValueError("Tracking binding identifiers must be strings")
        if not _IDENTIFIER.fullmatch(entity) or not _IDENTIFIER.fullmatch(project) or not _RUN_ID.fullmatch(remote_run_id):
            raise ValueError("Tracking run reference must contain only an entity, project, and run identifier")
        return self.cache.bind(local_run_id, entity, project, remote_run_id, actor_id)

    def snapshot(self, local_run_id: str):
        return self.cache.snapshot(local_run_id)

    def request_refresh(self, local_run_id: str):
        return self.cache.request_refresh(local_run_id)

    def process_job(self, job) -> bool:
        local_run_id = job.payload.get("local_run_id") if isinstance(job.payload, dict) else None
        if not isinstance(local_run_id, str):
            return False
        if not self.cache.begin_refresh(local_run_id, job.id, job.lease_token):
            return False
        try:
            binding, cursor = self.cache.refresh_context(local_run_id)
            batch = self.reader.read(binding, cursor)
            self._validate_batch(batch)
            if batch.history_traversed_end < cursor.history_traversed_end:
                raise TrackingReadError("INVALID_RESPONSE")
            if not batch.history_complete and batch.history_traversed_end == cursor.history_traversed_end:
                raise TrackingReadError("BUDGET_EXHAUSTED")
            if batch.artifact_has_more and (not batch.artifact_cursor or batch.artifact_cursor == cursor.artifact_cursor):
                raise TrackingReadError("INVALID_RESPONSE")
            self.cache.commit_batch(local_run_id, job.id, job.lease_token, batch)
            return True
        except TrackingReadError as exc:
            self.cache.fail_refresh(local_run_id, job.id, job.lease_token, exc.category)
            return False
        except Exception:
            # Never persist exception text, SDK bodies, URLs, or tracebacks.
            self.cache.fail_refresh(local_run_id, job.id, job.lease_token, "REMOTE_UNAVAILABLE")
            return False

    def recover_interrupted(self):
        return self.cache.recover_interrupted()

    @staticmethod
    def _validate_batch(batch: TrackingBatch):
        if not isinstance(batch, TrackingBatch):
            raise TrackingReadError("INVALID_RESPONSE")
        if (type(batch.history_traversed_end) is not int or batch.history_traversed_end < 0
                or type(batch.history_complete) is not bool or type(batch.artifact_has_more) is not bool
                or (batch.artifact_cursor is not None and
                    (not isinstance(batch.artifact_cursor, str) or len(batch.artifact_cursor) > 4096))):
            raise TrackingReadError("INVALID_RESPONSE")
        if len(batch.history) > 1500 or len(batch.summary) > 1000 or len(batch.artifacts) > 100:
            raise TrackingReadError("BUDGET_EXHAUSTED")
        for key, value in batch.summary:
            if (not isinstance(key, str) or not 1 <= len(key) <= 256 or TrackingService._sensitive_metric_name(key)
                    or type(value) not in (int, float) or not math.isfinite(value)):
                raise TrackingReadError("INVALID_RESPONSE")
        for key, step, value in batch.history:
            if (not isinstance(key, str) or not 1 <= len(key) <= 256 or TrackingService._sensitive_metric_name(key)
                    or type(step) is not int or step < 0
                    or type(value) not in (int, float) or not math.isfinite(value)):
                raise TrackingReadError("INVALID_RESPONSE")
        allowed = {"remote_artifact_id", "artifact_type", "name", "version", "state", "size_bytes", "digest", "created_at"}
        for item in batch.artifacts:
            if (not isinstance(item, dict) or set(item) - allowed
                    or not isinstance(item.get("remote_artifact_id"), str)
                    or not 1 <= len(item["remote_artifact_id"]) <= 256
                    or _SENSITIVE_LABEL.search(item["remote_artifact_id"])):
                raise TrackingReadError("INVALID_RESPONSE")
            if item.get("size_bytes") is not None and (type(item["size_bytes"]) is not int or item["size_bytes"] < 0):
                raise TrackingReadError("INVALID_RESPONSE")
            if any(value is not None and (not isinstance(value, str) or len(value) > 512)
                   for key, value in item.items() if key != "size_bytes"):
                raise TrackingReadError("INVALID_RESPONSE")
            if any(value is not None and _SENSITIVE_LABEL.search(value)
                   for key, value in item.items() if key != "size_bytes"):
                raise TrackingReadError("INVALID_RESPONSE")

    @staticmethod
    def _sensitive_metric_name(value: str) -> bool:
        normalized = re.sub(r"[^a-z0-9]", "", value.casefold())
        return normalized in _SENSITIVE_METRIC_NAMES or normalized.endswith(
            ("token", "password", "secret", "apikey", "authorization", "credential", "cookie")
        )
