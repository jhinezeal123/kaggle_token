"""N2 CORE: the bounded automatic delta queue and the logs-aware binding lifecycle.

Every case runs against a real temporary SQLite workspace file with the real
queue and real stores. There is no memory substitute, no provider call, no
credential and no workspace-wide log scan: the producer is exercised through the
same contract the lane will call later.
"""

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from agent_platform.application.notion_logs import NotionLogService
from agent_platform.infrastructure.persistence.notion_logs import SQLiteNotionLogStore
from agent_platform.infrastructure.persistence.notion_mirror import SQLiteNotionMirrorStore
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.schema import migrate_workspace
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion_logs import MAX_DELTA_CANDIDATES, DeltaQueueResult


NOW = "2026-10-03T00:00:00.000000+00:00"
PAST = "2000-01-01T00:00:00.000000+00:00"
WS = "ws_n2"
DS = "ds_n2"
PARENT = "11111111-1111-1111-1111-111111111111"
PARENT_2 = "99999999-9999-9999-9999-999999999999"
LOG_JOB = "notion.logs.sync"
MIRROR_JOB_KINDS = ("notion.collection.initialize", "notion.runs.sync")


def _page(index):
    return f"{index:08d}-2222-3333-4444-555555555555"


class NoTransport:
    """Any touch of the transport is a failure: this path must never call out."""

    calls = 0

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        def boom(*args, **kwargs):
            type(self).calls += 1
            raise AssertionError(f"transport.{name} must not be used by the queue producer")
        return boom


@dataclass
class Fixture:
    path: Path
    ws: str
    session: SQLiteSession
    jobs: JobQueue
    store: SQLiteNotionLogStore
    mirror: SQLiteNotionMirrorStore
    service: NotionLogService
    transport: NoTransport


def _fixture(tmp_path, *, ws=WS, name="ws", run="run_a", runs=None, enabled=True,
             collection_state="READY", data_source=DS, page_mapped=True, create_state="ACK",
             remote_page=True):
    """One real workspace file with one bound, initialized Notion mirror."""
    run_ids = tuple(runs) if runs is not None else (run,)
    path = tmp_path / name / "workspaces" / f"{ws}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    experiment = "exp_" + hashlib.sha256(ws.encode()).hexdigest()[:32]
    with closing(connect(path)) as db:
        db.execute("PRAGMA synchronous = OFF")
        migrate_workspace(db)
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload)"
                   " VALUES(?,?,?,?,?,?)",
                   (experiment, ws, "READY", NOW, 1, json.dumps({"id": experiment})))
        for index, run_id in enumerate(run_ids):
            db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,"
                       "request_key,payload) VALUES(?,?,?,?,?,?,?,?)",
                       (run_id, ws, experiment, "SUCCEEDED", NOW, 1, None,
                        json.dumps({"id": run_id, "status": "SUCCEEDED"})))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,"
                   "collection_state,data_source_id) VALUES(1,?,1,?,?,?)",
                   (1 if enabled else 0, PARENT, collection_state, data_source))
        if page_mapped:
            for index, run_id in enumerate(run_ids):
                db.execute("INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,"
                           "create_marker,create_state,desired_version,desired_hash,desired_snapshot,"
                           "acknowledged_version,acknowledged_hash,state,updated_at)"
                           " VALUES(1,?,?,?,?,1,?,?,1,?,'SYNCED',?)",
                           (run_id, _page(index) if remote_page else None,
                            f"ailab:run:{ws}:{run_id}", create_state, "a" * 64, json.dumps({}),
                            "a" * 64, NOW))
    session = SQLiteSession(path, ws)
    jobs = JobQueue(session)
    store = SQLiteNotionLogStore(session, jobs)
    mirror = SQLiteNotionMirrorStore(session, jobs)
    transport = NoTransport()
    service = NotionLogService(ws, store, transport, None)
    return Fixture(path, ws, session, jobs, store, mirror, service, transport)


def _reopen(fixture):
    """A brand-new session/store/service over the same file: a coordinator restart."""
    session = SQLiteSession(fixture.path, fixture.ws)
    jobs = JobQueue(session)
    store = SQLiteNotionLogStore(session, jobs)
    mirror = SQLiteNotionMirrorStore(session, jobs)
    return Fixture(fixture.path, fixture.ws, session, jobs, store, mirror,
                   NotionLogService(fixture.ws, store, fixture.transport, None), fixture.transport)


