"""Focused storage/service cases for the member-local CLI connector (phase 1)."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from agent_platform.application.member_job_service import MemberJobService, canonical_digest
from agent_platform.infrastructure.persistence.member_jobs import SqliteMemberJobsStore
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.ports.member_jobs import MemberJobBounds, MemberJobConflict

WS = "ws-member-1"
ACTOR = "member-a"
NOW = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)


def _connect(path):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _session(path):
    @contextmanager
    def factory():
        connection = _connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    return factory


def build(tmp_path, version=12):
    path = tmp_path / "workspace.sqlite3"
    connection = _connect(path)
    migrate_workspace(connection, version)
    connection.close()
    store = SqliteMemberJobsStore(_session(path))
    return path, store, MemberJobService(store)


def open_job(service, **overrides):
    kwargs = dict(
        workspace_id=WS, request_id="req-1", role="coder", assignee_actor_id=ACTOR,
        prompt="write the diff", context_digest="ctx-1",
        deadline_at=(NOW + timedelta(minutes=30)).isoformat(), now=NOW,
    )
    kwargs.update(overrides)
    return service.open_stage(**kwargs)


def test_migration_preserves_existing_rows_and_adds_the_table(tmp_path):
    path = tmp_path / "workspace.sqlite3"
    connection = _connect(path)
    migrate_workspace(connection, 11)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "INSERT INTO events (id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,"
        "created_at,payload) VALUES('ev-old',?,'legacy','request','req-old','member-a','t0','{\"k\":1}')",
        (WS,),
    )
    connection.execute("COMMIT")
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 11
    migrate_workspace(connection, 12)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 12
    assert connection.execute("SELECT payload FROM events WHERE id='ev-old'").fetchone()[0] == '{"k":1}'
    names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "member_stage_jobs" in names
    connection.close()


def test_open_stage_is_bounded_and_queues_one_event(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    assert job.state == "queued" and job.lease_nonce is None
    assert store.count_events(job.id) == 1
    stored = store.get(job.id)
    assert stored.prompt == "write the diff" and stored.actor_id == ACTOR
    with pytest.raises(MemberJobBounds):
        open_job(service, prompt="x" * (64 * 1024 + 1))
    assert store.get(job.id).state == "queued"


def test_concurrent_claim_has_exactly_one_winner(tmp_path):
    _, store, service = build(tmp_path)
    open_job(service)
    results, barrier = [], threading.Barrier(2)

    def claim():
        barrier.wait()
        results.append(service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len([item for item in results if item is not None]) == 1
    assert len([item for item in results if item is None]) == 1


def test_cross_actor_and_cross_workspace_are_refused_with_zero_writes(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    before = json.dumps(dict(store.get(job.id).__dict__), sort_keys=True)
    assert service.claim(workspace_id=WS, actor_id="member-b", now=NOW) is None
    assert service.claim(workspace_id="ws-other", actor_id=ACTOR, now=NOW) is None
    with pytest.raises(MemberJobConflict):
        service.status(job_id=job.id, workspace_id=WS, actor_id="member-b")
    with pytest.raises(MemberJobConflict):
        service.heartbeat(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="forged", now=NOW)
    assert json.dumps(dict(store.get(job.id).__dict__), sort_keys=True) == before
    assert store.count_events(job.id) == 1


def test_status_is_a_pure_read(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    claimed = service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    events = store.count_events(job.id)
    snapshot = json.dumps(dict(store.get(job.id).__dict__), sort_keys=True)
    state = service.status(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claimed.lease_nonce)
    assert state["state"] == "claimed" and state["cancel_requested"] is False
    assert json.dumps(dict(store.get(job.id).__dict__), sort_keys=True) == snapshot
    assert store.count_events(job.id) == events


def test_result_replay_is_idempotent_and_changed_payload_is_refused(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    claimed = service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    payload = {"role": "coder", "text": "diff --git a/x b/x", "files": {"proposal.diff": "ZGlmZg=="}}
    first = service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR,
                                  nonce=claimed.lease_nonce, context_digest="ctx-1", payload=payload, now=NOW)
    assert first["replayed"] is False and first["state"] == "done"
    events = store.count_events(job.id)
    digest = store.get(job.id).result_digest
    replay = service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR,
                                   nonce=claimed.lease_nonce, context_digest="ctx-1", payload=payload, now=NOW)
    assert replay["replayed"] is True
    assert store.count_events(job.id) == events
    assert store.get(job.id).result_digest == digest
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claimed.lease_nonce,
                              context_digest="ctx-1", payload={**payload, "text": "tampered"}, now=NOW)
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claimed.lease_nonce,
                              context_digest="ctx-2", payload=payload, now=NOW)
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="other",
                              context_digest="ctx-1", payload=payload, now=NOW)
    assert store.count_events(job.id) == events
    assert store.get(job.id).result_digest == digest


def test_expiry_and_restart_quarantine_without_reclaim(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    later = NOW + timedelta(minutes=5)
    assert service.quarantine_expired(now=later) == [job.id]
    assert store.get(job.id).state == "quarantined"
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=later) is None

    second = open_job(service, request_id="req-2")
    service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    assert service.quarantine_on_startup() == [second.id]
    assert store.get(second.id).state == "quarantined"
    assert service.claim(workspace_id=WS, actor_id=ACTOR, now=later) is None


def test_cancel_needs_worker_stop_ack_and_late_results_are_fenced(tmp_path):
    _, store, service = build(tmp_path)
    job = open_job(service)
    claimed = service.claim(workspace_id=WS, actor_id=ACTOR, now=NOW)
    assert service.request_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, now=NOW)["state"] == "cancelling"
    with pytest.raises(MemberJobConflict):
        service.submit_result(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce=claimed.lease_nonce,
                              context_digest="ctx-1", payload={"role": "coder", "text": "late"}, now=NOW)
    with pytest.raises(MemberJobConflict):
        service.confirm_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR, nonce="wrong", now=NOW)
    assert store.get(job.id).state == "cancelling"
    assert service.confirm_cancel(job_id=job.id, workspace_id=WS, actor_id=ACTOR,
                                  nonce=claimed.lease_nonce, now=NOW)["state"] == "cancelled"
    assert store.get(job.id).result_digest is None
    assert canonical_digest({"a": 1}) == canonical_digest({"a": 1})