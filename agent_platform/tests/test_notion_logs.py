"""Focused acceptance tests for the durable, redacted Notion log delta mirror.

Everything here uses real temporary SQLite files and a local fake transport. No
Notion endpoint, token or page is contacted, and no raw log row is rewritten.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from agent_platform.application import notion_logs as log_app
from agent_platform.application.notion_logs import NotionLogService
from agent_platform.infrastructure.notion_transport import NotionHttpTransport, _parent_identifier
from agent_platform.infrastructure.persistence.notion_logs import SQLiteNotionLogStore
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.infrastructure.persistence.schema import WORKSPACE_VERSION, migrate_workspace
from agent_platform.infrastructure.persistence.workbench import WorkbenchStore
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion import NotionTransportError
from agent_platform.ports.notion_logs import (
    RemoteBlock, RemoteBlockPage, RemoteLogPart, RemoteRunPageRef, log_part_caption, log_toggle_marker,
)


WS = "ws_" + "1" * 32
RUN = "run_" + "2" * 32
EXP = "exp_" + "3" * 32
PARENT = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
PAGE = "4ed281b5-5ea0-8196-b28e-f480fc93c926"
DS = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
NOW = "2026-10-04T00:00:00.000000+00:00"
TOKEN = "sk-live-abcdefghijklmnopqrstuvwxyz012345"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _workspace_digest(path):
    """Digest of the raw log rows plus run execution state, to prove immutability."""
    with closing(connect(path)) as db:
        logs = db.execute("SELECT run_id,sequence,level,text FROM run_logs ORDER BY run_id,sequence").fetchall()
        runs = db.execute("SELECT id,status,version,payload FROM runs ORDER BY id").fetchall()
    digest = hashlib.sha256()
    for row in logs:
        digest.update(json.dumps(tuple(row), ensure_ascii=False, sort_keys=True).encode("utf-8"))
    for row in runs:
        digest.update(json.dumps(tuple(row), ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


class FakeNotion:
    """Local remote-state fixture; every authoritative intent stays in SQLite."""

    def __init__(self, run_id=RUN, marker=None, page=PAGE, data_source=DS):
        self.run_id, self.page, self.data_source = run_id, page, data_source
        self.marker = marker or f"ailab:run:{WS}:{run_id}"
        self.calls = []
        self.pages = {page: {"values": {"AI Lab Run ID": run_id, "AI Lab Create Marker": self.marker}}}
        self.blocks = {}
        self.page_children = []
        self.serial = 0
        self.append_behavior = None
        self.toggle_behavior = None
        self.read_behavior = None
        self.list_behavior = None
        self.page_has_more = False
        # Optional callbacks: hooks[i] runs after the (i+1)-th recorded call, so a
        # test can mutate durable state while an attempt is in flight.
        self.hooks = []

    def _new_id(self, prefix):
        self.serial += 1
        return f"{prefix}-{self.serial}"

    def _tick(self, name, *details):
        self.calls.append((name,) + details)
        if self.hooks:
            hook = self.hooks.pop(0)
            if hook is not None:
                hook()

    def assert_job_active(self):
        return None

    def get_page_ref(self, page_id):
        self._tick("get_page_ref", page_id)
        if self.read_behavior == "forbidden":
            raise NotionTransportError("NOTION_FORBIDDEN")
        if self.read_behavior == "not_found":
            raise NotionTransportError("NOTION_NOT_FOUND")
        if self.read_behavior == "timeout":
            raise NotionTransportError("NOTION_TIMEOUT", retryable=True)
        row = self.pages.get(page_id)
        if row is None:
            raise NotionTransportError("NOTION_NOT_FOUND")
        return RemoteRunPageRef(page_id, "https://www.notion.so/x", self.data_source, dict(row["values"]))

    def get_block(self, block_id):
        self._tick("get_block", block_id)
        if block_id not in self.blocks:
            raise NotionTransportError("NOTION_NOT_FOUND")
        return self._remote(block_id)

    def list_child_blocks(self, block_id):
        self._tick("list_child_blocks", block_id)
        behavior, self.list_behavior = self.list_behavior, None
        if behavior == "timeout":
            raise NotionTransportError("NOTION_TIMEOUT", retryable=True)
        children = self.blocks[block_id]["children"] if block_id in self.blocks else self.page_children
        return RemoteBlockPage(tuple(self._remote(item) for item in children), self.page_has_more)

    def create_logs_toggle(self, parent_block_id, marker):
        self._tick("create_logs_toggle", parent_block_id)
        behavior, self.toggle_behavior = self.toggle_behavior, None
        if behavior == "forbidden":
            raise NotionTransportError("NOTION_FORBIDDEN")
        if behavior == "timeout_before_commit":
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        block_id = self._new_id("toggle")
        self.blocks[block_id] = {"type": "toggle", "text": marker, "caption": "", "language": None,
                                 "parent": parent_block_id, "trashed": False, "children": []}
        self.page_children.append(block_id)
        if behavior == "timeout_after_commit":
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        return self._remote(block_id)

    def append_log_parts(self, parent_block_id, marker, parts):
        self._tick("append_log_parts", parent_block_id, tuple(part.part_index for part in parts))
        behavior, self.append_behavior = self.append_behavior, None
        if behavior == "bad_request":
            raise NotionTransportError("NOTION_BAD_REQUEST")
        if behavior == "rate_limited":
            raise NotionTransportError("NOTION_RATE_LIMITED", retryable=True, retry_after_seconds=7)
        if behavior == "timeout_before_commit":
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        selected = parts[:-1] if behavior == "partial_commit" else parts
        created = []
        for part in selected:
            block_id = self._new_id("code")
            self.blocks[block_id] = {
                "type": "code", "language": part.language,
                "text": "[forged]" if behavior == "corrupt_text" else part.text,
                "caption": log_part_caption(marker, part.part_index, part.part_count),
                "parent": parent_block_id, "trashed": False, "children": [],
            }
            self.blocks[parent_block_id]["children"].append(block_id)
            created.append(block_id)
        if behavior in {"timeout_after_commit", "partial_commit"}:
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        if behavior == "service_unavailable":
            raise NotionTransportError("NOTION_SERVICE_UNAVAILABLE", retryable=True, outcome_unknown=True)
        if behavior == "missing_ids":
            # A 2xx that omits one created block ID is not proof of a complete write.
            return tuple(self._remote(item) for item in created[:-1]) if len(created) > 1 else ()
        if behavior == "vanish_after_commit":
            raise RuntimeError("simulated worker death after the request was applied")
        return tuple(self._remote(item) for item in created)

    def _remote(self, block_id):
        row = self.blocks[block_id]
        parent = row["parent"]
        return RemoteBlock(
            block_id=block_id, block_type=row["type"], text=row["text"], caption=row["caption"],
            language=row["language"], has_children=bool(row["children"]), in_trash=row["trashed"],
            parent_type="page_id" if parent == self.page else "block_id", parent_id=parent,
        )

    def kinds(self):
        return [call[0] for call in self.calls]

    def toggle_ids(self):
        return [block_id for block_id, row in self.blocks.items() if row["type"] == "toggle"]

    def batch_blocks(self, marker):
        return [self.blocks[item] for item in self.blocks
                if self.blocks[item]["caption"].startswith(f"{marker} | part ")]


@dataclass
class Fixture:
    path: Path
    ws: str
    run: str
    session: SQLiteSession
    jobs: JobQueue
    store: SQLiteNotionLogStore
    workbench: WorkbenchStore
    transport: FakeNotion
    service: NotionLogService


def _fixture(tmp_path, *, ws=WS, run=RUN, enabled=True, collection_state="READY", page_mapped=True,
             data_source=DS, name="ws"):
    path = tmp_path / f"{name}" / "workspaces" / f"{ws}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    experiment = "exp_" + hashlib.sha256(ws.encode()).hexdigest()[:32]
    with closing(connect(path)) as db:
        db.execute("PRAGMA synchronous = OFF")
        migrate_workspace(db)
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
                   (experiment, ws, "READY", NOW, 1, json.dumps({"id": experiment})))
        db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   (run, ws, experiment, "SUCCEEDED", NOW, 1, None, json.dumps({"id": run, "status": "SUCCEEDED"})))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                   "data_source_id) VALUES(1,?,1,?,?,?)",
                   (1 if enabled else 0, PARENT, collection_state, data_source))
        if page_mapped:
            db.execute("INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                       "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                       "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,'ACK',1,?,?,1,?,'SYNCED',?)",
                       (run, PAGE, f"ailab:run:{ws}:{run}", "a" * 64, json.dumps({}), "a" * 64, NOW))
    session = SQLiteSession(path, ws)
    jobs = JobQueue(session)
    store = SQLiteNotionLogStore(session, jobs)
    workbench = WorkbenchStore(session)
    transport = FakeNotion(run_id=run, marker=f"ailab:run:{ws}:{run}")
    service = NotionLogService(ws, store, transport, workbench)
    return Fixture(path, ws, run, session, jobs, store, workbench, transport, service)


def _reopen(fixture):
    """A brand-new session/store/service over the same file: a coordinator restart."""
    session = SQLiteSession(fixture.path, fixture.ws)
    jobs = JobQueue(session)
    store = SQLiteNotionLogStore(session, jobs)
    workbench = WorkbenchStore(session)
    service = NotionLogService(fixture.ws, store, fixture.transport, workbench)
    return Fixture(fixture.path, fixture.ws, fixture.run, session, jobs, store, workbench, fixture.transport, service)


def _bulk(path, write):
    """Seed fixture rows in one transaction on a fixture-only connection.

    The application's own connections keep `synchronous=FULL`; this local seeding
    connection exists only so a 12k-row fixture does not cost 12k separate fsyncs.
    """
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


def _logs(fixture, *texts, level="INFO"):
    def write(db):
        start = db.execute("SELECT COALESCE(MAX(sequence),0) FROM run_logs WHERE run_id=?",
                           (fixture.run,)).fetchone()[0]
        db.executemany("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                       [(fixture.run, start + index + 1, NOW, level, text) for index, text in enumerate(texts)])
        return start + len(texts)

    return _bulk(fixture.path, write)


def _apply_retention(fixture, keep=10000):
    """Reproduce the released retention rule: rows older than the window are gone."""

    def write(db):
        last = db.execute("SELECT MAX(sequence) FROM run_logs WHERE run_id=?", (fixture.run,)).fetchone()[0]
        db.execute("DELETE FROM run_logs WHERE run_id=? AND sequence<=?", (fixture.run, max(0, last - keep)))

    _bulk(fixture.path, write)


def _generation(fixture, generation="gen-1", cursor="c1"):
    with closing(connect(fixture.path)) as db:
        db.execute("INSERT INTO run_log_ingestion(run_id,source_generation,source_cursor,updated_at)"
                   " VALUES(?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET source_generation=excluded.source_generation,"
                   "source_cursor=excluded.source_cursor,updated_at=excluded.updated_at",
                   (fixture.run, generation, cursor, NOW))


def _row(fixture):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT * FROM notion_log_syncs WHERE binding_version=1 AND local_run_id=?",
                          (fixture.run,)).fetchone()


def _queue(fixture, run=None):
    return fixture.service.request_sync(run_id=run or fixture.run)


def _run_job(fixture, run=None):
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert job is not None, "expected one durable log-sync job"
    assert run is None or job.payload["run_id"] == run
    outcome = fixture.service.process_job(job)
    try:
        if outcome.retry:
            fixture.jobs.fail(job, outcome.category or "NOTION_RETRYABLE", retry=True,
                              retry_after_seconds=outcome.retry_after_seconds)
        elif outcome.category:
            fixture.jobs.fail(job, outcome.category, retry=False)
        else:
            fixture.jobs.ack(job)
    except ConflictError:
        # The released lane logs and drops a settlement failure the same way: the
        # durable state stays available for recovery.
        pass
    return job, outcome


def _make_runnable(fixture, job_id):
    """Clear a retry backoff the way the lane's own schedule eventually would."""
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE jobs SET state='pending',available_at=?,attempts=0 WHERE id=?",
                   ("2000-01-01T00:00:00.000000+00:00", job_id))