def _bulk(path, write):
    """Seed fixture rows in one transaction on a fixture-only connection."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            result = write(connection)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    return result


def _logs(fixture, *runs, count=1):
    """Append retained local log rows; these are the raw source of truth."""
    def write(db):
        for run_id in runs:
            start = db.execute("SELECT COALESCE(MAX(sequence),0) FROM run_logs WHERE run_id=?",
                               (run_id,)).fetchone()[0]
            db.executemany("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                           [(run_id, start + index + 1, NOW, "INFO", f"line {start + index + 1}")
                            for index in range(count)])

    _bulk(fixture.path, write)


def _log_row(fixture, run="run_a", binding_version=1):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT * FROM notion_log_syncs WHERE binding_version=? AND local_run_id=?",
                          (binding_version, run)).fetchone()


def _log_row_tuple(fixture, run="run_a", binding_version=1):
    row = _log_row(fixture, run, binding_version)
    return None if row is None else tuple(row)


def _job_rows(fixture):
    with closing(connect(fixture.path)) as db:
        return [tuple(row) for row in db.execute(
            "SELECT id,kind,state,attempts,payload,last_error FROM jobs ORDER BY id")]


def _kind_count(fixture, kind=LOG_JOB):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT COUNT(*) FROM jobs WHERE kind=?", (kind,)).fetchone()[0]


def _lease_state(fixture, job_id):
    """The queue's own record of one intent: its state and its lease, or nothing."""
    with closing(connect(fixture.path)) as db:
        row = db.execute("SELECT state,leased_until FROM jobs WHERE id=?", (job_id,)).fetchone()
    return None if row is None else (row["state"], row["leased_until"])


def _seed_log_row(fixture, run="run_a", **columns):
    """Seed one durable log row for a run that is already page-mapped."""
    binding_version = columns.pop("binding_version", 1)
    values = {
        "binding_version": binding_version, "local_run_id": run, "remote_page_id": None,
        "toggle_block_id": None, "toggle_marker": f"ailab:logs:{fixture.ws}:{run}:v{binding_version}",
        "toggle_phase": "READY", "acknowledged_through": 0, "pending_first_sequence": None,
        "pending_last_sequence": None, "pending_sha256": None, "pending_marker": None,
        "pending_payload": None, "pending_phase": None, "job_id": None, "recovery_reason": None,
        "state": "SYNCED", "error_category": None, "required_action": None, "updated_at": NOW,
    }
    values.update(columns)
    with closing(connect(fixture.path)) as db:
        db.execute("INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,"
                   "toggle_block_id,toggle_marker,toggle_phase,acknowledged_through,pending_first_sequence,"
                   "pending_last_sequence,pending_sha256,pending_marker,pending_payload,pending_phase,"
                   "job_id,recovery_reason,state,error_category,required_action,updated_at)"
                   " VALUES(:binding_version,:local_run_id,:remote_page_id,:toggle_block_id,:toggle_marker,"
                   ":toggle_phase,:acknowledged_through,:pending_first_sequence,:pending_last_sequence,"
                   ":pending_sha256,:pending_marker,"
                   "CASE WHEN :pending_payload IS NULL THEN NULL ELSE json(:pending_payload) END,"
                   ":pending_phase,:job_id,:recovery_reason,:state,:error_category,:required_action,"
                   ":updated_at)", values)


def _mutate(fixture, statement, parameters=()):
    with closing(connect(fixture.path)) as db:
        db.execute(statement, parameters)


def _snapshot(fixture):
    """Every durable row this feature owns, for a byte-exact comparison."""
    with closing(connect(fixture.path)) as db:
        log_rows = [tuple(row) for row in db.execute("SELECT * FROM notion_log_syncs ORDER BY 1,2")]
        jobs = [tuple(row) for row in db.execute("SELECT * FROM jobs ORDER BY id")]
        binding = db.execute("SELECT enabled,binding_version,collection_state,data_source_id"
                             " FROM notion_mirror WHERE singleton=1").fetchone()
        return log_rows, jobs, tuple(binding) if binding else None


# ---- the producer is bounded, idempotent and inert ---------------------------

