"""Focused runtime cases for the member-local CLI adapter (phase 2a, corrected)."""
from __future__ import annotations

import base64
import json
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import agent_platform.infrastructure.member_cli_runtime as runtime_module
from agent_platform.application.member_job_service import MemberJobService, canonical_digest
from agent_platform.infrastructure.member_cli_runtime import MemberCliRuntime, MemberCliRuntimeError
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.agent_runtime import RuntimeCancelled, RuntimePermissionRequired, RuntimeRequest
from agent_platform.ports.member_jobs import MemberJobConflict

WS = "ws-member-1"
OWNER = "owner-1"
ROLES = ("planner", "coder", "checker", "analyst")
COORDINATOR_ROOT = r"C:\Users\DELL\.codex\worktrees\ws-acct\kaggle_token\.runtime\storage\run-1"


class FixtureRequestStore:
    """Fixture request store: the real persisted store arrives with the HTTP unit."""

    def __init__(self, records):
        self._records = records

    def get_request(self, workspace_id, request_id):
        record = self._records.get(request_id)
        if record is None or record.get("workspace_id") != workspace_id:
            return None
        return dict(record)


def build(tmp_path, records=None, **runtime_kwargs):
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
                               poll_seconds=0.01, **runtime_kwargs)
    return path, store, service, runtime


def rows(path, sql, args=()):
    connection = connect(path)
    try:
        return [tuple(row) for row in connection.execute(sql, args)]
    finally:
        connection.close()


def run_in_thread(runtime, request, cancelled=lambda: False):
    holder = {}
    events = []

    def work():
        try:
            holder["result"] = runtime.run(request, events.append, cancelled)
        except BaseException as exc:  # noqa: BLE001 - the test asserts on the failure type
            holder["error"] = exc

    thread = threading.Thread(target=work)
    thread.start()
    return thread, holder, events


def wait_for_job(path, timeout=5.0):
    horizon = _time.monotonic() + timeout
    while _time.monotonic() < horizon:
        found = rows(path, "SELECT COUNT(*) FROM member_stage_jobs")
        if found != [(0,)]:
            return True
        _time.sleep(0.01)
    return False


def claim_when_queued(service, actor=OWNER, timeout=5.0):
    horizon = _time.monotonic() + timeout
    while _time.monotonic() < horizon:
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
        request = RuntimeRequest("req-1", role, f"PROMPT-{role}", Path(COORDINATOR_ROOT),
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
        assert stored[1] == canonical_digest(context) and stored[2] == OWNER
        assert "C:" not in stored[0] and "Users" not in stored[0]
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(4,)]


def test_real_coder_prompt_transfers_no_coordinator_path_and_keeps_every_byte(tmp_path):
    path, _, service, runtime = build(tmp_path)
    plan = {"summary": "PLAN-BYTES", "steps": ["a", "b"]}
    for allowed_root in (COORDINATOR_ROOT, COORDINATOR_ROOT.replace("\\", "/")):
        code_prompt = {"plan": plan, "allowed_root": allowed_root, "template": "TEMPLATE-BYTES",
                       "data": {"rows": [1, 2]}, "evaluation": "EVAL-BYTES"}
        prompt = json.dumps(code_prompt, sort_keys=True, separators=(",", ":"))
        request = RuntimeRequest("req-1", "coder", prompt, Path(COORDINATOR_ROOT),
                                 timeout_seconds=10, max_output_bytes=100_000)
        thread, holder, _ = run_in_thread(runtime, request)
        claim = claim_when_queued(service)
        service.submit_result(job_id=claim.id, workspace_id=WS, actor_id=OWNER, nonce=claim.lease_nonce,
                              context_digest=claim.context_digest, payload=payload_for("coder", text="ok"),
                              now=datetime.now(timezone.utc))
        thread.join(timeout=10)
        stored = rows(path, "SELECT prompt,context_digest FROM member_stage_jobs WHERE id=?", (claim.id,))[0][0]
        assert "C:" not in stored and "Users" not in stored and ".codex" not in stored
        assert "TEMPLATE-BYTES" in stored and "PLAN-BYTES" in stored and "EVAL-BYTES" in stored
        transferred = json.loads(stored)
        assert transferred["role"] == "coder"
        assert json.loads(transferred["prompt"]) == {**code_prompt, "allowed_root": "."}
        assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs WHERE context_digest=?",
                    (canonical_digest(transferred),))[0][0] >= 1
        assert holder["result"].text == "ok"


