"""Focused storage/service cases for the member-local CLI connector (phase 1, corrected)."""
from __future__ import annotations

import base64
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from agent_platform.application.member_job_service import (FAILURE_HINTS, MemberJobService, canonical_digest,
                                                           failure_text)
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.member_jobs import MemberJobBounds, MemberJobConflict

WS = "ws-member-1"
ACTOR = "member-a"
NOW = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)


def build(tmp_path, version=12):
    path = tmp_path / "workspaces" / "ws.sqlite3"
    migration = connect(path)
    migrate_workspace(migration, version)
    migration.close()
    session = SQLiteSession(path, WS)
    store = SqliteMemberJobsStore(session)
    return path, session, store, MemberJobService(session, store)


def rows(path, sql, args=()):
    connection = connect(path)
    try:
        return [tuple(row) for row in connection.execute(sql, args)]
    finally:
        connection.close()


def events(path, job_id):
    return rows(path, "SELECT event_type FROM events WHERE aggregate_type='member_stage_job' "
                      "AND aggregate_id=? ORDER BY sequence", (job_id,))


def open_job(service, **overrides):
    kwargs = dict(
        workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=ACTOR,
        prompt="write the diff", context_digest="ctx-1",
        deadline_at=(NOW + timedelta(minutes=30)).isoformat(), now=NOW,
    )
    kwargs.update(overrides)
    return service.open_stage(**kwargs)


def claimed(service, **overrides):
    job = open_job(service, **overrides)
    return job, service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)


def good_payload(**overrides):
    payload = {"role": "coder", "text": "diff --git a/x b/x", "files": {"proposal.diff": "ZGlmZg=="}}
    payload.update(overrides)
    return payload


def test_migration_preserves_existing_rows_and_adds_the_table(tmp_path):
    path = tmp_path / "workspaces" / "ws.sqlite3"
    connection = connect(path)
    migrate_workspace(connection, 11)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "INSERT INTO events (id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,"
        "created_at,payload) VALUES('ev-old',?,'legacy','request','req-old','member-a','t0','{\"k\":1}')",
        (WS,),
    )
    connection.commit()
    migrate_workspace(connection, 12)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 12
    assert connection.execute("SELECT payload FROM events WHERE id='ev-old'").fetchone()[0] == '{"k":1}'
    names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "member_stage_jobs" in names
    connection.close()


def test_open_stage_is_bounded_and_queues_one_event(tmp_path):
    path, _, store, service = build(tmp_path)
    job = open_job(service)
    assert job.state == "queued" and job.lease_nonce is None
    assert events(path, job.id) == [("member_stage_job.queued",)]
    with pytest.raises(MemberJobBounds):
        open_job(service, prompt="x" * (64 * 1024 + 1))
    with pytest.raises(MemberJobConflict):
        open_job(service, prompt=123)
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs") == [(1,)]


