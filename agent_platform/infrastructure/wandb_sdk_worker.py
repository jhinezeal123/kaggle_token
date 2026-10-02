"""Pinned optional-SDK child. Input/output are bounded JSON, never SDK logs."""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys

from agent_platform.infrastructure.wandb_sdk_contract import SDK_VERSION


PAGE_SIZE_STEPS = 250
HISTORY_PAGE_BUDGET = 3
HISTORY_ROW_BUDGET = 1500
HISTORY_ROW_LIMIT = 750
HISTORY_POINT_BUDGET = 8000
HISTORY_POINTS_PER_ROW_LIMIT = 100
SUMMARY_KEY_LIMIT = 1000
ARTIFACT_PAGE_SIZE = 25
ARTIFACT_PAGE_BUDGET = 1
ARTIFACT_LABEL_LIMIT = 300
RESPONSE_BYTES = 1_500_000
_SENSITIVE = re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|password|secret|authorization|bearer)\s*[:=]")
_URL = re.compile(r"(?i)https?://")
_SENSITIVE_NAMES = {"token", "password", "secret", "apikey", "authorization", "credential", "cookie"}


class WorkerFailure(Exception):
    def __init__(self, category):
        self.category = category


def _finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _safe_key(value):
    normalized = re.sub(r"[^a-z0-9]", "", value.casefold()) if isinstance(value, str) else ""
    if (not isinstance(value, str) or not 1 <= len(value) <= 256 or "\x00" in value
            or _SENSITIVE.search(value) or _URL.search(value) or normalized in _SENSITIVE_NAMES
            or normalized.endswith(("token", "password", "secret", "apikey", "authorization", "credential", "cookie"))):
        raise WorkerFailure("INVALID_RESPONSE")
    return value


def collect_history(run, traversed_end):
    """Read complete sparse range pages with the pinned HistoryScan private page primitive."""
    last_step = run.lastHistoryStep
    if type(last_step) is not int or last_step < -1:
        raise WorkerFailure("INVALID_RESPONSE")
    stop = max(0, last_step + 1)
    start = max(0, traversed_end - 100)
    if start >= stop:
        return [], max(traversed_end, stop), True
    scan = run.scan_history(keys=None, min_step=start, max_step=stop,
                            page_size=PAGE_SIZE_STEPS, use_cache=False)
    rows_by_key_step = {}
    total_rows = 0
    page_count = 0
    point_count = 0
    page_end = start
    while page_end < stop and page_count < HISTORY_PAGE_BUDGET:
        offset = scan.page_offset
        expected_end = min(offset + PAGE_SIZE_STEPS, stop)
        # Do not use the iterator: __next__ can silently issue arbitrarily many
        # empty-page requests across sparse ranges.
        scan._load_next()
        if scan.page_offset != offset + scan.page_size:
            raise WorkerFailure("INVALID_RESPONSE")
        page_rows = scan.rows
        if not isinstance(page_rows, list) or len(page_rows) > HISTORY_ROW_LIMIT:
            raise WorkerFailure("BUDGET_EXHAUSTED")
        if total_rows + len(page_rows) > HISTORY_ROW_BUDGET:
            # Keep only prior complete pages. The current page remains the
            # continuation point and is fetched again on the next explicit job.
            if page_count == 0:
                raise WorkerFailure("BUDGET_EXHAUSTED")
            break
        candidate = []
        over_budget = False
        for row in page_rows:
            if not isinstance(row, dict):
                raise WorkerFailure("INVALID_RESPONSE")
            step = row.get("_step")
            if type(step) is not int or step < offset or step >= expected_end:
                raise WorkerFailure("INVALID_RESPONSE")
            row_points = 0
            for raw_key, value in row.items():
                if raw_key == "_step" or not _finite_number(value):
                    continue
                key = _safe_key(raw_key)
                candidate.append((key, step, float(value)))
                row_points += 1
                if (row_points > HISTORY_POINTS_PER_ROW_LIMIT
                        or point_count + len(candidate) > HISTORY_POINT_BUDGET):
                    over_budget = True
                    break
            if over_budget:
                break
        if point_count + len(candidate) > HISTORY_POINT_BUDGET:
            over_budget = True
        if over_budget:
            if page_count == 0:
                raise WorkerFailure("BUDGET_EXHAUSTED")
            break
        # The range is considered traversed only after every row validates.
        for key, step, value in candidate:
            rows_by_key_step[(key, step)] = value
        total_rows += len(page_rows)
        point_count += len(candidate)
        page_end = expected_end
        page_count += 1
    complete = page_end >= stop
    end = max(traversed_end, page_end)
    return [(key, step, value) for (key, step), value in sorted(rows_by_key_step.items())], end, complete


def _summary(run):
    raw = run.summary_metrics
    if not isinstance(raw, dict) or len(raw) > SUMMARY_KEY_LIMIT:
        raise WorkerFailure("INVALID_RESPONSE")
    return [( _safe_key(key), float(value)) for key, value in raw.items() if _finite_number(value)]