def test_fixture_claimant_result_is_decoded_from_the_persisted_payload(tmp_path):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "PROMPT-coder", Path(COORDINATOR_ROOT),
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
    with pytest.raises(MemberCliRuntimeError):
        runtime.run(RuntimeRequest("missing", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=5),
                    lambda event: None, lambda: False)
    other = MemberCliRuntime(workspace_id="ws-other", requests=runtime._requests, service=runtime._service,
                             store=runtime._store, poll_seconds=0.01)
    with pytest.raises(MemberCliRuntimeError):
        other.run(RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=5),
                  lambda event: None, lambda: False)
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(0,)]
    assert rows(path, "SELECT COUNT(*) FROM events") == [(0,)]


def test_unclaimed_stage_is_quarantined_with_the_resubmit_hint(tmp_path):
    # claim_wait_seconds is injected directly: the constructor default was bound when the class was
    # created, so patching the module constant afterwards would not change it.
    path, _, service, runtime = build(tmp_path, claim_wait_seconds=0.05)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=30,
                             max_output_bytes=1000)
    with pytest.raises(RuntimePermissionRequired) as failure:
        runtime.run(request, lambda event: None, lambda: False)
    assert "submit this request again" in str(failure.value)
    # Nothing ran, and the one outstanding job is quarantined for review rather than left claimable:
    # no living research consumer would ever read a result for it, so it must not become an orphan.
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(1,)]
    assert rows(path, "SELECT event_type FROM events ORDER BY sequence") == [
        ("member_stage_job.queued",), ("member_stage_job.quarantined",)]
    assert ("member_stage_job.done",) not in rows(path, "SELECT event_type FROM events")
    assert service.claim(workspace_id=WS, actor_id=OWNER, now=datetime.now(timezone.utc)) is None


def test_unclaimed_stage_past_its_absolute_deadline_is_quarantined_once(tmp_path):
    # The connector wait window is clamped by the stage deadline and the deadline is handled first,
    # so a budget that expires with nothing claimed keeps the existing deadline failure.
    path, _, _, runtime = build(tmp_path, claim_wait_seconds=99.0)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=1,
                             max_output_bytes=1000)
    with pytest.raises(TimeoutError):
        runtime.run(request, lambda event: None, lambda: False)
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(1,)]
    assert rows(path, "SELECT event_type FROM events ORDER BY sequence") == [
        ("member_stage_job.queued",), ("member_stage_job.quarantined",)]


def test_claimed_disconnect_is_uncertain_not_replayed(tmp_path):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=1,
                             max_output_bytes=1000)
    thread, holder, events = run_in_thread(runtime, request)
    claim = claim_when_queued(service)
    assert claim is not None
    thread.join(timeout=10)
    assert isinstance(holder["error"], RuntimePermissionRequired)
    assert [event.permission_required for event in events] == [False, True]
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    assert ("member_stage_job.done",) not in rows(path, "SELECT event_type FROM events")


def test_proven_unsent_cancel_raises_runtime_cancelled(tmp_path):
    path, _, _, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=10,
                             max_output_bytes=1000)
    flag = {"cancelled": False}
    thread, holder, _ = run_in_thread(runtime, request, lambda: flag["cancelled"])
    assert wait_for_job(path)
    flag["cancelled"] = True
    thread.join(timeout=10)
    assert isinstance(holder["error"], RuntimeCancelled)
    assert rows(path, "SELECT state,lease_nonce FROM member_stage_jobs") == [("cancelled", None)]
    assert ("member_stage_job.cancelled",) in rows(path, "SELECT event_type FROM events")


def test_claimed_cancel_without_stop_ack_is_never_runtime_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "CANCEL_ACK_SECONDS", 0.3)
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=10,
                             max_output_bytes=1000)
    flag = {"cancelled": False}
    thread, holder, events = run_in_thread(runtime, request, lambda: flag["cancelled"])
    claim = claim_when_queued(service)
    assert claim is not None
    flag["cancelled"] = True
    thread.join(timeout=15)
    assert not isinstance(holder["error"], RuntimeCancelled)
    assert isinstance(holder["error"], RuntimePermissionRequired)
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("quarantined",)]
    kinds = [row[0] for row in rows(path, "SELECT event_type FROM events ORDER BY sequence")]
    assert "member_stage_job.cancel_requested" in kinds and "member_stage_job.quarantined" in kinds
    assert "member_stage_job.cancelled" not in kinds


