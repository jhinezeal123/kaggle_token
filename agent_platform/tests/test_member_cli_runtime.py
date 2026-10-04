"""Focused runtime cases for the member-local CLI adapter (phase 2a)."""
from __future__ import annotations

import base64
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_platform.application.member_job_service import MemberJobService, canonical_digest
from agent_platform.infrastructure.member_cli_runtime import MemberCliRuntime, MemberCliRuntimeError
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.agent_runtime import RuntimePermissionRequired, RuntimeRequest, RuntimeCancelled
from agent_platform.ports.member_jobs import MemberJobConflict

WS = "ws-member-1"
OWNER = "owner-1"
ROLES = ("planner", "coder", "checker", "analyst")


class FixtureRequestStore:
    """Fixture request store: the real persisted request store arrives with the HTTP unit."""

    def __init__(self, records):
        self._records = records

    def get_request(self, workspace_id, request_id):
        record = self._records.get(request_id)
        if record is None or record.get("workspace_id") != workspace_id:
            return None
        return dict(record)


def build(tmp_path, records=None):
    path = tmp_path / "workspaces" / "ws.sqlite3"
    migration = connect(path)
    migrate_workspace(migration, 12)
    migration.close()
    session = SQLiteSession(path, WS)
    store = SqliteMemberJobsStore(session)
    service = MemberJobService(session, store)
    requests = FixtureRequestStore(records if records is not None else {
        "req-1": {"id": "req-1", "workspace_id": WS, "created_by": OWNER, "status": "RUNNING"}})
    runtime = MemberCliRuntime(workspace_id=WS, requests=requests, service=service, store=store,
                               poll_seconds=0.01)
    return path, store, service, runtime


def rows(path, sql, args=()):
    connection = connect(path)
    try:
        return [tuple(row) for row in connection.execute(sql, args)]
    finally:
        connection.close()


def progress_events():
    events = []
    return events, lambda event: events.append(event)


def run_in_thread(runtime, request, cancelled=lambda: False):
    holder = {}
    events, progress = progress_events()

    def work():
        try:
            holder["result"] = runtime.run(request, progress, cancelled)
        except BaseException as exc:  # noqa: BLE001 - the test asserts on the failure type
            holder["error"] = exc

    thread = threading.Thread(target=work)
    thread.start()
    return thread, holder, events


def claim_when_queued(service, actor=OWNER, timeout=5.0):
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        job = service.claim(workspace_id=WS, actor_id=actor, now=datetime.now(timezone.utc))
        if job is not None:
            return job
        _time.sleep(0.01)
    return None


def payload_for(role, text="stage output", files=None):
    return {"role": role, "text": text, "files": files or {}}


def test_all_four_roles_bind_prompt_context_and_server_side_assignee(tmp_path):
    path, _, service, runtime = build(tmp_path)
    for role in ROLES:
        request = RuntimeRequest("req-1", role, f"PROMPT-{role}", Path("C:/coordinator/secret-workdir"),
                                 timeout_seconds=10, max_output_bytes=100_000)
        thread, holder, _ = run_in_thread(runtime, request)
        claim = claim_when_queued(service)
        assert claim is not None and claim.actor_id == OWNER and claim.role == role
        service.submit_result(job_id=claim.id, workspace_id=WS, actor_id=OWNER, nonce=claim.lease_nonce,
                              context_digest=claim.context_digest,
                              payload=payload_for(role, text=f"done-{role}"), now=datetime.now(timezone.utc))
        thread.join(timeout=10)
        assert holder["result"].text == f"done-{role}"
        stored = rows(path, "SELECT prompt,context_digest,actor_id FROM member_stage_jobs WHERE id=?",
                      (claim.id,))[0]
        context = json.loads(stored[0])
        assert context["role"] == role and context["prompt"] == f"PROMPT-{role}"
        assert context["timeout_seconds"] == 10 and context["max_output_bytes"] == 100_000
        assert stored[1] == canonical_digest(context)
        assert "coordinator" not in stored[0] and "secret-workdir" not in stored[0]
        assert stored[2] == OWNER
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(4,)]