def test_concurrent_claim_has_exactly_one_winner(tmp_path):
    _, _, _, service = build(tmp_path)
    open_job(service)
    results, barrier = [], threading.Barrier(2)

    def claim():
        barrier.wait()
        results.append(service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len([item for item in results if item is not None]) == 1


def test_claim_clamps_the_initial_lease_to_the_absolute_deadline(tmp_path):
    path, _, _, service = build(tmp_path)
    tight = open_job(service, request_id="req-tight", deadline_at=(NOW + timedelta(seconds=10)).isoformat())
    claim = service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    assert claim is not None and claim.id == tight.id
    leased_until = rows(path, "SELECT leased_until FROM member_stage_jobs WHERE id=?", (tight.id,))[0][0]
    assert leased_until == (NOW + timedelta(seconds=10)).isoformat()
    assert leased_until <= tight.deadline_at
    roomy = open_job(service, request_id="req-roomy")
    second = service.claim(workspace_id=WS, actor_id="member-b", now=NOW)
    assert second is None
    other = open_job(service, request_id="req-roomy", assignee_actor_id="member-b")
    claimed_roomy = service.claim(workspace_id=WS, actor_id="member-b", now=NOW)
    assert claimed_roomy is not None and claimed_roomy.id == other.id
    leased = rows(path, "SELECT leased_until FROM member_stage_jobs WHERE id=?", (other.id,))[0][0]
    assert leased == (NOW + timedelta(seconds=60)).isoformat() and leased <= other.deadline_at
    assert rows(path, "SELECT COUNT(*) FROM member_stage_jobs WHERE leased_until>deadline_at") == [(0,)]
    assert roomy.id != other.id

def test_cross_actor_and_cross_workspace_are_refused_with_zero_writes(tmp_path):
    path, _, store, service = build(tmp_path)
    job = open_job(service)
    before = rows(path, "SELECT state,lease_nonce,updated_at FROM member_stage_jobs WHERE id=?", (job.id,))
    assert service.claim(workspace_id=WS, actor_id="member-b", now=NOW) is None
    assert service.claim(workspace_id="ws-other", actor_id=ACTOR, now=NOW) is None
    for call in (
        lambda: service.status(job_id=job.id, workspace_id=WS, actor_id="member-b"),
        lambda: service.heartbeat(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="forged", now=NOW),
        lambda: service.request_cancel(job_id=job.id, workspace_id=WS, actor_id="member-b", now=NOW),
    ):
        with pytest.raises(MemberJobConflict):
            call()
    assert rows(path, "SELECT state,lease_nonce,updated_at FROM member_stage_jobs WHERE id=?", (job.id,)) == before
    assert events(path, job.id) == [("member_stage_job.queued",)]


def test_status_requires_the_live_nonce_and_metadata_is_safe(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    assert claim is not None
    with pytest.raises(MemberJobConflict):
        service.status(job_id=job.id, workspace_id=WS, actor_id=ACTOR)
    with pytest.raises(MemberJobConflict):
        service.status(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="wrong")
    state = service.status(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce)
    assert state["state"] == "claimed" and state["cancel_requested"] is False
    assert set(service.metadata(job_id=job.id, workspace_id=WS, actor_id=ACTOR)) == {
        "job_id", "state", "role", "request_id", "cancel_requested", "deadline_at", "updated_at"}
    assert events(path, job.id) == [("member_stage_job.queued",)]


def test_timestamps_are_real_utc_iso_values(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    later = NOW + timedelta(seconds=5)
    service.heartbeat(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce, now=later)
    created, updated = rows(path, "SELECT created_at,updated_at FROM member_stage_jobs WHERE id=?", (job.id,))[0]
    assert created == NOW.isoformat() and updated == later.isoformat()
    for value in (created, updated):
        assert datetime.fromisoformat(value).tzinfo is not None
        assert value not in {job.id, claim.lease_nonce, "ctx-1"}


def test_result_replay_is_idempotent_and_altered_payload_is_refused(tmp_path):
    path, _, store, service = build(tmp_path)
    job, claim = claimed(service)
    first = service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  context_digest="ctx-1", payload=good_payload(), now=NOW)
    assert first["replayed"] is False and first["state"] == "done"
    digest = rows(path, "SELECT result_digest FROM member_stage_jobs WHERE id=?", (job.id,))[0][0]
    replay = service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                   context_digest="ctx-1", payload=good_payload(), now=NOW + timedelta(hours=4))
    assert replay["replayed"] is True and replay["result_digest"] == digest
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.done",)]
    for payload, context, nonce in (
        (good_payload(text="tampered"), "ctx-1", claim.lease_nonce),
        (good_payload(), "ctx-2", claim.lease_nonce),
        (good_payload(), "ctx-1", "other"),
    ):
        with pytest.raises(MemberJobConflict):
            service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=nonce,
                                  context_digest=context, payload=payload, now=NOW)
    assert rows(path, "SELECT result_digest FROM member_stage_jobs WHERE id=?", (job.id,))[0][0] == digest
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.done",)]


def test_concurrent_identical_result_records_one_done_event(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    barrier = threading.Barrier(2)
    outcomes = []

    def submit():
        barrier.wait()
        try:
            outcomes.append(service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR,
                                                  nonce=claim.lease_nonce, context_digest="ctx-1",
                                                  payload=good_payload(), now=NOW))
        except MemberJobConflict as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert events(path, job.id).count(("member_stage_job.done",)) == 1
    assert len([item for item in outcomes if isinstance(item, dict)]) >= 1


def test_expired_claim_refuses_result_and_heartbeat_before_any_sweep(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    later = NOW + timedelta(minutes=5)
    with pytest.raises(MemberJobConflict):
        service.heartbeat(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce, now=later)
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                              context_digest="ctx-1", payload=good_payload(), now=later)
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs WHERE id=?", (job.id,)) == [("claimed", None)]
    assert service.quarantine_expired(now=later) == [job.id]
    assert rows(path, "SELECT state FROM member_stage_jobs WHERE id=?", (job.id,)) == [("quarantined",)]
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=later) is None