def test_confirmed_stop_ack_raises_runtime_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "CANCEL_ACK_SECONDS", 5.0)
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=10,
                             max_output_bytes=1000)
    flag = {"cancelled": False}
    thread, holder, _ = run_in_thread(runtime, request, lambda: flag["cancelled"])
    claim = claim_when_queued(service)
    assert claim is not None
    flag["cancelled"] = True
    horizon = _time.monotonic() + 5
    while _time.monotonic() < horizon:
        if rows(path, "SELECT state FROM member_stage_jobs") == [("cancelling",)]:
            break
        _time.sleep(0.01)
    assert service.confirm_cancel(job_id=claim.id, workspace_id=WS, actor_id=OWNER,
                                  nonce=claim.lease_nonce,
                                  now=datetime.now(timezone.utc)) == {"state": "cancelled", "replayed": False}
    thread.join(timeout=15)
    assert isinstance(holder["error"], RuntimeCancelled)
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs") == [("cancelled", None)]


def test_late_cancel_still_waits_for_the_stop_ack(tmp_path, monkeypatch):
    """A cancel observed long after the stage started must still get a real ack window."""
    monkeypatch.setattr(runtime_module, "CANCEL_ACK_SECONDS", 5.0)
    clock = {"now": 0.0}

    def monotonic():
        return clock["now"]

    def sleep(seconds):
        clock["now"] += seconds

    path, _, service, runtime = build(tmp_path, monotonic=monotonic, sleep=sleep)
    flag = {"cancelled": False}
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=600,
                             max_output_bytes=1000)
    thread, holder, _ = run_in_thread(runtime, request, lambda: flag["cancelled"])
    claim = claim_when_queued(service)
    assert claim is not None
    clock["now"] = 30.0
    flag["cancelled"] = True
    horizon = _time.monotonic() + 10
    while _time.monotonic() < horizon:
        if rows(path, "SELECT state FROM member_stage_jobs") == [("cancelling",)]:
            break
        _time.sleep(0.01)
    assert service.confirm_cancel(job_id=claim.id, workspace_id=WS, actor_id=OWNER,
                                  nonce=claim.lease_nonce,
                                  now=datetime.now(timezone.utc)) == {"state": "cancelled", "replayed": False}
    thread.join(timeout=15)
    assert isinstance(holder["error"], RuntimeCancelled)
    assert clock["now"] >= 30.0
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs") == [("cancelled", None)]

def test_injected_transaction_failure_never_reports_a_saved_outcome(tmp_path, monkeypatch):
    path, _, service, runtime = build(tmp_path)
    request = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=10,
                             max_output_bytes=1000)
    flag = {"cancelled": False}
    thread, holder, _ = run_in_thread(runtime, request, lambda: flag["cancelled"])
    assert wait_for_job(path)
    flag["cancelled"] = True

    def broken_cancel(**kwargs):
        raise RuntimeError("workspace database is unavailable")

    monkeypatch.setattr(service, "request_cancel", broken_cancel)
    thread.join(timeout=15)
    assert isinstance(holder["error"], RuntimeError) and not isinstance(holder["error"], RuntimeCancelled)
    assert rows(path, "SELECT state FROM member_stage_jobs") == [("queued",)]
    kinds = [row[0] for row in rows(path, "SELECT event_type FROM events ORDER BY sequence")]
    assert "member_stage_job.cancelled" not in kinds and "member_stage_job.quarantined" not in kinds
    monkeypatch.undo()

    def broken_quarantine(**kwargs):
        raise RuntimeError("workspace database is unavailable")

    monkeypatch.setattr(service, "quarantine", broken_quarantine)
    short = RuntimeRequest("req-1", "coder", "p", Path(COORDINATOR_ROOT), timeout_seconds=1,
                           max_output_bytes=1000)
    with pytest.raises(RuntimeError) as failure:
        runtime.run(short, lambda event: None, lambda: False)
    assert not isinstance(failure.value, TimeoutError)
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs WHERE state='quarantined'") == [(0,)]


def test_stage_deadline_is_canonical_and_malformed_values_write_nothing(tmp_path):
    path, _, service, _ = build(tmp_path)
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    job = service.open_stage(workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=OWNER,
                             prompt="p", context_digest="ctx", deadline_at=later.isoformat().replace("+00:00", "Z"),
                             now=datetime.now(timezone.utc))
    stored = rows(path, "SELECT deadline_at FROM member_stage_jobs WHERE id=?", (job.id,))[0][0]
    assert stored == later.isoformat() and stored.endswith("+00:00")
    before = rows(path, "SELECT COUNT(*) FROM member_stage_jobs")
    for bad in ("not-a-time", "2026-10-04T12:00:00", "", None, 17, datetime(2026, 10, 4, 12, 0)):
        with pytest.raises(MemberJobConflict):
            service.open_stage(workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=OWNER,
                               prompt="p", context_digest="ctx", deadline_at=bad, now=datetime.now(timezone.utc))
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == before
    assert rows(path, "SELECT COUNT(*) FROM events WHERE event_type='member_stage_job.queued'") == [(1,)]