def test_the_producer_does_nothing_without_an_eligible_binding(tmp_path):
    for name, fixture in (
        ("unbound", _fixture(tmp_path, name="unbound")),
        ("disabled", _fixture(tmp_path, name="disabled", enabled=False)),
        ("uninitialized", _fixture(tmp_path, name="uninitialized", collection_state="CONFIGURED",
                                   data_source=None)),
        ("no-data-source", _fixture(tmp_path, name="no-data-source", data_source=None)),
    ):
        if name == "unbound":
            _mutate(fixture, "DELETE FROM notion_mirror")
        _logs(fixture)
        result = fixture.service.queue_changed_logs()
        assert result == DeltaQueueResult(), name
        assert fixture.store.ready_delta_run_ids() == (), name
        assert _kind_count(fixture) == 0, name
        assert _log_row_tuple(fixture) is None, name
    assert NoTransport.calls == 0


def test_a_run_without_a_current_acked_page_mapping_is_never_queued(tmp_path):
    fixtures = {
        "unmapped": _fixture(tmp_path, name="unmapped", page_mapped=False),
        "prepared": _fixture(tmp_path, name="prepared", create_state="PREPARED"),
        "uncertain": _fixture(tmp_path, name="uncertain", create_state="UNCERTAIN"),
        "no-page": _fixture(tmp_path, name="no-page", remote_page=False),
    }
    for name, fixture in fixtures.items():
        _logs(fixture)
        result = fixture.service.queue_changed_logs()
        assert result.queued_count == 0, name
        assert fixture.store.ready_delta_run_ids() == (), name
        assert _kind_count(fixture) == 0, name
    assert NoTransport.calls == 0


def test_an_acked_run_without_a_new_delta_is_never_queued(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=5)
    _seed_log_row(fixture, acknowledged_through=5, toggle_phase="READY", state="SYNCED")
    before = _snapshot(fixture)
    assert fixture.store.ready_delta_run_ids() == ()
    result = fixture.service.queue_changed_logs()
    assert result == DeltaQueueResult()
    assert _snapshot(fixture) == before
    assert _kind_count(fixture) == 0


def test_a_run_with_retained_logs_and_no_acknowledged_cursor_is_queued_once(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=3)
    result = fixture.service.queue_changed_logs()
    assert result.candidates == ("run_a",) and result.queued == ("run_a",)
    assert result.coalesced == () and result.queued_count == 1
    assert _kind_count(fixture) == 1
    row = _log_row(fixture)
    assert row["state"] == "PENDING" and row["acknowledged_through"] == 0
    assert row["toggle_phase"] == "PREPARED"
    assert NoTransport.calls == 0


def test_the_producer_is_bounded_to_the_limit_and_coalesces_instead_of_duplicating(tmp_path):
    runs = tuple(f"run_{index:02d}" for index in range(12))
    fixture = _fixture(tmp_path, runs=runs)
    _logs(fixture, *runs)

    first = fixture.service.queue_changed_logs()
    assert first.queued_count == MAX_DELTA_CANDIDATES
    assert len(first.candidates) == MAX_DELTA_CANDIDATES
    assert _kind_count(fixture) == MAX_DELTA_CANDIDATES

    second = fixture.service.queue_changed_logs()
    assert len(second.candidates) <= MAX_DELTA_CANDIDATES
    assert second.queued_count == 12 - MAX_DELTA_CANDIDATES
    assert second.coalesced_count == len(second.candidates) - second.queued_count
    assert _kind_count(fixture) == 12

    third = fixture.service.queue_changed_logs()
    assert third.queued_count == 0 and third.coalesced_count == len(third.candidates)
    assert _kind_count(fixture) == 12
    assert len(fixture.store.ready_delta_run_ids(limit=MAX_DELTA_CANDIDATES)) == MAX_DELTA_CANDIDATES


@pytest.mark.parametrize("limit", [0, -1, 1 + MAX_DELTA_CANDIDATES, "5", None, True])
def test_the_pass_limit_is_bounded_and_validated(tmp_path, limit):
    fixture = _fixture(tmp_path)
    _logs(fixture)
    with pytest.raises(ValueError):
        fixture.service.queue_changed_logs(limit=limit)
    with pytest.raises(ValueError):
        fixture.store.ready_delta_run_ids(limit=limit)
    assert _kind_count(fixture) == 0