def test_queued_absolute_deadline_is_quarantined_without_any_claim(tmp_path):
    path, _, _, service = build(tmp_path)
    job = open_job(service, deadline_at=(NOW + timedelta(seconds=10)).isoformat())
    later = NOW + timedelta(minutes=1)
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=later) is None
    assert service.quarantine_expired(now=later) == [job.id]
    assert rows(path, "SELECT state,lease_nonce FROM member_stage_jobs WHERE id=?", (job.id,)) == [("quarantined", None)]


def test_restart_quarantines_every_outstanding_job(tmp_path):
    path, _, _, service = build(tmp_path)
    # Claim first, queue last: `claim_oldest` would otherwise take the queued row as `first`.
    first, _ = claimed(service)
    second, _ = claimed(service, request_id="req-2")
    service.request_cancel(job_id=second.id, workspace_id=WS, actor_id=ACTOR, now=NOW)
    queued = open_job(service, request_id="req-queued")
    assert len({first.id, second.id, queued.id}) == 3
    later = NOW + timedelta(seconds=1)
    assert sorted(service.quarantine_on_startup(now=later)) == sorted([queued.id, first.id, second.id])
    assert rows(path, "SELECT id,state FROM member_stage_jobs ORDER BY id") == sorted(
        [(queued.id, "quarantined"), (first.id, "quarantined"), (second.id, "quarantined")])
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=later) is None
    assert events(path, queued.id) == [("member_stage_job.queued",), ("member_stage_job.quarantined",)]


def test_restart_leaves_terminal_receipts_untouched(tmp_path):
    path, _, _, service = build(tmp_path)
    done, done_claim = claimed(service)
    service.submit_result(job_id=done.id, workspace_id=WS, actor_id=ACTOR, nonce=done_claim.lease_nonce,
                          context_digest="ctx-1", payload=good_payload(), now=NOW)
    cancelled = open_job(service, request_id="req-cancelled")
    service.request_cancel(job_id=cancelled.id, workspace_id=WS, actor_id=ACTOR, now=NOW)
    failed, failed_claim = claimed(service, request_id="req-failed")
    service.submit_failure(job_id=failed.id, workspace_id=WS, actor_id=ACTOR, nonce=failed_claim.lease_nonce,
                           context_digest="ctx-1", error={"code": "cli_exit", "message": "boom"}, now=NOW)
    before = rows(path, "SELECT id,state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                        "ORDER BY id")
    timeline = rows(path, "SELECT event_type FROM events ORDER BY sequence")
    assert service.quarantine_on_startup(now=NOW + timedelta(seconds=1)) == []
    assert rows(path, "SELECT id,state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                      "ORDER BY id") == before
    assert rows(path, "SELECT event_type FROM events ORDER BY sequence") == timeline
    assert sorted(row[1] for row in before) == ["cancelled", "done", "quarantined"]


def test_cancellation_requires_the_job_actor(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    before = rows(path, "SELECT state,updated_at FROM member_stage_jobs WHERE id=?", (job.id,))
    for actor, workspace in (("member-b", WS), (ACTOR, "ws-other")):
        with pytest.raises(MemberJobConflict):
            service.request_cancel(job_id=job.id, workspace_id=workspace, actor_id=actor, now=NOW)
    assert rows(path, "SELECT state,updated_at FROM member_stage_jobs WHERE id=?", (job.id,)) == before
    assert events(path, job.id) == [("member_stage_job.queued",)]


def test_queued_cancel_is_terminal_and_proven_unsent(tmp_path):
    path, _, _, service = build(tmp_path)
    job = open_job(service)
    outcome = service.request_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, now=NOW)
    assert outcome == {"state": "cancelled", "proven_unsent": True}
    assert rows(path, "SELECT state,lease_nonce,cancel_requested FROM member_stage_jobs WHERE id=?",
                (job.id,)) == [("cancelled", None, 1)]
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW) is None
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.cancelled",)]


def test_claimed_cancel_needs_the_worker_stop_ack_and_fences_late_results(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    assert service.request_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, now=NOW) == {
        "state": "cancelling", "proven_unsent": False}
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                              context_digest="ctx-1", payload=good_payload(), now=NOW)
    with pytest.raises(MemberJobConflict):
        service.confirm_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="wrong", now=NOW)
    assert rows(path, "SELECT state FROM member_stage_jobs WHERE id=?", (job.id,)) == [("cancelling",)]
    assert service.confirm_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR,
                                  nonce=claim.lease_nonce, now=NOW) == {"state": "cancelled", "replayed": False}
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs WHERE id=?", (job.id,)) == [("cancelled", None)]
    acknowledged = rows(path, "SELECT state,updated_at FROM member_stage_jobs WHERE id=?", (job.id,))
    assert service.confirm_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  now=NOW + timedelta(hours=1)) == {"state": "cancelled", "replayed": True}
    assert rows(path, "SELECT state,updated_at FROM member_stage_jobs WHERE id=?", (job.id,)) == acknowledged
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.cancel_requested",),
                                    ("member_stage_job.cancelled",)]