def test_fixture_claimant_result_is_decoded_from_the_persisted_payload(tmp_path):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "PROMPT-coder", Path("C:/coordinator/work"),
                             timeout_seconds=10, max_output_bytes=100_000)
    thread, holder, _ = run_in_thread(runtime, request)
    claim = claim_when_queued(service)
    files = {"proposal.diff": base64.b64encode(b"diff --git a/x b/x").decode()}
    service.submit_result(job_id=claim.id, workspace_id=WS, actor_id=OWNER, nonce=claim.lease_nonce,
                          context_digest=claim.context_digest,
                          payload=payload_for("coder", text="the diff", files=files),
                          now=datetime.now(timezone.utc))
    thread.join(timeout=10)
    result = holder["result"]
    assert result.text == "the diff" and result.files == {"proposal.diff": b"diff --git a/x b/x"}
    assert rows(path, "SELECT state FROM member_stage_jobs WHERE id=?", (claim.id,)) == [("done",)]


def test_missing_or_wrong_workspace_request_queues_nothing(tmp_path):
    path, _, _, runtime = build(tmp_path)
    for request in (
        RuntimeRequest("missing", "coder", "p", Path("C:/w"), timeout_seconds=5),
        RuntimeRequest("req-1", "coder", "p", Path("C:/w"), timeout_seconds=5),
    ):
        holder_runtime = runtime if request.request_id == "req-1" else runtime
        with pytest.raises(MemberCliRuntimeError):
            if request.request_id == "missing":
                holder_runtime.run(request, lambda event: None, lambda: False)
            else:
                other = MemberCliRuntime(workspace_id="ws-other", requests=runtime._requests,
                                         service=runtime._service, store=runtime._store, poll_seconds=0.01)
                other.run(request, lambda event: None, lambda: False)
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(0,)]
    assert rows(path, "SELECT COUNT(*) FROM events") == [(0,)]


def test_unclaimed_timeout_quarantines_once_and_never_queues_a_second_job(tmp_path):
    path, _, _, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path("C:/w"), timeout_seconds=1, max_output_bytes=1000)
    with pytest.raises(TimeoutError):
        runtime.run(request, lambda event: None, lambda: False)
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    assert rows(path, "SELECT event_type FROM events ORDER BY sequence") == [
        ("member_stage_job.queued",), ("member_stage_job.quarantined",)]


def test_claimed_disconnect_is_uncertain_not_replayed(tmp_path):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path("C:/w"), timeout_seconds=1, max_output_bytes=1000)
    thread, holder, events = run_in_thread(runtime, request)
    claim = claim_when_queued(service)
    assert claim is not None
    thread.join(timeout=10)
    assert isinstance(holder["error"], RuntimePermissionRequired)
    assert [event.permission_required for event in events] == [False, True]
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(1,)]
    assert ("member_stage_job.done",) not in rows(path, "SELECT event_type FROM events")


def test_explicit_cancellation_persists_intent_and_is_terminal_when_unclaimed(tmp_path):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path("C:/w"), timeout_seconds=10, max_output_bytes=1000)
    flag = {"cancelled": False}

    def cancelled():
        return flag["cancelled"]

    thread, holder, _ = run_in_thread(runtime, request, cancelled)
    import time as _time
    deadline = _time.monotonic() + 5
    while _time.monotonic() < deadline and rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(0,)]:
        _time.sleep(0.01)
    flag["cancelled"] = True
    thread.join(timeout=10)
    assert isinstance(holder["error"], RuntimeCancelled)
    assert rows(path, "SELECT state,lease_nonce FROM member_stage_jobs") == [("cancelled", None)]
    assert ("member_stage_job.cancelled",) in rows(path, "SELECT event_type FROM events")


def test_stage_deadline_is_canonical_and_malformed_values_write_nothing(tmp_path):
    path, _, service, _ = build(tmp_path)
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    job = service.open_stage(workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=OWNER,
                             prompt="p", context_digest="ctx", deadline_at=later.isoformat().replace("+00:00", "Z"),
                             now=datetime.now(timezone.utc))
    stored = rows(path, "SELECT deadline_at FROM member_stage_jobs WHERE id=?", (job.id,))[0][0]
    assert stored == later.isoformat() and stored.endswith("+00:00")
    before = rows(path, "SELECT COUNT(*) FROM member_stage_jobs")
    for bad in ("not-a-time", "2026-10-04T12:00:00", "", None, 17):
        with pytest.raises(MemberJobConflict):
            service.open_stage(workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=OWNER,
                               prompt="p", context_digest="ctx", deadline_at=bad, now=datetime.now(timezone.utc))
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == before
    assert rows(path, "SELECT COUNT(*) FROM events WHERE event_type='member_stage_job.queued'") == [(1,)]
    assert canonical_digest({"a": 1}) == canonical_digest({"a": 1})