@pytest.mark.parametrize("columns", [
    {"state": "WAITING_USER", "toggle_phase": "WAITING_USER", "required_action": "inspect the page"},
    {"state": "ERROR", "toggle_phase": "ERROR", "error_category": "NOTION_LOGS_INTERNAL"},
    {"state": "PENDING", "toggle_phase": "SEND_INTENT"},
    {"state": "PENDING", "toggle_phase": "UNCERTAIN"},
    {"state": "SYNCED", "toggle_phase": "WAITING_USER"},
    {"state": "SYNCED", "toggle_phase": "ERROR"},
    {"state": "SYNCED", "pending_phase": "PREPARED", "pending_first_sequence": 1,
     "pending_last_sequence": 1, "pending_sha256": "b" * 64, "pending_marker": "m",
     "pending_payload": json.dumps({"records": [{"sequence": 1, "text": "line 1"}]})},
    {"state": "SYNCED", "pending_phase": "SEND_INTENT", "pending_sha256": "b" * 64},
    {"state": "SYNCED", "pending_phase": "UNCERTAIN", "pending_sha256": "b" * 64},
])
def test_parked_ambiguous_or_unconfirmed_rows_are_never_auto_queued(tmp_path, columns):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    _seed_log_row(fixture, **columns)
    before = _snapshot(fixture)
    assert fixture.store.ready_delta_run_ids() == ()
    result = fixture.service.queue_changed_logs()
    assert result == DeltaQueueResult()
    assert _snapshot(fixture) == before
    assert _kind_count(fixture) == 0
    assert NoTransport.calls == 0


@pytest.mark.parametrize("state", ["PENDING", "RUNNING"])
@pytest.mark.parametrize("shape", ["missing", "failed", "done"])
def test_a_settled_or_absent_intent_is_never_auto_queued(tmp_path, state, shape):
    """A queued-looking row is only coalesced while its job row is pending or running."""
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    if shape == "missing":
        job_id = "job_absent"
    else:
        enqueued = fixture.jobs.enqueue(LOG_JOB, {"binding_version": 1, "run_id": "run_a"})
        claimed = fixture.jobs.dequeue(kind=LOG_JOB)
        assert claimed.id == enqueued.id
        if shape == "failed":
            fixture.jobs.fail(claimed, "NOTION_LOGS_INTERNAL", retry=False)
        else:
            fixture.jobs.ack(claimed)
        job_id = claimed.id
    _seed_log_row(fixture, state=state, job_id=job_id)
    before = _snapshot(fixture)
    assert fixture.store.ready_delta_run_ids() == ()
    assert fixture.service.queue_changed_logs() == DeltaQueueResult()
    assert _snapshot(fixture) == before
    assert _kind_count(fixture) == (0 if shape == "missing" else 1)


def test_an_expired_running_intent_is_coalesced_and_left_exactly_as_it_was(tmp_path):
    """An expired lease is not live — it is unsettled, and the queue still re-claims it."""
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    _, job_id = fixture.store.queue_sync(run_id="run_a")
    claimed = fixture.jobs.dequeue(kind=LOG_JOB)
    assert claimed.id == job_id and claimed.lease_token
    _mutate(fixture, "UPDATE jobs SET leased_until=? WHERE id=?", (PAST, job_id))
    assert _lease_state(fixture, job_id) == ("running", PAST)
    before = _snapshot(fixture)
    result = fixture.service.queue_changed_logs()
    assert result.queued == () and result.coalesced == ("run_a",)
    assert _kind_count(fixture) == 1
    # The producer neither revives nor cleans the expired claim: byte-for-byte.
    assert _lease_state(fixture, job_id) == ("running", PAST)
    assert _snapshot(fixture) == before
    assert NoTransport.calls == 0