def test_failed_receipt_quarantines_once_and_never_becomes_done(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    raw = {"code": "cli_exit", "message": "boom"}
    first = service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                   context_digest="ctx-1", error=raw, now=NOW)
    assert first["state"] == "quarantined" and first["replayed"] is False
    assert first["code"] == "cli_exit" and first["hint"] == FAILURE_HINTS["cli_exit"]
    stored = rows(path, "SELECT state,result_digest,result_payload,last_error FROM member_stage_jobs WHERE id=?",
                  (job.id,))[0]
    assert stored[0] == "quarantined" and stored[1] == first["result_digest"]
    assert stored[3] == failure_text("cli_exit")
    assert json.loads(stored[2]) == {"outcome": "failed", "code": "cli_exit",
                                     "hint": FAILURE_HINTS["cli_exit"]}
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.quarantined",)]
    before = rows(path, "SELECT state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                        "WHERE id=?", (job.id,))
    replay = service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                    context_digest="ctx-1", error=dict(raw), now=NOW + timedelta(hours=4))
    assert replay["replayed"] is True and replay["result_digest"] == first["result_digest"]
    assert rows(path, "SELECT state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                      "WHERE id=?", (job.id,)) == before
    for error, context, nonce in (
        ({"code": "cli_timeout", "message": "boom"}, "ctx-1", claim.lease_nonce),
        ({"code": "cli_exit", "message": "boom "}, "ctx-1", claim.lease_nonce),
        ({"code": "cli_exit"}, "ctx-1", claim.lease_nonce),
        ({"code": "cli_exit", "message": "boom"}, "ctx-2", claim.lease_nonce),
        ({"code": "cli_exit", "message": "boom"}, "ctx-1", "other"),
    ):
        with pytest.raises(MemberJobConflict):
            service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=nonce,
                                   context_digest=context, error=error, now=NOW)
    assert rows(path, "SELECT state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                      "WHERE id=?", (job.id,)) == before
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.quarantined",)]
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW) is None


def test_the_worker_message_is_hashed_for_fencing_and_never_persisted(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    secret = "api_key=fixture-secret-value-12345"
    raw = {"code": "cli_exit", "message": f"Traceback\n  File \"C:/member/run.py\"\n  {secret}"}
    receipt = service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                     context_digest="ctx-1", error=raw, now=NOW)
    assert receipt["hint"] == FAILURE_HINTS["cli_exit"]
    dump = json.dumps({"rows": rows(path, "SELECT * FROM member_stage_jobs"),
                       "events": rows(path, "SELECT * FROM events"), "receipt": receipt})
    assert secret not in dump and "Traceback" not in dump and "C:/member/run.py" not in dump
    # The digest still fences the exact raw receipt: identical replays, a different message conflicts.
    assert service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  context_digest="ctx-1", error=dict(raw), now=NOW)["replayed"] is True
    before = rows(path, "SELECT state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                        "WHERE id=?", (job.id,))
    with pytest.raises(MemberJobConflict):
        service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                               context_digest="ctx-1",
                               error={"code": "cli_exit", "message": f"{raw['message']}!"}, now=NOW)
    assert rows(path, "SELECT state,result_digest,result_payload,last_error,updated_at FROM member_stage_jobs "
                      "WHERE id=?", (job.id,)) == before