def _artifacts(run, cursor):
    # These private paginator calls and field names are tied to SDK_VERSION.
    from wandb.apis.public.artifacts import RunArtifacts

    page = RunArtifacts(run._service_api, run, mode="logged", per_page=ARTIFACT_PAGE_SIZE, start=cursor)
    page.update_variables()
    page._update_response()
    connection = page.last_response
    if connection is None:
        raise WorkerFailure("INVALID_RESPONSE")
    items = []
    if len(connection.edges) > ARTIFACT_PAGE_SIZE:
        raise WorkerFailure("BUDGET_EXHAUSTED")
    for item in connection.nodes():
        sequence = item.artifact_sequence
        version_index = item.version_index
        state = item.state.value if hasattr(item.state, "value") else str(item.state)
        fields = {
            "remote_artifact_id": str(item.id),
            "artifact_type": str(item.artifact_type.name),
            "name": str(sequence.name),
            "version": f"v{version_index}" if type(version_index) is int else None,
            "state": state,
            "size_bytes": item.size if type(item.size) is int and item.size >= 0 else None,
            "digest": str(item.digest),
            "created_at": str(item.created_at),
        }
        for name in ("remote_artifact_id", "artifact_type", "name", "version", "state", "digest", "created_at"):
            value = fields[name]
            if value is not None and (len(value) > ARTIFACT_LABEL_LIMIT or _SENSITIVE.search(value) or _URL.search(value)):
                fields[name] = None if name != "remote_artifact_id" else ""
        if not fields["remote_artifact_id"]:
            raise WorkerFailure("INVALID_RESPONSE")
        items.append(fields)
    next_cursor = page.cursor if connection.has_next else None
    return items, next_cursor, bool(connection.has_next)


def fetch(request):
    if not isinstance(request, dict) or set(request) != {"entity", "project", "remote_run_id", "history_traversed_end", "artifact_cursor"}:
        raise WorkerFailure("INVALID_RESPONSE")
    if (not isinstance(request["entity"], str) or not isinstance(request["project"], str)
            or not isinstance(request["remote_run_id"], str) or type(request["history_traversed_end"]) is not int
            or request["history_traversed_end"] < 0
            or (request["artifact_cursor"] is not None and (not isinstance(request["artifact_cursor"], str) or len(request["artifact_cursor"]) > 4096))):
        raise WorkerFailure("INVALID_RESPONSE")
    api_key = os.environ.get("AGENT_WANDB_API_KEY")
    if not api_key:
        raise WorkerFailure("CONFIGURED_UNAVAILABLE")
    try:
        try:
            import wandb
        except (ImportError, ModuleNotFoundError):
            raise WorkerFailure("DEPENDENCY_MISSING") from None
        if getattr(wandb, "__version__", None) != SDK_VERSION:
            raise WorkerFailure("DEPENDENCY_MISSING")
        from wandb.apis.public import Api
        # Retry controls are private and only accepted for this exact pinned
        # SDK build; the parent also enforces a hard whole-process deadline.
        overrides = {
            "base_url": "https://api.wandb.ai",
            "x_graphql_retry_max": 0,
            "x_graphql_retry_wait_min_seconds": 0,
            "x_graphql_retry_wait_max_seconds": 0,
            "x_graphql_timeout_seconds": 5,
        }
        api = Api(api_key=api_key, timeout=5, overrides=overrides)
        run = api.run(f"{request['entity']}/{request['project']}/{request['remote_run_id']}")
        summary = _summary(run)
        history, history_end, history_complete = collect_history(run, request["history_traversed_end"])
        artifacts, artifact_cursor, artifact_has_more = _artifacts(run, request["artifact_cursor"])
        result = {"ok": True, "summary": summary, "history": history, "artifacts": artifacts,
                  "history_traversed_end": history_end, "history_complete": history_complete,
                  "artifact_cursor": artifact_cursor, "artifact_has_more": artifact_has_more}
    except WorkerFailure:
        raise
    except Exception as exc:
        name = type(exc).__name__.casefold()
        if "auth" in name or "permission" in name or "unauthorized" in name:
            raise WorkerFailure("REMOTE_AUTH") from None
        if "rate" in name or "429" in name:
            raise WorkerFailure("RATE_LIMITED") from None
        raise WorkerFailure("REMOTE_UNAVAILABLE") from None
    return result


def main():
    protocol = sys.stdout.buffer
    try:
        request_bytes = sys.stdin.buffer.read(16_385)
        if len(request_bytes) > 16_384:
            raise WorkerFailure("BUDGET_EXHAUSTED")
        request = json.loads(request_bytes.decode("utf-8"))
        # SDK logs and warnings must never share the protocol channel.
        with contextlib.redirect_stdout(sys.stderr):
            result = fetch(request)
        payload = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(payload) > RESPONSE_BYTES:
            raise WorkerFailure("BUDGET_EXHAUSTED")
    except WorkerFailure as exc:
        payload = json.dumps({"ok": False, "category": exc.category}, separators=(",", ":")).encode("ascii")
    except Exception:
        payload = b'{"ok":false,"category":"INVALID_RESPONSE"}'
    protocol.write(payload)
    protocol.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