def test_a_pending_intent_without_a_lease_is_coalesced(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    _, job_id = fixture.store.queue_sync(run_id="run_a")
    assert _lease_state(fixture, job_id) == ("pending", None)
    before = _snapshot(fixture)
    result = fixture.service.queue_changed_logs()
    assert result.queued == () and result.coalesced == ("run_a",)
    assert _kind_count(fixture) == 1
    assert _lease_state(fixture, job_id) == ("pending", None)
    assert _snapshot(fixture) == before


@pytest.mark.parametrize("state", ["PENDING", "RUNNING"])
def test_a_live_job_is_coalesced_and_never_duplicated(tmp_path, state):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    _, job_id = fixture.store.queue_sync(run_id="run_a")
    if state == "RUNNING":
        assert fixture.jobs.dequeue(kind=LOG_JOB) is not None
    before = _snapshot(fixture)
    result = fixture.service.queue_changed_logs()
    assert result.queued_count == 0 and result.coalesced == ("run_a",)
    assert _kind_count(fixture) == 1
    assert _snapshot(fixture) == before
    assert job_id


def test_a_synced_row_with_new_logs_queues_exactly_one_job(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=3)
    _seed_log_row(fixture, acknowledged_through=3, state="SYNCED", toggle_phase="READY")
    assert fixture.store.ready_delta_run_ids() == ()
    _logs(fixture, "run_a")
    result = fixture.service.queue_changed_logs()
    assert result.queued == ("run_a",) and _kind_count(fixture) == 1
    assert _log_row(fixture)["acknowledged_through"] == 3


def test_a_restart_with_a_live_job_adds_no_job(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    assert fixture.service.queue_changed_logs().queued_count == 1
    restarted = _reopen(fixture)
    result = restarted.service.queue_changed_logs()
    assert result.queued_count == 0 and result.coalesced == ("run_a",)
    assert _kind_count(fixture) == 1


def test_an_older_binding_revision_is_never_auto_queued_and_keeps_its_proof(tmp_path):
    fixture = _fixture(tmp_path, runs=("run_a", "run_b"))
    _logs(fixture, "run_a", "run_b")
    _seed_log_row(fixture, run="run_a", acknowledged_through=0, state="WAITING_USER",
                  toggle_phase="UNCERTAIN", pending_phase="UNCERTAIN", pending_sha256="c" * 64)
    # The workspace is rebound to v2 with a fresh ACKed mapping for run_b only.
    _mutate(fixture, "INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,"
                     "create_marker,create_state,desired_version,desired_hash,desired_snapshot,"
                     "acknowledged_version,acknowledged_hash,state,updated_at)"
                     " VALUES(2,'run_b',?,'ailab:run:v2','ACK',1,?,?,1,?,'SYNCED',?)",
            (_page(9), "a" * 64, json.dumps({}), "a" * 64, NOW))
    _mutate(fixture, "UPDATE notion_mirror SET binding_version=2")
    old_row = _log_row_tuple(fixture, run="run_a", binding_version=1)
    assert fixture.store.ready_delta_run_ids() == ("run_b",)
    result = fixture.service.queue_changed_logs()
    assert result.queued == ("run_b",) and result.queued_count == 1
    assert _log_row_tuple(fixture, run="run_a", binding_version=1) == old_row
    assert _log_row_tuple(fixture, run="run_b", binding_version=1) is None
    assert _kind_count(fixture) == 1


def test_an_explicit_owner_request_is_still_allowed_for_a_parked_row(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    _seed_log_row(fixture, state="WAITING_USER", toggle_phase="UNCERTAIN", acknowledged_through=0,
                  pending_phase="UNCERTAIN", pending_first_sequence=1, pending_last_sequence=1,
                  pending_sha256="d" * 64, pending_marker="m",
                  pending_payload=json.dumps({"parts": [{"text": "line 1"}]}))
    assert fixture.service.queue_changed_logs() == DeltaQueueResult()
    assert _kind_count(fixture) == 0
    before = _log_row(fixture)
    fixture.service.request_sync(run_id="run_a")
    after = _log_row(fixture)
    assert _kind_count(fixture) == 1
    assert after["state"] == "PENDING"
    # The explicit path queues a new attempt; it never erases the pinned proof.
    for column in ("pending_phase", "pending_sha256", "pending_marker", "pending_first_sequence",
                   "pending_last_sequence", "toggle_phase"):
        assert after[column] == before[column], column


def test_two_workspace_files_are_isolated(tmp_path):
    first = _fixture(tmp_path, ws="ws_n2_a", name="a", run="run_a")
    second = _fixture(tmp_path, ws="ws_n2_b", name="b", run="run_b")
    _logs(first, "run_a")
    _logs(second, "run_b")
    result = first.service.queue_changed_logs()
    assert result.queued == ("run_a",)
    assert _kind_count(second) == 0
    assert _log_row_tuple(second, run="run_b") is None
    assert second.service.queue_changed_logs().queued == ("run_b",)
    assert _kind_count(second) == 1
    assert _kind_count(first) == 1


# ---- the logs-aware binding lifecycle ---------------------------------------

def test_configure_cancels_a_pending_log_job_and_keeps_every_pin_byte_exact(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    fixture.store.queue_sync(run_id="run_a")
    row_before = _log_row_tuple(fixture)
    fixture.mirror.configure(PARENT_2)
    with closing(connect(fixture.path)) as db:
        job = db.execute("SELECT state,last_error,lease_token,leased_until FROM jobs"
                         " WHERE kind=? ORDER BY id", (LOG_JOB,)).fetchone()
        binding = db.execute("SELECT binding_version,collection_state,data_source_id"
                             " FROM notion_mirror WHERE singleton=1").fetchone()
    assert job["state"] == "failed" and job["last_error"] == "Notion binding revision changed"
    assert job["lease_token"] is None and job["leased_until"] is None
    assert tuple(binding) == (2, "CONFIGURED", None)
    assert _log_row_tuple(fixture) == row_before
    assert NoTransport.calls == 0


@pytest.mark.parametrize("expired", [False, True])
def test_configure_refuses_while_a_log_job_is_running_and_changes_nothing(tmp_path, expired):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    fixture.store.queue_sync(run_id="run_a")
    assert fixture.jobs.dequeue(kind=LOG_JOB) is not None
    if expired:
        _mutate(fixture, "UPDATE jobs SET leased_until=? WHERE kind=?", (PAST, LOG_JOB))
    before = _snapshot(fixture)
    with pytest.raises(ConflictError):
        fixture.mirror.configure(PARENT_2)
    assert _snapshot(fixture) == before
    assert NoTransport.calls == 0


@pytest.mark.parametrize("settle", ["ack", "fail"])
def test_configure_is_allowed_once_the_log_job_has_settled(tmp_path, settle):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    fixture.store.queue_sync(run_id="run_a")
    job = fixture.jobs.dequeue(kind=LOG_JOB)
    row_before = _log_row_tuple(fixture)
    if settle == "ack":
        fixture.jobs.ack(job)
    else:
        fixture.jobs.fail(job, "NOTION_LOGS_INTERNAL", retry=False)
    fixture.mirror.configure(PARENT_2)
    with closing(connect(fixture.path)) as db:
        version = db.execute("SELECT binding_version FROM notion_mirror WHERE singleton=1").fetchone()[0]
    assert version == 2
    assert _log_row_tuple(fixture) == row_before


def test_a_worker_whose_claim_was_superseded_makes_no_call_and_no_write(tmp_path):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    fixture.store.queue_sync(run_id="run_a")
    job = fixture.jobs.dequeue(kind=LOG_JOB)
    assert job.payload["binding_version"] == 1
    # The lease expires and the queue retires the intent at its attempt limit;
    # only then may the binding change.
    _mutate(fixture, "UPDATE jobs SET leased_until=?,attempts=? WHERE id=?",
            (PAST, fixture.jobs.max_attempts, job.id))
    assert fixture.jobs.dequeue(kind=LOG_JOB) is None
    fixture.mirror.configure(PARENT_2)
    row_before = _log_row_tuple(fixture)
    jobs_before = _job_rows(fixture)
    outcome = fixture.service.process_job(job)
    assert outcome.retry is False and not outcome.category
    assert NoTransport.calls == 0
    assert _job_rows(fixture) == jobs_before
    assert _log_row_tuple(fixture) == row_before


@pytest.mark.parametrize("kind", (LOG_JOB,) + MIRROR_JOB_KINDS)
def test_every_notion_job_kind_shares_one_binding_lifecycle(tmp_path, kind):
    fixture = _fixture(tmp_path)
    _logs(fixture, "run_a", count=2)
    pending = fixture.jobs.enqueue(kind, {"binding_version": 1, "run_id": "run_a"})
    fixture.mirror.configure(PARENT_2)
    with closing(connect(fixture.path)) as db:
        state = db.execute("SELECT state,last_error FROM jobs WHERE id=?", (pending.id,)).fetchone()
        version = db.execute("SELECT binding_version FROM notion_mirror WHERE singleton=1").fetchone()[0]
    assert (state["state"], state["last_error"]) == ("failed", "Notion binding revision changed")
    assert version == 2

    running = fixture.jobs.enqueue(kind, {"binding_version": 2, "run_id": "run_a"})
    claimed = fixture.jobs.dequeue(kind=kind)
    assert claimed is not None and claimed.id == running.id
    before = _snapshot(fixture)
    with pytest.raises(ConflictError):
        fixture.mirror.configure(PARENT)
    assert _snapshot(fixture) == before
    assert NoTransport.calls == 0