def test_failed_receipt_requires_a_live_claim_and_a_documented_code(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    later = NOW + timedelta(minutes=5)
    with pytest.raises(MemberJobConflict):
        service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                               context_digest="ctx-1", error={"code": "cli_exit", "message": "late"},
                               now=later)
    for error in ("not an object", ["no"], {"code": "cli_exit", "message": "boom", "cmd": "run"},
                  {"code": "CLI EXIT"}, {"message": "no code"}, {"code": "cli_killed"},
                  {"code": "cli_exit\n"}, {"code": ""}, {"code": "cli_exit", "message": 7},
                  {"code": "cli_exit", "message": "x" * 513}):
        with pytest.raises(MemberJobConflict):
            service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                   context_digest="ctx-1", error=error, now=NOW)
    assert rows(path, "SELECT state,result_digest,last_error FROM member_stage_jobs WHERE id=?",
                (job.id,)) == [("claimed", None, None)]
    assert events(path, job.id) == [("member_stage_job.queued",)]


def test_failed_receipt_while_cancelling_quarantines_instead_of_acking(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    service.request_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, now=NOW)
    outcome = service.submit_failure(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                     context_digest="ctx-1",
                                     error={"code": "worker_error", "message": "stopped"}, now=NOW)
    assert outcome["state"] == "quarantined" and outcome["replayed"] is False
    assert rows(path, "SELECT state,cancel_requested FROM member_stage_jobs WHERE id=?", (job.id,)) == [("quarantined", 1)]
    assert events(path, job.id) == [("member_stage_job.queued",), ("member_stage_job.cancel_requested",),
                                    ("member_stage_job.quarantined",)]


def test_credential_material_in_a_result_never_reaches_the_row(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    key = "-----BEGIN RSA PRIVATE KEY-----"
    for payload in (good_payload(text=f"here it is {key}"),
                    good_payload(files={"proposal.py": base64.b64encode(f"key = '{key}'".encode()).decode()}),
                    good_payload(files={"proposal.py": base64.b64encode(b"api_key=fixture-secret-value-12345").decode()}),
                    good_payload(files={"proposal.py": "not base64 at all"})):
        with pytest.raises(MemberJobConflict):
            service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  context_digest="ctx-1", payload=payload, now=NOW)
    assert rows(path, "SELECT state,result_digest,result_payload FROM member_stage_jobs WHERE id=?",
                (job.id,)) == [("claimed", None, None)]
    assert events(path, job.id) == [("member_stage_job.queued",)]
    done = service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                 context_digest="ctx-1", payload=good_payload(), now=NOW)
    assert done["state"] == "done" and done["replayed"] is False
    stored = rows(path, "SELECT state,result_payload FROM member_stage_jobs WHERE id=?", (job.id,))[0]
    assert stored[0] == "done" and json.loads(stored[1]) == good_payload()


def test_unsafe_file_names_and_shapes_are_refused(tmp_path):
    path, _, _, service = build(tmp_path)
    job, claim = claimed(service)
    bad_files = ["C:/secret.py", "../x.py", "a\\b.py", "", "a//b.py", "/abs.py", "bad\x00.py", "x" * 200 + ".py"]
    for name in bad_files:
        with pytest.raises((MemberJobConflict, MemberJobBounds)):
            service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  context_digest="ctx-1", payload={"role": "coder", "text": "t",
                                                                  "files": {name: "ZGlmZg=="}}, now=NOW)
    for payload in ({"role": "coder", "text": "t", "files": {"ok.py": 5}},
                    {"role": "coder", "text": 7},
                    ["not", "a", "dict"],
                    {"role": "checker", "text": "t"}):
        with pytest.raises((MemberJobConflict, MemberJobBounds)):
            service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                                  context_digest="ctx-1", payload=payload, now=NOW)
    oversized = {"role": "coder", "text": "x" * (256 * 1024 + 1)}
    with pytest.raises(MemberJobBounds):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                              context_digest="ctx-1", payload=oversized, now=NOW)
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs WHERE id=?", (job.id,)) == [("claimed", None)]
    assert events(path, job.id) == [("member_stage_job.queued",)]


def test_injected_event_failure_rolls_the_job_write_back(tmp_path, monkeypatch):
    path, _, store, service = build(tmp_path)
    job, claim = claimed(service)

    def boom(*args, **kwargs):
        raise RuntimeError("event store unavailable")

    monkeypatch.setattr(store, "append_event", boom)
    with pytest.raises(RuntimeError):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claim.lease_nonce,
                              context_digest="ctx-1", payload=good_payload(), now=NOW)
    assert rows(path, "SELECT state,result_digest FROM member_stage_jobs WHERE id=?", (job.id,)) == [("claimed", None)]
    assert events(path, job.id) == [("member_stage_job.queued",)]
    monkeypatch.undo()
    assert canonical_digest({"a": 1}) == canonical_digest({"a": 1})