def _sync_once(fixture):
    """Queue and run exactly one log-sync job attempt."""
    _queue(fixture)
    return _run_job(fixture)


# --------------------------------------------------------------------------
# 1. additive workspace migration, restart durability, released source shape
# --------------------------------------------------------------------------

def test_workspace_v9_to_v10_migration_is_additive_and_survives_restart(tmp_path):
    path = tmp_path / "workspace-v9.sqlite3"
    run_payload = {"id": "run_before_v10", "status": "SUCCEEDED", "version": 4}
    with closing(connect(path)) as db:
        migrate_workspace(db, target_version=9)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert db.execute("SELECT name FROM sqlite_master WHERE name='notion_log_syncs'").fetchone() is None
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
                   (EXP, WS, "READY", NOW, 1, json.dumps({"id": EXP})))
        db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   ("run_before_v10", WS, EXP, "SUCCEEDED", NOW, 4, None, json.dumps(run_payload)))
        db.execute("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                   ("run_before_v10", 1, NOW, "INFO", "retained raw line"))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,collection_state) "
                   "VALUES(1,1,1,'READY')")
        db.execute("INSERT INTO jobs(id,kind,payload,state,attempts,available_at,last_error) VALUES(?,?,?,?,?,?,?)",
                   ("job_before_v10", "inspect", json.dumps({"run_id": "run_before_v10"}), "pending", 1, NOW, "keep"))
        migrate_workspace(db, target_version=10)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert db.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 0
        assert json.loads(db.execute("SELECT payload FROM runs WHERE id='run_before_v10'").fetchone()[0]) == run_payload
        assert db.execute("SELECT text FROM run_logs WHERE run_id='run_before_v10'").fetchone()[0] == "retained raw line"
        assert tuple(db.execute("SELECT enabled,binding_version,collection_state FROM notion_mirror").fetchone()) == (1, 1, "READY")
        assert tuple(db.execute("SELECT state,attempts,last_error FROM jobs WHERE id='job_before_v10'").fetchone()) == ("pending", 1, "keep")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # The released 10 -> 11 step is additive too: two empty notes tables and
        # not one byte of the rows above is rewritten by it.
        migrate_workspace(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == WORKSPACE_VERSION == 11
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_note_revisions").fetchone()[0] == 0
        assert json.loads(db.execute("SELECT payload FROM runs WHERE id='run_before_v10'").fetchone()[0]) == run_payload
        assert tuple(db.execute("SELECT state,attempts,last_error FROM jobs WHERE id='job_before_v10'").fetchone()) == ("pending", 1, "keep")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        migrate_workspace(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == WORKSPACE_VERSION
    # A restart opens the same file and finds the advanced, unchanged schema.
    with closing(connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == WORKSPACE_VERSION
        assert db.execute("SELECT COUNT(*) FROM notion_log_syncs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_pinned_batch_and_cursor_survive_a_restart_and_only_new_rows_are_appended(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "epoch 1 loss 2.0", "epoch 1 loss 1.5")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert fixture.store.begin(job.id, 1, job.lease_token, fixture.run) is not None
    delta = fixture.workbench.logs(fixture.run, after=0, limit=50)
    payload, marker, digest, first, last = fixture.service._build_batch(
        fixture.store.get(fixture.run), delta, "gen-1")
    assert first == 1 and last == 2
    assert fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first,
                                   last_sequence=last, digest=digest, marker=marker, payload=payload) is True
    fixture.jobs.fail(job, "simulated worker death before any send", retry=False)

    # Restart: the pinned redacted batch and its hash are still there, unsent.
    fixture = _reopen(fixture)
    record = fixture.store.get(fixture.run)
    assert record.pending_phase == "PREPARED" and record.pending_sha256 == digest
    assert record.pending_payload == payload and record.acknowledged_through == 0
    assert fixture.transport.calls == []

    # The continuation appends the same pinned batch once, then only new rows.
    _make_runnable(fixture, _queue(fixture)["job_id"])
    _, outcome = _run_job(fixture)
    assert not outcome.category and not outcome.retry
    assert len(fixture.transport.toggle_ids()) == 1
    first_batch = fixture.transport.batch_blocks(marker)
    assert len(first_batch) == 1 and "epoch 1 loss 1.5" in first_batch[0]["text"]
    assert fixture.store.get(fixture.run).acknowledged_through == 2

    _logs(fixture, "epoch 2 loss 1.0")
    calls_before = len(fixture.transport.calls)
    _sync_once(fixture)
    appends = [call for call in fixture.transport.calls[calls_before:] if call[0] == "append_log_parts"]
    assert len(appends) == 1, "the second sync must append exactly one new batch"
    record = fixture.store.get(fixture.run)
    assert record.acknowledged_through == 3
    assert record.pending_payload is None and record.state == "SYNCED"
    batches = [row for row in fixture.transport.blocks.values() if row["caption"].startswith("ailab:logs:")]
    assert len(batches) == 2, "sequence 1..2 was not re-sent"


# --------------------------------------------------------------------------
# 2. toggle identity, delta-once, caps and cached reads
# --------------------------------------------------------------------------

def test_first_sync_creates_one_collapsed_toggle_and_appends_parts_with_api_caps(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"epoch {index} loss {index / 10}" for index in range(1, 13)])
    _queue(fixture)
    job, outcome = _run_job(fixture)
    assert not outcome.category and not outcome.retry

    toggle = log_toggle_marker(fixture.ws, fixture.run, 1)
    assert fixture.transport.kinds() == [
        "get_page_ref", "list_child_blocks", "create_logs_toggle", "get_block",
        "append_log_parts", "get_block",
    ]
    assert len(fixture.transport.toggle_ids()) == 1
    toggle_id = fixture.transport.toggle_ids()[0]
    created = fixture.transport.blocks[toggle_id]
    assert created["type"] == "toggle" and created["text"] == toggle
    assert created["parent"] == PAGE, "the toggle must be a child of the mapped run page"

    parts = [row for row in fixture.transport.blocks.values() if row["type"] == "code"]
    assert 1 <= len(parts) <= log_app.MAX_PARTS
    assert len(parts) <= 100, "documented 100-child request bound"
    marker = None
    for row in parts:
        assert row["language"] == log_app.LOG_LANGUAGE
        assert row["caption"].startswith(f"{toggle}:")
        marker = row["caption"].split(" | part ")[0]
        assert row["caption"].split(" | part ")[1].split("/")[1] == str(len(parts))
        assert log_app._notion_len(row["text"]) <= log_app.PART_CHAR_LIMIT
        assert row["parent"] == toggle_id and row["trashed"] is False
    body = json.dumps({"children": [{"code": {"rich_text": [{"text": {"content": row["text"]}}]}} for row in parts]})
    assert len(body.encode("utf-8")) < 500_000, "documented 500 KB payload bound"
    assert marker is not None and marker.startswith(f"{toggle}:")
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 12
    assert record.pending_payload is None and record.pending_marker is None
    assert job.id and record.toggle_block_id == toggle_id and record.toggle_phase == "READY"
    assert record.error_category is None and record.required_action is None


def test_cached_status_and_empty_delta_make_no_call_and_no_external_write(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "first line")
    _sync_once(fixture)
    assert fixture.store.get(fixture.run).acknowledged_through == 1

    # Cached status: SQLite only, and it never constructs a call or a write.
    calls = len(fixture.transport.calls)
    before = _row(fixture)
    for _ in range(3):
        status = fixture.service.status(fixture.run)
    assert status["state"] == "SYNCED" and status["acknowledged_through"] == 1
    assert status["retained_to"] == 1 and status["local_newer"] is False
    assert len(fixture.transport.calls) == calls
    assert tuple(before) == tuple(_row(fixture))

    # An empty delta settles without a single provider call.
    _sync_once(fixture)
    assert len(fixture.transport.calls) == calls
    assert _row(fixture)["pending_payload"] is None
    assert len(fixture.transport.toggle_ids()) == 1

    # New rows append only the new sequences.
    _logs(fixture, "second line", "third line")
    _sync_once(fixture)
    appended = [call for call in fixture.transport.calls[calls:] if call[0] == "append_log_parts"]
    assert [call[2] for call in appended] == [(0,)]
    record = fixture.store.get(fixture.run)
    assert record.acknowledged_through == 3
    texts = "".join(row["text"] for row in fixture.transport.blocks.values() if row["type"] == "code")
    assert texts.count("first line") == 1 and texts.count("second line") == 1


def test_retention_gap_is_an_explicit_bounded_warning_and_the_cursor_advances_only_for_acked_rows(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"line {index}" for index in range(1, 12001)])
    _apply_retention(fixture, keep=10000)
    retained_from = min(row["sequence"] for row in fixture.workbench.logs(fixture.run, limit=1)["items"]) \
        if fixture.workbench.logs(fixture.run, limit=1)["items"] else 0
    assert fixture.workbench.logs(fixture.run, after=0, limit=1)["gap"] is True

    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.acknowledged_through >= retained_from
    texts = [row["text"] for row in fixture.transport.blocks.values() if row["type"] == "code"]
    assert texts and texts[0].startswith("GAP: local log sequences ")
    assert "not claimed complete" in texts[0]
    assert "line 11999" not in "".join(texts), "the dropped range is never fabricated"
    assert record.state in {"SYNCED", "PENDING"}, "a bounded continuation keeps advancing the tail"
    delta = fixture.workbench.logs(fixture.run, after=record.acknowledged_through, limit=50)
    assert all(item["sequence"] > record.acknowledged_through for item in delta["items"])


def test_a_bounded_four_thousand_character_record_is_split_without_loss(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    long_line = "x" * 3999 + "|end"
    _logs(fixture, long_line)
    _sync_once(fixture)
    assert fixture.store.get(fixture.run).acknowledged_through == 1
    joined = "".join(row["text"] for row in fixture.transport.blocks.values() if row["type"] == "code")
    assert "|end" in joined and joined.count("x") == 3999
    parts = [row for row in fixture.transport.blocks.values() if row["type"] == "code"]
    assert len(parts) == 3
    assert all(log_app._notion_len(row["text"]) <= log_app.PART_CHAR_LIMIT for row in parts)


# --------------------------------------------------------------------------
# 3. crash, restart and ambiguous-write handling
# --------------------------------------------------------------------------

def test_a_committed_append_followed_by_worker_death_reconciles_without_a_second_append(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    fixture.transport.append_behavior = "vanish_after_commit"
    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_LOGS_INTERNAL"
    record = fixture.store.get(fixture.run)
    assert record.pending_phase == "SEND_INTENT", "the append intent survives the dead worker"
    assert record.acknowledged_through == 0
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1

    # Restart: the exact batch is proven present by a bounded positive readback.
    fixture = _reopen(fixture)
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 2
    assert record.pending_payload is None
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1, "the restart must never issue a second append"


def test_service_unavailable_after_commit_is_read_back_and_acked_without_resending(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    fixture.transport.append_behavior = "service_unavailable"
    _queue(fixture)
    _, outcome = _run_job(fixture)
    record = fixture.store.get(fixture.run)
    assert not outcome.category
    assert record.state == "SYNCED" and record.acknowledged_through == 2
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1
    assert fixture.transport.kinds().count("list_child_blocks") == 2, "one scan for the toggle, one readback"
    assert fixture.transport.kinds().count("append_log_parts") == 1


def test_an_ambiguous_append_without_positive_proof_parks_and_never_resends(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.append_behavior = "timeout_before_commit"
    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_LOG_BATCH_UNRESOLVED"
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"
    assert record.error_category == "NOTION_LOG_BATCH_UNRESOLVED"
    assert record.required_action == log_app.ACTION_APPEND_UNRESOLVED
    assert record.pending_sha256 is not None and record.acknowledged_through == 0

    # A fresh attempt re-reads, finds absence, and still refuses to resend: absence
    # inside a bounded read is not proof that the earlier write did not land.
    fixture = _reopen(fixture)
    _sync_once(fixture)
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"


def test_an_unreadable_success_response_is_not_an_ack_but_a_later_readback_can_confirm(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "m" * 2500)
    fixture.transport.append_behavior = "missing_ids"
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"
    assert record.error_category == "NOTION_LOG_BATCH_UNREADABLE"
    assert record.required_action == log_app.ACTION_TOGGLE_UNVERIFIED
    assert record.acknowledged_through == 0

    # The blocks really are there and intact, so the bounded positive readback acks
    # them without ever issuing a second append.
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 1
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 1


def test_partial_or_forged_remote_batches_park_instead_of_acking_or_resending(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "y" * 4000)
    fixture.transport.append_behavior = "partial_commit"
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"
    assert record.error_category in {"NOTION_LOG_BATCH_PARTIAL", "NOTION_LOG_BATCH_MISMATCH"}
    assert record.acknowledged_through == 0
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 1

    other = _fixture(tmp_path, run="run_" + "9" * 32, ws="ws_" + "8" * 32, name="other")
    _generation(other)
    _logs(other, "z" * 2500)
    other.transport.append_behavior = "corrupt_text"
    _sync_once(other)
    record = other.store.get(other.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"
    assert record.error_category == "NOTION_LOG_BATCH_MISMATCH"
    assert record.acknowledged_through == 0
    assert len([call for call in other.transport.calls if call[0] == "append_log_parts"]) == 1


def test_an_ambiguous_toggle_create_is_adopted_only_on_positive_evidence(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.toggle_behavior = "timeout_after_commit"
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED", "the created toggle was adopted from the bounded readback"
    assert len(fixture.transport.toggle_ids()) == 1
    assert record.toggle_block_id == fixture.transport.toggle_ids()[0]

    other = _fixture(tmp_path, run="run_" + "7" * 32, ws="ws_" + "6" * 32, name="other")
    _generation(other)
    _logs(other, "line one")
    other.transport.toggle_behavior = "timeout_before_commit"
    _sync_once(other)
    record = other.store.get(other.run)
    assert record.state == "WAITING_USER" and record.toggle_phase == "UNCERTAIN"
    assert record.error_category == "NOTION_LOG_TOGGLE_UNRESOLVED"
    assert record.required_action == log_app.ACTION_TOGGLE_UNRESOLVED
    assert record.pending_payload is not None, "the pinned redacted batch is kept for recovery"
    _sync_once(other)
    record = other.store.get(other.run)
    assert record.state == "WAITING_USER" and record.error_category == "NOTION_LOG_TOGGLE_UNRESOLVED"
    assert len([call for call in other.transport.calls if call[0] == "create_logs_toggle"]) == 1


def test_duplicate_wrong_type_and_over_budget_toggles_park_waiting_user(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    marker = log_toggle_marker(fixture.ws, fixture.run, 1)
    fixture.transport.blocks["toggle-a"] = {"type": "toggle", "text": marker, "caption": "", "language": None,
                                            "parent": PAGE, "trashed": False, "children": []}
    fixture.transport.blocks["toggle-b"] = {"type": "toggle", "text": marker, "caption": "", "language": None,
                                            "parent": PAGE, "trashed": False, "children": []}
    fixture.transport.page_children = ["toggle-a", "toggle-b"]
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.error_category == "NOTION_LOG_DUPLICATE_TOGGLE"
    assert record.required_action == log_app.ACTION_DUPLICATE_TOGGLE
    assert "append_log_parts" not in fixture.transport.kinds()

    wrong = _fixture(tmp_path, run="run_" + "5" * 32, ws="ws_" + "4" * 32, name="wrong-type")
    _generation(wrong)
    _logs(wrong, "line one")
    wrong_marker = log_toggle_marker(wrong.ws, wrong.run, 1)
    wrong.transport.blocks["code-a"] = {"type": "code", "text": wrong_marker, "caption": "", "language": "plain text",
                                        "parent": PAGE, "trashed": False, "children": []}
    wrong.transport.page_children = ["code-a"]
    _sync_once(wrong)
    record = wrong.store.get(wrong.run)
    assert record.state == "WAITING_USER" and record.error_category == "NOTION_LOG_TOGGLE_TYPE_MISMATCH"
    assert wrong.transport.toggle_ids() == []

    bounded = _fixture(tmp_path, run="run_" + "3" * 32, ws="ws_" + "2" * 32, name="bounded")
    _generation(bounded)
    _logs(bounded, "line one")
    bounded.transport.page_has_more = True
    _sync_once(bounded)
    record = bounded.store.get(bounded.run)
    assert record.state == "WAITING_USER" and record.error_category == "NOTION_LOG_SCAN_INCOMPLETE"
    assert record.required_action == log_app.ACTION_SCAN_INCOMPLETE
    assert bounded.transport.toggle_ids() == []


def test_forbidden_and_missing_targets_park_with_static_required_actions(tmp_path):
    for behavior, category in (("forbidden", "NOTION_FORBIDDEN"), ("not_found", "NOTION_NOT_FOUND")):
        fixture = _fixture(tmp_path, run=f"run_{behavior[-1] * 32}", ws=f"ws_{behavior[-1] * 32}", name=behavior)
        _generation(fixture)
        _logs(fixture, "line one")
        fixture.transport.read_behavior = behavior
        _sync_once(fixture)
        record = fixture.store.get(fixture.run)
        assert record.state == "WAITING_USER" and record.error_category == category
        assert record.required_action in {log_app.ACTION_FORBIDDEN, log_app.ACTION_NOT_FOUND}
        assert "append_log_parts" not in fixture.transport.kinds()
        assert record.acknowledged_through == 0


def test_a_definite_rate_limit_clears_the_intent_and_a_definite_reject_parks_with_an_action(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _sync_once(fixture)  # create the toggle and settle the first batch
    _logs(fixture, "line two")
    fixture.transport.append_behavior = "rate_limited"
    job, outcome = _sync_once(fixture)
    assert outcome.retry is True and outcome.retry_after_seconds == 7
    assert outcome.category == "NOTION_RATE_LIMITED"
    record = fixture.store.get(fixture.run)
    assert record.pending_phase == "PREPARED", "a proven-unsent write may be retried later"
    assert record.state == "PENDING" and record.acknowledged_through == 1

    fixture.transport.append_behavior = "bad_request"
    _make_runnable(fixture, job.id)
    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_BAD_REQUEST" and outcome.retry is False
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "PREPARED"
    assert record.error_category == "NOTION_BAD_REQUEST"
    assert record.required_action == log_app.ACTION_PAYLOAD_REJECTED
    assert record.acknowledged_through == 1


def test_the_bounded_call_budget_defers_without_an_external_write(tmp_path, monkeypatch):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _sync_once(fixture)
    _logs(fixture, "line two")
    monkeypatch.setattr(log_app, "MAX_LOG_CALLS", 2)
    calls = len(fixture.transport.calls)
    _, outcome = _sync_once(fixture)
    assert outcome.retry is True and outcome.category == "NOTION_LOG_CALL_BUDGET"
    assert "append_log_parts" not in [call[0] for call in fixture.transport.calls[calls:]]
    record = fixture.store.get(fixture.run)
    assert record.state == "PENDING" and record.pending_phase == "PREPARED"
    assert record.acknowledged_through == 1


def test_a_revoked_binding_or_a_stale_claim_makes_no_call_and_no_write(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _sync_once(fixture)
    _logs(fixture, "line two")
    _queue(fixture)
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE notion_mirror SET enabled=0 WHERE singleton=1")
    calls, before = len(fixture.transport.calls), tuple(_row(fixture))
    _, outcome = _run_job(fixture)
    assert not outcome.category and not outcome.retry
    assert len(fixture.transport.calls) == calls
    assert tuple(_row(fixture)) == before

    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE notion_mirror SET enabled=1 WHERE singleton=1")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    with closing(connect(fixture.path)) as db:  # another worker reclaimed the lease
        db.execute("UPDATE jobs SET lease_token='someone-else' WHERE id=?", (job.id,))
    calls, before = len(fixture.transport.calls), tuple(_row(fixture))
    outcome = fixture.service.process_job(job)
    assert not outcome.category and not outcome.retry
    assert len(fixture.transport.calls) == calls
    assert tuple(_row(fixture)) == before


def test_the_job_lease_is_renewed_before_the_external_append(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _sync_once(fixture)
    _logs(fixture, "line two")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    soon = datetime.now(timezone.utc) + timedelta(seconds=5)
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE jobs SET leased_until=? WHERE id=?",
                   (soon.isoformat(timespec="microseconds"), job.id))
        before = db.execute("SELECT leased_until FROM jobs WHERE id=?", (job.id,)).fetchone()[0]
    fixture.service.process_job(job)
    with closing(connect(fixture.path)) as db:
        after = db.execute("SELECT leased_until FROM jobs WHERE id=?", (job.id,)).fetchone()[0]
    assert datetime.fromisoformat(after) > datetime.fromisoformat(before)
    assert datetime.fromisoformat(after) > soon, "a renewed lease must outlive the write it guards"
    assert "append_log_parts" in [call[0] for call in fixture.transport.calls]


# --------------------------------------------------------------------------
# 4. explicit recovery, redaction and isolation
# --------------------------------------------------------------------------

def test_explicit_confirm_absent_resets_only_with_a_recorded_reason(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.append_behavior = "timeout_before_commit"
    _sync_once(fixture)
    assert fixture.store.get(fixture.run).pending_phase == "UNCERTAIN"

    for bad in ("", "   ", "x" * 201, None, 17, "token=abc123456789012345678"):
        with pytest.raises(ValueError):
            fixture.service.confirm_absent(fixture.run, reason=bad)
    calls = len(fixture.transport.calls)

    result = fixture.service.confirm_absent(fixture.run, reason="inspected the toggle; batch absent")
    assert len(fixture.transport.calls) == calls, "recovery itself never contacts the provider"
    assert result["pending_phase"] == "PREPARED"
    assert result["recovery_reason"] == "inspected the toggle; batch absent"
    assert result["job_id"]

    job, outcome = _run_job(fixture)
    assert not outcome.category
    assert fixture.store.get(fixture.run).acknowledged_through == 1
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 2

    # Nothing is ambiguous on a settled run, and a disabled binding refuses recovery.
    with pytest.raises(ConflictError):
        fixture.service.confirm_absent(fixture.run, reason="nothing to confirm")
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE notion_mirror SET enabled=0 WHERE singleton=1")
    with pytest.raises(ConflictError):
        fixture.service.confirm_absent(fixture.run, reason="binding revoked")


def test_credentials_split_across_stored_rows_are_redacted_before_hash_and_transport(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture,
          "connecting with Authorization: Bearer",          # credential arrives on the next row
          f"{TOKEN} done",
          'config {"password": "hunter2-secret"}',
          "cookie: session=abc123; csrf=def456",
          "https://user:pass@example.com/private",
          f"https://example.com/x?token={TOKEN}",
          "-----BEGIN RSA PRIVATE KEY-----",
          "MIIEowIBAAKCAQEA",
          "-----END RSA PRIVATE KEY-----",
          "loss 1.0 with max_tokens=512")
    before = _workspace_digest(fixture.path)
    _sync_once(fixture)

    assert fixture.store.get(fixture.run).acknowledged_through == 10
    delivered = "".join(row["text"] for row in fixture.transport.blocks.values() if row["type"] == "code")
    for secret in (TOKEN, TOKEN[:20], "hunter2-secret", "abc123", "def456", "MIIEowIBAAKCAQEA",
                   "user:pass", "Bearer"):
        assert secret not in delivered, f"{secret!r} reached Notion"
    assert delivered.count("[redacted]") >= 4
    assert "loss 1.0 with max_tokens=512" in delivered, "an ordinary line survives intact"
    # The raw local rows are never rewritten, cleared or reordered by a sync.
    assert _workspace_digest(fixture.path) == before
    with closing(connect(fixture.path)) as db:
        raw = db.execute("SELECT text FROM run_logs WHERE run_id=? ORDER BY sequence", (fixture.run,)).fetchall()
    assert any(TOKEN in row[0] for row in raw), "the local raw log keeps its original bytes"


def test_redaction_residue_fails_closed_without_persisting_or_sending_anything(tmp_path, monkeypatch):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "loss 1.0")
    monkeypatch.setattr(log_app, "_has_sensitive_field", lambda value: True)
    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_LOGS_REDACTION_UNSAFE" and outcome.retry is False
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.error_category == "NOTION_LOGS_REDACTION_UNSAFE"
    assert record.required_action == log_app.ACTION_REDACTION
    assert record.pending_payload is None and record.pending_sha256 is None
    assert fixture.transport.calls == [], "a batch that cannot be proven safe never reaches Notion"


def test_unicode_records_fit_the_documented_rich_text_limit(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    astral = "\U0001d11e" * 1500
    _logs(fixture, astral, "tiếng Việt có dấu ✓")
    _sync_once(fixture)
    parts = [row for row in fixture.transport.blocks.values() if row["type"] == "code"]
    assert len(parts) == 2
    for row in parts:
        assert log_app._notion_len(row["text"]) <= log_app.PART_CHAR_LIMIT
        assert len(row["text"]) <= log_app.PART_CHAR_LIMIT
    assert any("\U0001d11e" in row["text"] for row in parts)
    assert fixture.workbench.logs(fixture.run, after=0, limit=50)["items"][0]["text"] == astral


def test_a_sync_never_touches_another_workspace_or_the_run_execution_record(tmp_path):
    primary = _fixture(tmp_path, name="primary")
    other = _fixture(tmp_path, ws="ws_" + "9" * 32, run="run_" + "8" * 32, name="other")
    _generation(primary)
    _logs(primary, "primary line")
    _generation(other)
    _logs(other, "other line")
    other_before = _workspace_digest(other.path)

    _sync_once(primary)
    assert primary.store.get(primary.run).state == "SYNCED"
    assert other.store.get(other.run) is None
    assert other.service.status(other.run)["state"] == "OFF"
    assert other.transport.calls == []
    assert _workspace_digest(other.path) == other_before

    with closing(connect(primary.path)) as db:
        run = db.execute("SELECT status,version,payload FROM runs WHERE id=?", (primary.run,)).fetchone()
    assert tuple(run) == ("SUCCEEDED", 1, json.dumps({"id": primary.run, "status": "SUCCEEDED"}))
    with closing(connect(primary.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM run_logs WHERE run_id=?", (primary.run,)).fetchone()[0] == 1


def test_queueing_requires_an_initialized_collection_and_a_mapped_page(tmp_path):
    fixture = _fixture(tmp_path, collection_state="CONFIGURED")
    with pytest.raises(ConflictError, match="Initialize"):
        fixture.service.request_sync(run_id=fixture.run)
    unmapped = _fixture(tmp_path, run="run_" + "0" * 32, ws="ws_" + "7" * 32, page_mapped=False, name="unmapped")
    with pytest.raises(ConflictError, match="Mirror this run"):
        unmapped.service.request_sync(run_id=unmapped.run)
    assert fixture.transport.calls == [] and unmapped.transport.calls == []


def test_status_marks_an_older_binding_as_off_without_exposing_its_handles(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _sync_once(fixture)
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE notion_mirror SET binding_version=2 WHERE singleton=1")
    calls = len(fixture.transport.calls)
    status = fixture.service.status(fixture.run)
    assert len(fixture.transport.calls) == calls, "status is a cached SQLite projection"
    assert status["state"] == "OFF" and status["log_binding_version"] == 1
    assert status["binding_version"] == 2
    assert status["toggle_block_id"] is None and status["toggle_marker"] is None and status["page_id"] is None
    assert status["acknowledged_through"] == 0 and status["pending"] is False


# --------------------------------------------------------------------------
# 5. transport request shape (offline: the HTTP boundary is stubbed, not called)
# --------------------------------------------------------------------------

class StubTransport(NotionHttpTransport):
    """The real transport with its single HTTP boundary replaced by a recorder."""

    def __init__(self, responses):
        super().__init__("stub-token-never-used", timeout_seconds=0.01)
        self.responses = list(responses)
        self.requests = []

    def _request(self, method, path, body=None):
        self.requests.append((method, path, body))
        if not self.responses:
            raise AssertionError("unexpected extra Notion request")
        return self.responses.pop(0)


def _toggle_payload(block_id, marker, parent=("page_id", PAGE)):
    return {"id": block_id, "type": "toggle", "has_children": False, "in_trash": False,
            "parent": {"type": parent[0], parent[0]: parent[1]},
            "toggle": {"rich_text": [{"plain_text": marker}]}}


def test_the_transport_builds_one_child_append_with_documented_limits():
    parts = [RemoteLogPart(0, 2, log_app.LOG_LANGUAGE, "line one"),
             RemoteLogPart(1, 2, log_app.LOG_LANGUAGE, "line two")]
    transport = StubTransport([
        {"results": [_toggle_payload("toggle-1", "m")]},
        {"results": [{"id": "code-1", "type": "code", "parent": {"type": "block_id", "block_id": "toggle-1"},
                      "code": {"language": log_app.LOG_LANGUAGE, "rich_text": [{"plain_text": "line one"}],
                               "caption": [{"plain_text": log_part_caption("m", 0, 2)}]}},
                     {"id": "code-2", "type": "code", "parent": {"type": "block_id", "block_id": "toggle-1"},
                      "code": {"language": log_app.LOG_LANGUAGE, "rich_text": [{"plain_text": "line two"}],
                               "caption": [{"plain_text": log_part_caption("m", 1, 2)}]}}]},
    ])
    with transport.job_scope(5):
        toggle = transport.create_logs_toggle(PAGE, "m")
        assert toggle.block_id == "toggle-1" and toggle.block_type == "toggle"
        assert toggle.parent_type == "page_id" and toggle.parent_id == PAGE
        created = transport.append_log_parts("toggle-1", "m", parts)
    assert [block.block_id for block in created] == ["code-1", "code-2"]
    assert created[0].language == log_app.LOG_LANGUAGE
    assert created[0].caption == log_part_caption("m", 0, 2)

    method, path, body = transport.requests[0]
    assert (method, path) == ("PATCH", f"/blocks/{PAGE}/children")
    assert body["children"][0]["type"] == "toggle"
    assert body["children"][0]["toggle"]["rich_text"][0]["text"]["content"] == "m"
    method, path, body = transport.requests[1]
    assert (method, path) == ("PATCH", "/blocks/toggle-1/children")
    assert len(body["children"]) == 2, "one request, one child per part"
    for index, child in enumerate(body["children"]):
        assert child["type"] == "code" and child["object"] == "block"
        assert child["code"]["language"] == log_app.LOG_LANGUAGE
        assert child["code"]["rich_text"][0]["text"]["content"] == parts[index].text
        assert child["code"]["caption"][0]["text"]["content"] == log_part_caption("m", index, 2)
        assert "children" not in child, "parts are appended one level deep"
    assert set(body) == {"children"}


def test_the_transport_refuses_payloads_outside_the_documented_caps():
    transport = StubTransport([
        {"results": [{"id": "code-1", "type": "code", "parent": {"type": "block_id", "block_id": "toggle-1"},
                      "code": {"language": "plain text", "rich_text": [], "caption": []}}]},
    ])
    # A part longer than one rich-text item is split into items, never truncated.
    with transport.job_scope(5):
        transport.append_log_parts("toggle-1", "m", [RemoteLogPart(0, 1, log_app.LOG_LANGUAGE, "x" * 2001)])
    body = transport.requests[0][2]
    items = body["children"][0]["code"]["rich_text"]
    assert [len(item["text"]["content"]) for item in items] == [2000, 1]
    assert len(items) <= 100

    for oversized in ("x" * 200_001, "x" * 500_000):
        with pytest.raises(NotionTransportError) as too_big:
            transport.append_log_parts("toggle-1", "m",
                                       [RemoteLogPart(0, 1, log_app.LOG_LANGUAGE, oversized)])
        assert too_big.value.category == "NOTION_PAYLOAD_TOO_LARGE"
    with pytest.raises(NotionTransportError) as too_many:
        transport.append_log_parts("toggle-1", "m",
                                   [RemoteLogPart(index, 101, log_app.LOG_LANGUAGE, "x") for index in range(101)])
    assert too_many.value.category == "NOTION_PAYLOAD_TOO_LARGE"
    with pytest.raises(ValueError):
        transport.append_log_parts("toggle-1", "m", [RemoteLogPart(0, 2, log_app.LOG_LANGUAGE, "x")])
    with pytest.raises(ValueError):
        transport.append_log_parts("toggle-1", "m", [RemoteLogPart(0, 1, "", "x")])
    assert len(transport.requests) == 1, "an out-of-contract payload never reaches the HTTP boundary"


def test_the_transport_reads_a_bounded_child_page_and_reports_a_remaining_page():
    page = {"results": [{"id": "code-1", "type": "code", "parent": {"type": "block_id", "block_id": "toggle-1"},
                         "code": {"language": "plain text", "rich_text": [{"plain_text": "x"}], "caption": []}}],
            "has_more": True, "next_cursor": "cursor-2"}
    empty = {"results": [], "has_more": False}
    transport = StubTransport([page, empty])
    with transport.job_scope(5):
        result = transport.list_child_blocks("toggle-1")
    assert len(result.items) == 1 and result.has_more is False
    assert [request[1] for request in transport.requests] == [
        "/blocks/toggle-1/children?page_size=100", "/blocks/toggle-1/children?page_size=100&start_cursor=cursor-2"]

    other = StubTransport([page, page, page])
    with other.job_scope(5):
        bounded = other.list_child_blocks("toggle-1")
    assert bounded.has_more is True, "an unproven page is reported, never walked further"
    assert len(other.requests) == 2


def test_the_transport_never_treats_an_unreadable_append_response_as_proof():
    transport = StubTransport([{"results": []}])
    with transport.job_scope(5):
        with pytest.raises(NotionTransportError) as excinfo:
            transport.create_logs_toggle(PAGE, "m")
    assert excinfo.value.category == "NOTION_BLOCKS_UNVERIFIED"
    assert excinfo.value.outcome_unknown is True

    malformed = StubTransport([{"results": [{"id": "code-1"}]}])
    with malformed.job_scope(5):
        with pytest.raises(NotionTransportError) as inner:
            malformed.append_log_parts("toggle-1", "m", [RemoteLogPart(0, 1, "plain text", "x")])
    assert inner.value.category == "NOTION_BLOCKS_UNVERIFIED" and inner.value.outcome_unknown is True


def test_the_transport_reads_a_page_data_source_and_block_parents_precisely():
    marker = f"ailab:run:{WS}:{RUN}"
    transport = StubTransport([{
        "id": PAGE, "url": "https://www.notion.so/fixture",
        "parent": {"type": "data_source_id", "data_source_id": DS, "database_id": "db-ignored"},
        "properties": {"AI Lab Run ID": {"type": "rich_text", "rich_text": [{"plain_text": RUN}]},
                       "AI Lab Create Marker": {"type": "rich_text", "rich_text": [{"plain_text": marker}]}},
    }])
    with transport.job_scope(5):
        ref = transport.get_page_ref(PAGE)
    assert (ref.page_id, ref.data_source_id) == (PAGE, DS), "the data source, never the database, is reported"
    assert ref.platform_values["AI Lab Run ID"] == RUN
    assert ref.platform_values["AI Lab Create Marker"] == marker
    assert _parent_identifier({"type": "block_id", "block_id": "b1"}) == ("block_id", "b1")
    assert _parent_identifier({"type": "page_id", "page_id": "p1", "block_id": "b1"}) == ("page_id", "p1")
    assert _parent_identifier({"type": "data_source_id", "database_id": "db", "data_source_id": DS}) \
        == ("data_source_id", DS)
    assert _parent_identifier({"page": {"id": "p2"}}) == (None, "p2")
    assert _parent_identifier(None) == (None, None)


def test_the_transport_counts_astral_characters_as_utf16_units():
    astral = "\U0001F600" * 1500  # 1 500 code points, 3 000 UTF-16 units
    response = {"results": [
        {"id": "code-1", "type": "code", "parent": {"type": "block_id", "block_id": "toggle-1"},
         "code": {"language": log_app.LOG_LANGUAGE, "rich_text": [], "caption": []}},
    ]}
    transport = StubTransport([response])
    with transport.job_scope(5):
        transport.append_log_parts("toggle-1", "m", [RemoteLogPart(0, 1, log_app.LOG_LANGUAGE, astral)])
    items = transport.requests[0][2]["children"][0]["code"]["rich_text"]
    assert [len(item["text"]["content"]) for item in items] == [1000, 500], "split on code units, not code points"
    assert all(log_app._notion_len(item["text"]["content"]) <= 2000 for item in items)

    # A single item over the documented bound is refused at the boundary itself.
    boundary = StubTransport([])
    with pytest.raises(NotionTransportError) as too_long:
        boundary.create_logs_toggle(PAGE, "\U0001F600" * 1001)  # 2 002 units
    assert too_long.value.category == "NOTION_PAYLOAD_TOO_LARGE"
    assert boundary.requests == []


def test_a_reconcile_against_an_incomplete_scan_fails_closed_even_with_full_evidence(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    _sync_once(fixture)  # adopts the toggle and appends, so the toggle is READY
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and fixture.store.get(fixture.run).pending_payload is None

    # A later batch is dispatched and then dies; its blocks really are in the toggle.
    _logs(fixture, "line three")
    fixture.transport.append_behavior = "vanish_after_commit"
    _sync_once(fixture)
    pending = fixture.store.get(fixture.run)
    assert pending.pending_phase == "SEND_INTENT"
    fixture.transport.page_has_more = True  # more blocks than the bounded read can cover
    calls_before = len(fixture.transport.calls)
    _, outcome = _sync_once(fixture)

    assert outcome.category == "NOTION_LOG_SCAN_INCOMPLETE"
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.acknowledged_through == 2
    assert record.pending_phase == "UNCERTAIN" and record.pending_sha256 == pending.pending_sha256
    assert record.required_action == log_app.ACTION_SCAN_INCOMPLETE_RECONCILE
    appends = [call for call in fixture.transport.calls[calls_before:] if call[0] == "append_log_parts"]
    assert appends == [], "an incomplete scan can never justify a resend or an ack"


# --------------------------------------------------------------------------
# 7. pinned-batch authority: one durable batch decides what is sent
# --------------------------------------------------------------------------

def _pinned_parts(row):
    return json.loads(row["pending_payload"])["parts"]


def _sent_texts(fixture, marker):
    return [item["text"] for item in fixture.transport.batch_blocks(marker)]


def _jobs(fixture):
    with closing(connect(fixture.path)) as db:
        return db.execute(
            "SELECT id,state,kind,attempts,available_at,dedup_key,last_error FROM jobs ORDER BY id").fetchall()


def _mutate(fixture, statement, parameters=()):
    with closing(connect(fixture.path)) as db:
        db.execute(statement, parameters)


def _mirror_ack(fixture):
    """The acknowledgement fields of the run's mirror row: what an ack would move."""
    with closing(connect(fixture.path)) as db:
        return [tuple(row) for row in db.execute(
            "SELECT acknowledged_version,acknowledged_hash,state FROM notion_run_mirrors "
            "WHERE binding_version=1 AND local_run_id=?", (fixture.run,))]


def test_a_prepared_pin_is_sent_unchanged_after_new_logs_a_prune_and_a_new_generation(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "epoch 1 loss 2.0", "epoch 1 loss 1.5")
    # A retryable read failure before any write leaves the redacted batch pinned.
    fixture.transport.read_behavior = "timeout"
    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert outcome.retry and outcome.category == "NOTION_TIMEOUT"
    pinned = _row(fixture)
    assert pinned["pending_phase"] == "PREPARED" and pinned["acknowledged_through"] == 0
    expected = [part["text"] for part in _pinned_parts(pinned)]

    # New output arrives, the pinned range itself is pruned, and the log source
    # generation changes: none of it may alter or empty the pinned batch.
    fixture.transport.read_behavior = None
    _logs(fixture, "epoch 2 loss 1.0")
    _apply_retention(fixture, keep=1)
    _generation(fixture, "gen-2", "c2")
    with closing(connect(fixture.path)) as db:
        remaining = [item[0] for item in db.execute("SELECT sequence FROM run_logs ORDER BY sequence")]
    assert remaining == [3], "the pinned range is gone from the retained log"

    _make_runnable(fixture, pinned["job_id"])
    _, outcome = _run_job(fixture)
    assert not outcome.category and not outcome.retry
    assert _sent_texts(fixture, pinned["pending_marker"]) == expected, "the pin decides, not the retained rows"
    record = fixture.store.get(fixture.run)
    assert record.acknowledged_through == pinned["pending_last_sequence"] == 2

    # The continuation covers only what arrived after the acknowledged range.
    assert record.state == "PENDING" and _row(fixture)["job_id"] is not None
    _, outcome = _run_job(fixture)
    assert not outcome.category
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 3
    assert _sent_texts(fixture, pinned["pending_marker"]) == expected
    assert len(fixture.transport.batch_blocks(pinned["pending_marker"])) == len(expected)
    late = [row for row in fixture.transport.blocks.values() if "epoch 2 loss 1.0" in row["text"]]
    assert len(late) == 1, "only the newly arrived record was appended afterwards"


def test_a_pending_intent_reconciles_from_the_pin_after_its_raw_range_is_pruned(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    fixture.transport.append_behavior = "vanish_after_commit"
    _sync_once(fixture)
    pending = _row(fixture)
    assert pending["pending_phase"] == "SEND_INTENT"
    expected = [part["text"] for part in _pinned_parts(pending)]

    # The whole pinned range is pruned, the generation changes, new output arrives.
    _logs(fixture, "line three", "line four")
    _apply_retention(fixture, keep=2)
    _generation(fixture, "gen-2", "c2")
    with closing(connect(fixture.path)) as db:
        assert [item[0] for item in db.execute("SELECT sequence FROM run_logs ORDER BY sequence")] == [3, 4]

    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.acknowledged_through == 2, "the pinned batch was proven present and acknowledged"
    assert record.state == "PENDING", "the new records still need their own attempt"
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1, "reconciling a pending batch never appends again"
    assert _sent_texts(fixture, pending["pending_marker"]) == expected

    _run_job(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 4
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 2


def test_an_unresolved_pending_batch_never_settles_as_synced_on_empty_local_data(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    fixture.transport.append_behavior = "timeout_before_commit"
    _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.pending_phase == "UNCERTAIN"

    # Retention removes the entire pinned range and nothing else was ever stored.
    _apply_retention(fixture, keep=0)
    _generation(fixture, "gen-2", "c2")
    with closing(connect(fixture.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM run_logs").fetchone()[0] == 0

    _, outcome = _sync_once(fixture)
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER", "an empty local log set is not evidence about the remote batch"
    assert record.pending_phase == "UNCERTAIN" and record.acknowledged_through == 0
    assert record.pending_sha256 is not None and record.pending_payload is not None
    assert record.error_category == "NOTION_LOG_BATCH_UNRESOLVED"
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 1


def test_a_partially_pruned_range_keeps_the_pinned_payload_and_its_hash(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "keep me A", "prune me B", "keep me C")
    fixture.transport.read_behavior = "timeout"
    _queue(fixture)
    _run_job(fixture)
    pinned = _row(fixture)
    payload_before, digest_before = pinned["pending_payload"], pinned["pending_sha256"]
    assert "prune me B" in payload_before

    fixture.transport.read_behavior = None
    _apply_retention(fixture, keep=2)  # sequence 1 is pruned, 2 and 3 stay
    _generation(fixture, "gen-2", "c2")
    _make_runnable(fixture, pinned["job_id"])
    _, outcome = _run_job(fixture)
    assert not outcome.category
    assert _sent_texts(fixture, pinned["pending_marker"]) == \
        [part["text"] for part in json.loads(payload_before)["parts"]]
    assert "prune me B" in "".join(_sent_texts(fixture, pinned["pending_marker"]))
    assert _row(fixture)["pending_sha256"] is None, "the acknowledged pin is cleared by the same digest"
    assert digest_before == pinned["pending_sha256"]


def test_pin_batch_refuses_a_different_prepared_batch_byte_identically(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert fixture.store.begin(job.id, 1, job.lease_token, fixture.run) is not None
    delta = fixture.workbench.logs(fixture.run, after=0, limit=50)
    payload, marker, digest, first, last = fixture.service._build_batch(
        fixture.store.get(fixture.run), delta, "gen-1")
    assert fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first,
                                   last_sequence=last, digest=digest, marker=marker, payload=payload) is True
    before = tuple(_row(fixture))
    assert _row(fixture)["pending_phase"] == "PREPARED"

    other = {**payload, "marker": f"{marker}-other",
             "parts": [{**payload["parts"][0], "text": "different batch"}]}
    with pytest.raises(ConflictError):
        fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first, last_sequence=last,
                                digest=log_app._digest(other), marker=other["marker"], payload=other)
    assert tuple(_row(fixture)) == before, "a refused pin leaves the row byte-identical"

    # The identical pin is idempotent and may not move the pinned range either.
    assert fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first,
                                   last_sequence=last, digest=digest, marker=marker, payload=payload) is True
    assert tuple(_row(fixture)) == before


def test_finish_refuses_while_a_batch_is_unresolved_and_settles_after_an_ack(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one", "line two")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert fixture.store.begin(job.id, 1, job.lease_token, fixture.run) is not None
    delta = fixture.workbench.logs(fixture.run, after=0, limit=50)
    payload, marker, digest, first, last = fixture.service._build_batch(
        fixture.store.get(fixture.run), delta, "gen-1")
    assert fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first,
                                   last_sequence=last, digest=digest, marker=marker, payload=payload) is True
    before, jobs_before = tuple(_row(fixture)), _jobs(fixture)

    assert fixture.store.finish(job.id, 1, job.lease_token, fixture.run, has_more=False) is False
    assert fixture.store.finish(job.id, 1, job.lease_token, fixture.run, has_more=True) is False
    assert fixture.store.acknowledge(job.id, 1, job.lease_token, fixture.run, "0" * 64) is False
    assert tuple(_row(fixture)) == before and _jobs(fixture) == jobs_before

    assert fixture.store.acknowledge(job.id, 1, job.lease_token, fixture.run, digest) is True
    assert fixture.store.finish(job.id, 1, job.lease_token, fixture.run, has_more=False) is None
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == last
    assert record.pending_payload is None and record.pending_phase is None


class _RefusingAckStore(SQLiteNotionLogStore):
    """Real durable store with a single refusal injected at the acknowledgement."""

    def acknowledge(self, *args, **kwargs):
        return False


def test_a_refused_acknowledgement_cannot_settle_the_row_or_queue_a_continuation(tmp_path):
    fixture = _fixture(tmp_path)
    fixture.service = NotionLogService(fixture.ws, _RefusingAckStore(fixture.session, fixture.jobs),
                                       fixture.transport, fixture.workbench)
    _generation(fixture)
    _logs(fixture, "line one")
    _, outcome = _sync_once(fixture)

    assert outcome.category == "NOTION_LOG_ACK_REFUSED"
    record = fixture.store.get(fixture.run)
    assert record.state == "WAITING_USER" and record.acknowledged_through == 0
    assert record.pending_phase == "UNCERTAIN" and record.pending_sha256 is not None
    assert record.required_action == log_app.ACTION_ACK_REFUSED
    assert len(_jobs(fixture)) == 1, "a refused acknowledgement must not queue a continuation"
    assert len([call for call in fixture.transport.calls if call[0] == "append_log_parts"]) == 1


# --------------------------------------------------------------------------
# 8. serialized owner recovery
# --------------------------------------------------------------------------

def test_confirm_absent_refuses_an_in_flight_attempt_and_never_rewrites_a_claim(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert fixture.store.begin(job.id, 1, job.lease_token, fixture.run) is not None
    assert fixture.store.mark_uncertain(job.id, 1, job.lease_token, fixture.run,
                                        phase="batch", category="NOTION_TIMEOUT") is True

    row_before, jobs_before = tuple(_row(fixture)), _jobs(fixture)
    with pytest.raises(ConflictError, match="still running"):
        fixture.service.confirm_absent(fixture.run, reason="inspected the toggle; the batch is absent")
    # An expired lease on a running attempt is still not proof that it is gone.
    _mutate(fixture, "UPDATE jobs SET leased_until=? WHERE id=?",
            ("2000-01-01T00:00:00.000000+00:00", job.id))
    with pytest.raises(ConflictError, match="still running"):
        fixture.service.confirm_absent(fixture.run, reason="inspected the toggle; the batch is absent")
    assert tuple(_row(fixture)) == row_before, "a refused recovery leaves the row byte-identical"
    assert _jobs(fixture) == jobs_before, "and it never rewrites a claim"


def test_confirm_absent_recovers_only_a_settled_ambiguity(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.append_behavior = "timeout_before_commit"
    _sync_once(fixture)
    parked = _row(fixture)
    assert parked["pending_phase"] == "UNCERTAIN" and parked["job_id"] is not None

    calls_before = len(fixture.transport.calls)
    status = fixture.service.confirm_absent(fixture.run, reason="inspected the toggle; the batch is absent")
    assert status["pending_phase"] == "PREPARED" and status["state"] == "PENDING"
    assert status["recovery_reason"] == "inspected the toggle; the batch is absent"
    assert status["acknowledged_through"] == 0 and status["job_id"] is not None
    assert len(fixture.transport.calls) == calls_before, "recovery performs no provider call"
    row = _row(fixture)
    assert row["pending_sha256"] == parked["pending_sha256"], "the pinned batch is unchanged by the reset"
    assert row["pending_payload"] == parked["pending_payload"]
    with pytest.raises(ConflictError, match="no ambiguous"):
        fixture.service.confirm_absent(fixture.run, reason="second recovery attempt")

    # Only now may the same pinned bytes be dispatched, and they are unchanged.
    expected = [part["text"] for part in _pinned_parts(parked)]
    _, outcome = _run_job(fixture)
    assert not outcome.category, "the recovered attempt sends the pinned batch"
    assert _sent_texts(fixture, parked["pending_marker"]) == expected
    record = fixture.store.get(fixture.run)
    assert record.state == "SYNCED" and record.acknowledged_through == 1


@pytest.mark.parametrize("mutation,parameters,message", [
    ("UPDATE notion_mirror SET enabled=0 WHERE singleton=1", (), "Enable and initialize"),
    ("UPDATE notion_mirror SET collection_state='CONFIGURED' WHERE singleton=1", (), "Enable and initialize"),
    ("UPDATE notion_mirror SET binding_version=2 WHERE singleton=1", (), "no Notion log mirror"),
    ("UPDATE notion_run_mirrors SET remote_page_id='stale-page' WHERE binding_version=1", (), "page mapping changed"),
    ("UPDATE notion_run_mirrors SET create_state='CREATE_INTENT' WHERE binding_version=1", (), "page mapping changed"),
])
def test_confirm_absent_refuses_a_changed_disabled_or_remapped_binding(tmp_path, mutation, parameters, message):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.append_behavior = "timeout_before_commit"
    _sync_once(fixture)
    assert fixture.store.get(fixture.run).pending_phase == "UNCERTAIN"
    _mutate(fixture, mutation, parameters)

    row_before, jobs_before, calls_before = tuple(_row(fixture)), _jobs(fixture), len(fixture.transport.calls)
    with pytest.raises(ConflictError, match=message):
        fixture.service.confirm_absent(fixture.run, reason="inspected the toggle; the batch is absent")
    assert tuple(_row(fixture)) == row_before and _jobs(fixture) == jobs_before
    assert len(fixture.transport.calls) == calls_before


def test_confirm_absent_never_resets_a_dispatched_write_and_rejects_bad_reasons(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    fixture.transport.append_behavior = "vanish_after_commit"
    _sync_once(fixture)
    assert fixture.store.get(fixture.run).pending_phase == "SEND_INTENT"
    row_before, jobs_before = tuple(_row(fixture)), _jobs(fixture)

    with pytest.raises(ConflictError, match="in flight"):
        fixture.service.confirm_absent(fixture.run, reason="the toggle looked empty to me")
    for bad in ("", "   ", "x" * 201, None, 17, "line\nbreak", "tab\there",
                "token=abc123456789012345678", "Bearer abcdefghijklmnopqrstuvwxyz"):
        with pytest.raises(ValueError):
            fixture.service.confirm_absent(fixture.run, reason=bad)
    assert tuple(_row(fixture)) == row_before, "a refused recovery is byte-identical"
    assert _jobs(fixture) == jobs_before


# --------------------------------------------------------------------------
# 9. the fence on every call and every transition
# --------------------------------------------------------------------------

@pytest.mark.parametrize("mutation,parameters", [
    ("UPDATE notion_mirror SET enabled=0 WHERE singleton=1", ()),
    ("UPDATE notion_mirror SET binding_version=2 WHERE singleton=1", ()),
    ("UPDATE notion_run_mirrors SET remote_page_id='stale-page' WHERE binding_version=1", ()),
])
def test_a_binding_change_after_the_first_read_stops_every_further_call(tmp_path, mutation, parameters):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    record_before = _workspace_digest(fixture.path)
    mirror_before = _mirror_ack(fixture)
    # The hook runs as soon as the first provider read returns, i.e. in flight.
    fixture.transport.hooks = [lambda: _mutate(fixture, mutation, parameters)]

    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_LOG_FENCE_LOST"
    assert fixture.transport.kinds() == ["get_page_ref"], "no call is made after the fence is lost"
    assert _workspace_digest(fixture.path) == record_before, "run and log records are untouched"
    assert _mirror_ack(fixture) == mirror_before, "no acknowledgement under a stale mapping"
    row = _row(fixture)
    assert row["acknowledged_through"] == 0 and row["toggle_block_id"] is None
    assert [call for call in fixture.transport.calls if call[0] == "append_log_parts"] == []


def test_a_lease_loss_after_the_first_read_stops_every_further_call(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    job = fixture.service.request_sync(run_id=fixture.run)
    record_before, mirror_before = _workspace_digest(fixture.path), _mirror_ack(fixture)
    fixture.transport.hooks = [lambda: _mutate(
        fixture, "UPDATE jobs SET leased_until=? WHERE id=?",
        ("2000-01-01T00:00:00.000000+00:00", job["job_id"]))]

    _, outcome = _run_job(fixture)
    assert outcome.category == "NOTION_LOG_FENCE_LOST"
    assert fixture.transport.kinds() == ["get_page_ref"]
    assert _workspace_digest(fixture.path) == record_before
    assert _mirror_ack(fixture) == mirror_before
    assert _row(fixture)["acknowledged_through"] == 0


@pytest.mark.parametrize("mutation,parameters", [
    ("UPDATE notion_mirror SET enabled=0 WHERE singleton=1", ()),
    ("UPDATE notion_mirror SET collection_state='CONFIGURED' WHERE singleton=1", ()),
    ("UPDATE notion_run_mirrors SET remote_page_id='stale-page' WHERE binding_version=1", ()),
    ("UPDATE notion_run_mirrors SET create_state='CREATE_INTENT' WHERE binding_version=1", ()),
])
def test_every_durable_transition_refuses_a_stale_binding_or_mapping(tmp_path, mutation, parameters):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, "line one")
    _queue(fixture)
    job = fixture.jobs.dequeue(kind="notion.logs.sync")
    assert fixture.store.begin(job.id, 1, job.lease_token, fixture.run) is not None
    delta = fixture.workbench.logs(fixture.run, after=0, limit=50)
    payload, marker, digest, first, last = fixture.service._build_batch(
        fixture.store.get(fixture.run), delta, "gen-1")
    assert fixture.store.pin_batch(job.id, 1, job.lease_token, fixture.run, first_sequence=first,
                                   last_sequence=last, digest=digest, marker=marker, payload=payload) is True
    _mutate(fixture, mutation, parameters)
    before = tuple(_row(fixture))

    assert fixture.store.attempt_fence(1, fixture.run, job.id, job.lease_token) is False
    assert fixture.store.acknowledge(job.id, 1, job.lease_token, fixture.run, digest) is False
    assert fixture.store.mark_send_intent(job.id, 1, job.lease_token, fixture.run, digest) is False
    assert fixture.store.save_toggle(job.id, 1, job.lease_token, fixture.run, "toggle-x") is False
    assert fixture.store.fail(job.id, 1, job.lease_token, fixture.run, state="WAITING_USER",
                              category="NOTION_LOG_INTERNAL") is False
    assert fixture.store.defer(job.id, 1, job.lease_token, fixture.run, category="NOTION_LOG_CALL_BUDGET") is False
    assert fixture.store.finish(job.id, 1, job.lease_token, fixture.run, has_more=False) is None
    assert tuple(_row(fixture)) == before


# --------------------------------------------------------------------------
# 10. batch-boundary redaction safety
# --------------------------------------------------------------------------

SECRET_B64 = "MIIEowIBAAKCAQEAx9vQ2mZr7KpLdYbT4hN1sVq8WcXeRgJm3oPz6uIkA5nB0f"
SECRET_TOKEN = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
SECRET_KEY = "AKIAIOSFODNN7EXAMPLE"


def _row_count(fixture):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT COUNT(*) FROM run_logs WHERE run_id=?", (fixture.run,)).fetchone()[0]


def _raw_logs(fixture):
    with closing(connect(fixture.path)) as db:
        return [tuple(row) for row in db.execute(
            "SELECT run_id,sequence,level,text FROM run_logs ORDER BY sequence")]


def _exported(fixture):
    """Every byte ever handed to the provider or durably pinned for it."""
    chunks = []
    for row in fixture.transport.blocks.values():
        chunks.append(row["text"] or "")
        chunks.append(row["caption"] or "")
    with closing(connect(fixture.path)) as db:
        chunks.extend(str(item[0] or "") for item in db.execute("SELECT pending_payload FROM notion_log_syncs"))
    return "\n".join(chunks)


def _boundary_park(fixture, secret, *, attempts=2, expected_ack=0, fragments=()):
    """Assert the boundary guard parked, exported nothing and kept the raw rows."""
    raw_before = _raw_logs(fixture)
    raw_text = "\n".join(row[3] for row in raw_before)
    for fragment in (secret, *fragments):
        assert fragment in raw_text, "the fixture must really hold the secret"
    for _ in range(attempts):
        _queue(fixture)
        _, outcome = _run_job(fixture)
        assert outcome.category == "NOTION_LOGS_REDACTION_UNSAFE"
        row = _row(fixture)
        assert row["state"] == "WAITING_USER"
        assert row["error_category"] == "NOTION_LOGS_REDACTION_UNSAFE"
        assert row["required_action"] == log_app.ACTION_REDACTION_BOUNDARY
        assert row["acknowledged_through"] == expected_ack, "no position may move for an unexportable batch"
        assert row["pending_payload"] is None and row["pending_phase"] is None, "nothing may be pinned"
        assert row["toggle_block_id"] is None
    assert fixture.transport.calls == [], "a boundary park makes no provider call at all"
    assert _raw_logs(fixture) == raw_before, "raw log rows are never rewritten"
    exported = _exported(fixture)
    for fragment in (secret, *fragments):
        assert fragment not in exported


def test_a_private_key_spanning_the_batch_boundary_never_exports_its_base64(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"epoch 1 step {index} loss 1.0" for index in range(1, 49)],
          "-----BEGIN RSA PRIVATE KEY-----",
          SECRET_B64, SECRET_B64 + "B", SECRET_B64 + "C", SECRET_B64 + "D",
          SECRET_B64 + "E", SECRET_B64 + "F", "-----END RSA PRIVATE KEY-----")
    assert _row_count(fixture) == 56

    _boundary_park(fixture, SECRET_B64)


def test_a_private_key_that_opens_a_later_batch_parks_that_batch_too(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"epoch 1 step {index} loss 1.0" for index in range(1, 51)])
    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert not outcome.category, "an ordinary first batch still progresses"
    assert _row(fixture)["acknowledged_through"] == 50

    _logs(fixture, "-----BEGIN OPENSSH PRIVATE KEY-----", *[SECRET_B64 + str(index) for index in range(20)])
    raw_before = _raw_logs(fixture)
    _queue(fixture)  # new output arrived after the safe batch settled
    _run_job(fixture)
    row = _row(fixture)
    assert row["acknowledged_through"] == 50, "the safe prefix is not re-acknowledged or advanced"
    assert row["state"] == "WAITING_USER" and row["error_category"] == "NOTION_LOGS_REDACTION_UNSAFE"
    assert row["required_action"] == log_app.ACTION_REDACTION_BOUNDARY
    assert row["pending_payload"] is None
    assert SECRET_B64 not in _exported(fixture)
    assert _raw_logs(fixture) == raw_before
    assert fixture.transport.kinds().count("append_log_parts") == 1, "only the safe batch was ever sent"


def test_an_authorization_scheme_at_the_batch_boundary_never_exports_the_next_record(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"epoch 1 step {index} loss 1.0" for index in range(1, 50)],
          "Authorization: Bearer", SECRET_TOKEN)
    assert _row_count(fixture) == 51

    # The first attempt must not acknowledge the labelled prefix, and a credential
    # appended afterwards must not turn into an unlabelled continuation either.
    _boundary_park(fixture, SECRET_TOKEN)
    _logs(fixture, SECRET_TOKEN + "EXTRA")
    _boundary_park(fixture, SECRET_TOKEN)


@pytest.mark.parametrize("introducer,continuation", [
    ("password=", "hunter2swordfish"),
    ("{\"api_key\":", f"\"{SECRET_KEY}\"}}"),
    ("\"client_secret\"", f": \"{SECRET_KEY}\""),
    ("api_key =", SECRET_KEY),
])
def test_a_split_credential_introducer_parks_instead_of_sending_a_fragment(tmp_path, introducer, continuation):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    _logs(fixture, *[f"epoch 1 step {index} loss 1.0" for index in range(1, 50)],
          f"config loaded {introducer}", continuation)
    assert _row_count(fixture) == 51

    _boundary_park(fixture, SECRET_KEY if SECRET_KEY in continuation else "hunter2swordfish")


def test_a_credential_value_split_by_the_character_budget_parks_before_the_next_record(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    filler = "epoch 1 " + "x" * 15_470
    _logs(fixture, f"{filler} api_key={SECRET_KEY[:-8]}", SECRET_KEY[-8:] * 130)

    # Unit level: the guard itself refuses this selection, before any hash or pin.
    sync = SimpleNamespace(run_id=fixture.run, acknowledged_through=0, toggle_marker="marker")
    delta = fixture.workbench.logs(fixture.run, after=0, limit=50)
    assert [item["sequence"] for item in delta["items"]] == [1, 2]
    with pytest.raises(log_app.LogBoundaryUnsafe):
        fixture.service._build_batch(sync, delta, "gen-1")
    assert fixture.transport.calls == []

    # Neither the partial key that stays in the batch nor the continuation may leave.
    _boundary_park(fixture, SECRET_KEY[:-8], fragments=(SECRET_KEY[-8:],))


def test_long_credential_free_logs_still_progress_across_batches(tmp_path):
    fixture = _fixture(tmp_path)
    _generation(fixture)
    lines = [f"epoch 1 step {index} loss 1.0 lr 0.001 max_tokens=512 tokens=512" for index in range(1, 61)]
    _logs(fixture, *lines)

    _queue(fixture)
    _, outcome = _run_job(fixture)
    assert not outcome.category, "ordinary multi-batch logs must not park on the boundary guard"
    row = _row(fixture)
    assert row["acknowledged_through"] == 50 and row["state"] == "PENDING"

    _run_job(fixture)
    row = _row(fixture)
    assert row["acknowledged_through"] == 60 and row["state"] == "SYNCED"
    appends = [call for call in fixture.transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 2, "two bounded batches, nothing re-sent"
    exported = _exported(fixture)
    assert "max_tokens=512" in exported and "tokens=512" in exported, "ordinary key/value text is not scrubbed"
    assert "epoch 1 step 60 loss 1.0" in exported
    first = "\n".join(row["text"] for row in fixture.transport.blocks.values()
                      if row["type"] == "code" and ":1-50:" in (row["caption"] or ""))
    assert "epoch 1 step 50 loss 1.0" in first
    assert "epoch 1 step 51 loss 1.0" not in first, "the batches stay disjoint"
    assert "redacted" not in first
