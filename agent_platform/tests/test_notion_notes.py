"""Focused acceptance tests for the imported Notion team-notes history.

Everything here uses real temporary SQLite files, the real store, the real service
and a local fixture transport that has no write surface at all. No Notion endpoint,
token, page or comment is contacted, and no existing platform note or comment is
rewritten by an import.
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import ast
import hashlib
import inspect
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_platform.application import notion_notes as notes_app
from agent_platform.application import notion_logs as logs_app
from agent_platform.application.notion_notes import NotionNotesService, observation_digest, plan
from agent_platform.ports import notion_notes as notes_ports
from agent_platform.apps import bootstrap as bootstrap_module
from agent_platform.apps.api.main import create_app
from agent_platform.apps.api import main as main_module
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.cli.__main__ import main as cli_main
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.infrastructure.notion_transport import NotionHttpTransport
from agent_platform.infrastructure.persistence.notion_notes import SQLiteNotionNotesStore
from agent_platform.sdk.client import ApiClient
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.schema import (
    SUPPORTED_WORKSPACE_VERSIONS, WORKSPACE_VERSION, migrate_workspace,
)
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion import NotionTransportError
from agent_platform.ports.notion_notes import (
    MAX_COMMENTS, MAX_NOTES_CHARS, MENTION_LIMIT, NotesIdentity, RemoteComment, RemoteComments,
    RemoteNotes,
)


WS = "ws_" + "1" * 32
RUN = "run_" + "2" * 32
PARENT = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
PAGE = "4ed281b5-5ea0-8196-b28e-f480fc93c926"
DS = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
NOW = "2026-10-04T00:00:00.000000+00:00"
MARKER = f"ailab:run:{WS}:{RUN}"
SECRET = "Authorization: Bearer sk-live-abcdefghijklmnopqrstuvwxyz012345"


def _read_remote(**overrides):
    """One provider-shaped read of the mapped page's team-owned notes."""
    fields = dict(
        page_id=PAGE, parent_data_source_id=DS, present=True, property_type="rich_text",
        text="first human note", mentions=0, provider_complete=True, provider_incomplete_reason=None,
        page_editor_id="user-page-editor", page_last_edited_time=NOW,
    )
    fields.update(overrides)
    return RemoteNotes(**fields)


class FakeNotesTransport:
    """Local remote-state fixture with no write capability and a call journal.

    The port it implements declares only `assert_job_active` and `get_run_notes`,
    so a fixture case can prove that an import performs reads and nothing else.
    """

    def __init__(self):
        self.calls = []
        self.batch = [_read_remote()]
        self.behavior = None
        self.hooks = []

    def _tick(self, name, *details):
        self.calls.append((name,) + details)
        if self.hooks:
            hook = self.hooks.pop(0)
            if hook is not None:
                hook()

    def assert_job_active(self):
        self._tick("assert_job_active")

    def get_run_notes(self, page_id, *, expected):
        self._tick("get_run_notes", page_id, expected)
        behavior, self.behavior = self.behavior, None
        if behavior == "forbidden":
            raise NotionTransportError("NOTION_FORBIDDEN")
        if behavior == "not_found":
            raise NotionTransportError("NOTION_NOT_FOUND")
        if behavior == "identity":
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        if behavior == "timeout":
            raise NotionTransportError("NOTION_TIMEOUT", retryable=True)
        if behavior == "rate_limited":
            raise NotionTransportError("NOTION_RATE_LIMITED", retryable=True, retry_after_seconds=7)
        if behavior == "overload":
            raise NotionTransportError("NOTION_UNAVAILABLE", retryable=True)
        if behavior == "malformed_response":
            raise NotionTransportError("NOTION_INVALID_RESPONSE")
        if self.batch:
            return self.batch.pop(0)
        return _read_remote()

    @property
    def read_calls(self):
        return [call for call in self.calls if call[0] == "get_run_notes"]

    def only_reads(self):
        """True when nothing but the declared bounded read methods was ever called."""
        return all(call[0] in ("assert_job_active", "get_run_notes", "get_run_comments")
                   for call in self.calls)


@dataclass
class Fixture:
    path: Path
    ws: str
    run: str
    session: SQLiteSession
    jobs: JobQueue
    store: SQLiteNotionNotesStore
    service: NotionNotesService
    transport: FakeNotesTransport


def _fixture(tmp_path, *, ws=WS, run=RUN, enabled=True, collection_state="READY", page_mapped=True,
             page_ack=True, data_source=DS, name="ws", notes="first human note", run_notes="",
             target_version=None):
    path = tmp_path / f"{name}" / "workspaces" / f"{ws}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    experiment = "exp_" + hashlib.sha256(ws.encode()).hexdigest()[:32]
    with closing(connect(path)) as db:
        db.execute("PRAGMA synchronous = OFF")
        migrate_workspace(db, target_version=target_version) if target_version \
            else migrate_workspace(db)
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
                   (experiment, ws, "READY", NOW, 1, json.dumps({"id": experiment})))
        db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   (run, ws, experiment, "SUCCEEDED", NOW, 1, None,
                    json.dumps({"id": run, "status": "SUCCEEDED", "notes": run_notes})))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                   "data_source_id) VALUES(1,?,1,?,?,?)",
                   (1 if enabled else 0, PARENT, collection_state, data_source))
        if page_mapped:
            db.execute("INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                       "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                       "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,?,1,?,?,1,?,'SYNCED',?)",
                       (run, PAGE, MARKER, "ACK" if page_ack else "PREPARED", "a" * 64, json.dumps({}),
                        "a" * 64, NOW))
    session = SQLiteSession(path, ws)
    jobs = JobQueue(session)
    store = SQLiteNotionNotesStore(session, jobs)
    transport = FakeNotesTransport()
    transport.batch = [_read_remote(text=notes)]
    service = NotionNotesService(ws, store, transport)
    return Fixture(path, ws, run, session, jobs, store, service, transport)


def _reopen(fixture, transport=None):
    """A brand-new session/store/service over the same file: a coordinator restart."""
    session = SQLiteSession(fixture.path, fixture.ws)
    jobs = JobQueue(session)
    store = SQLiteNotionNotesStore(session, jobs)
    service = NotionNotesService(fixture.ws, store, transport or fixture.transport)
    return Fixture(fixture.path, fixture.ws, fixture.run, session, jobs, store, service,
                   transport or fixture.transport)


def _run_job(fixture, run=None):
    """Dequeue, process and settle exactly one notes-import job attempt."""
    job = fixture.jobs.dequeue(kind=notes_app.KIND)
    assert job is not None, "expected one durable notes-import job"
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
        # The released lane logs and drops a settlement failure the same way.
        pass
    return job, outcome


def _refresh_once(fixture, run=None):
    fixture.service.refresh(run_id=run or fixture.run)
    return _run_job(fixture, run=run)


def _revisions(fixture, run=None):
    return fixture.service.history(run_id=run or fixture.run, limit=100)["revisions"]


def _row(fixture, run=None):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT * FROM notion_run_notes WHERE binding_version=1 AND local_run_id=?",
                          (run or fixture.run,)).fetchone()


def _platform_note(fixture, text, *, run=None):
    """Change the platform-owned note text the way the released API does."""
    with closing(connect(fixture.path)) as db:
        row = db.execute("SELECT payload FROM runs WHERE id=?", (run or fixture.run,)).fetchone()
        payload = json.loads(row["payload"])
        payload["notes"] = text
        db.execute("UPDATE runs SET payload=? WHERE id=?", (json.dumps(payload), run or fixture.run))


def _platform_comment(fixture, text, *, run=None):
    with closing(connect(fixture.path)) as db:
        comment_id = "cmt_" + hashlib.sha256(text.encode()).hexdigest()[:32]
        db.execute("INSERT INTO comments(id,workspace_id,run_id,created_at,payload) VALUES(?,?,?,?,?)",
                   (comment_id, fixture.ws, run or fixture.run, NOW,
                    json.dumps({"id": comment_id, "run_id": run or fixture.run, "body": text})))


def _execution_digest(fixture):
    """Digest of the run row and its comments: an import may never touch them."""
    with closing(connect(fixture.path)) as db:
        runs = db.execute("SELECT id,status,version,payload FROM runs ORDER BY id").fetchall()
        comments = db.execute("SELECT id,run_id,created_at,payload FROM comments ORDER BY id").fetchall()
    digest = hashlib.sha256()
    for row in tuple(runs) + tuple(comments):
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def _jobs(fixture, kind=notes_app.KIND):
    with closing(connect(fixture.path)) as db:
        return db.execute("SELECT id,state,attempts,payload FROM jobs WHERE kind=? ORDER BY id",
                          (kind,)).fetchall()


# --- P1: additive schema, store identity, revisions and fences ----------------

_PRE_V11_TABLES = ("experiments", "runs", "comments", "events", "jobs", "notion_mirror",
                   "notion_run_mirrors", "notion_log_syncs", "run_logs")


def _table_digest(path, tables):
    digest = hashlib.sha256()
    with closing(connect(path)) as db:
        for table in tables:
            for row in db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall():  # noqa: S608 - fixed table names
                digest.update(json.dumps(tuple(row), ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


def test_workspace_v10_to_v11_migration_is_additive_and_survives_restart(tmp_path):
    path = tmp_path / "workspaces" / f"{WS}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        migrate_workspace(db, target_version=10)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        db.execute("INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
                   ("exp_" + "3" * 32, WS, "READY", NOW, 1, json.dumps({"id": "exp_" + "3" * 32})))
        db.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   (RUN, WS, "exp_" + "3" * 32, "SUCCEEDED", NOW, 1, None, json.dumps({"id": RUN})))
        db.execute("INSERT INTO comments(id,workspace_id,run_id,created_at,payload) VALUES(?,?,?,?,?)",
                   ("cmt_1", WS, RUN, NOW, json.dumps({"id": "cmt_1", "body": "existing human comment"})))
        db.execute("INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                   "data_source_id) VALUES(1,1,1,?,?,?)", (PARENT, "READY", DS))
        db.execute("INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                   "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                   "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,'ACK',1,?,?,1,?,'SYNCED',?)",
                   (RUN, PAGE, MARKER, "a" * 64, json.dumps({}), "a" * 64, NOW))
    before = _table_digest(path, _PRE_V11_TABLES)
    with closing(connect(path)) as db:
        migrate_workspace(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == WORKSPACE_VERSION == 11
        assert db.execute("SELECT COUNT(*) FROM notion_run_notes").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM notion_run_note_revisions").fetchone()[0] == 0
        # A migration never implies an import: no row, no job, no binding change.
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert _table_digest(path, _PRE_V11_TABLES) == before
    # Restart-idempotent, and both released versions stay supported.
    with closing(connect(path)) as db:
        migrate_workspace(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
    assert SUPPORTED_WORKSPACE_VERSIONS == (9, 10, 11)


def test_a_refresh_requires_a_ready_binding_and_an_acked_page_mapping(tmp_path):
    for index, (kwargs, expected) in enumerate((
        ({"enabled": False}, "Initialize the bound Notion run collection"),
        ({"collection_state": "QUEUED"}, "Initialize the bound Notion run collection"),
        ({"page_mapped": False}, "Mirror this run's Notion page"),
        ({"page_ack": False}, "Mirror this run's Notion page"),
    )):
        fixture = _fixture(tmp_path, name=f"gate-{index}", **kwargs)
        with pytest.raises(ConflictError) as error:
            fixture.service.refresh(run_id=fixture.run)
        assert expected in str(error.value)
        assert _jobs(fixture) == []
        assert fixture.transport.calls == []
        assert _row(fixture) is None
        assert fixture.service.status(fixture.run)["state"] == "OFF"


def test_a_refresh_coalesces_into_one_job_and_one_state_row(tmp_path):
    fixture = _fixture(tmp_path)
    first = fixture.service.refresh(run_id=fixture.run)
    second = fixture.service.refresh(run_id=fixture.run)
    assert first["job_id"] == second["job_id"]
    assert len(_jobs(fixture)) == 1
    assert first["state"] == "PENDING"
    assert fixture.transport.calls == []
    _run_job(fixture)
    assert fixture.service.status(fixture.run)["state"] == "IMPORTED"
    third = fixture.service.refresh(run_id=fixture.run)
    assert third["job_id"] != first["job_id"], "a settled job must not block a later refresh"
    assert len(_jobs(fixture)) == 2


def test_three_remote_edits_keep_every_observed_revision_and_page_bounded(tmp_path):
    fixture = _fixture(tmp_path, notes="edit one")
    fixture.transport.batch = [_read_remote(text="edit one"), _read_remote(text="edit two"),
                               _read_remote(text="edit three")]
    for _ in range(3):
        _refresh_once(fixture)
    revisions = _revisions(fixture)
    assert [item["text"] for item in revisions] == ["edit one", "edit two", "edit three"]
    assert [item["revision"] for item in revisions] == [1, 2, 3]
    assert all(item["complete"] and item["source"] == "text" for item in revisions)
    page = fixture.service.history(run_id=fixture.run, limit=2)
    assert [item["revision"] for item in page["revisions"]] == [1, 2]
    assert fixture.service.history(run_id=fixture.run, after_revision=2, limit=2)["revisions"][0]["revision"] == 3
    with pytest.raises(ValueError):
        fixture.service.history(run_id=fixture.run, limit=0)
    with pytest.raises(ValueError):
        fixture.service.history(run_id=fixture.run, limit=101)
    assert fixture.service.status(fixture.run)["current_revision"] == 3
    assert fixture.transport.only_reads()


def test_a_repeat_a_restart_and_a_page_edit_append_no_revision(tmp_path):
    fixture = _fixture(tmp_path, notes="stable human note")
    _refresh_once(fixture)
    digest = _row(fixture)["current_digest"]
    # The same value again, then a page edit that does not touch Notes at all.
    fixture.transport.batch = [
        _read_remote(text="stable human note"),
        _read_remote(text="stable human note", page_editor_id="other-editor",
                     page_last_edited_time="2027-01-01T00:00:00.000000+00:00"),
    ]
    _refresh_once(fixture)
    _refresh_once(fixture)
    # Control fields still move with the page, while no human revision is invented.
    assert _row(fixture)["page_editor_id"] == "other-editor"
    assert _row(fixture)["page_last_edited_time"] == "2027-01-01T00:00:00.000000+00:00"
    assert len(_revisions(fixture)) == 1
    # A coordinator restart over the same file repeats the same observation.
    restarted = _reopen(fixture, FakeNotesTransport())
    restarted.transport.batch = [_read_remote(text="stable human note", page_editor_id="other-editor",
                                              page_last_edited_time="2027-01-01T00:00:00.000000+00:00")]
    _refresh_once(restarted)
    assert len(_revisions(fixture)) == 1
    assert _row(fixture)["current_digest"] == digest
    assert fixture.service.status(fixture.run)["notes_author"] == "unknown"


def test_a_revert_is_recorded_as_a_new_revision_and_never_blocked(tmp_path):
    fixture = _fixture(tmp_path, notes="alpha")
    fixture.transport.batch = [_read_remote(text="alpha"), _read_remote(text="beta"),
                               _read_remote(text="alpha")]
    for _ in range(3):
        _refresh_once(fixture)
    assert [item["text"] for item in _revisions(fixture)] == ["alpha", "beta", "alpha"]
    assert fixture.service.status(fixture.run)["current_revision"] == 3


def test_a_complete_empty_value_clears_only_the_current_revision(tmp_path):
    fixture = _fixture(tmp_path, notes="human note to clear")
    fixture.transport.batch = [_read_remote(text="human note to clear"), _read_remote(text="")]
    _refresh_once(fixture)
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["current_source"] == "empty" and status["current_text"] == ""
    assert status["state"] == "IMPORTED" and status["current_complete"] is True
    assert [item["text"] for item in _revisions(fixture)] == ["human note to clear", ""]
    assert _row(fixture)["current_revision"] == 2


def test_a_missing_or_wrong_type_property_parks_and_never_reads_as_empty(tmp_path):
    fixture = _fixture(tmp_path)
    fixture.transport.batch = [_read_remote(present=False, property_type=None, text="")]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["state"] == "WAITING_USER"
    assert status["error_category"] == "NOTION_NOTES_PROPERTY_MISSING"
    assert status["required_action"] == notes_app.ACTION_PROPERTY_MISSING
    assert _revisions(fixture) == []

    wrong_type = _fixture(tmp_path, name="wrong-type")
    wrong_type.transport.batch = [_read_remote(property_type="title", text="team note")]
    _refresh_once(wrong_type)
    status = wrong_type.service.status(wrong_type.run)
    assert status["state"] == "WAITING_USER"
    assert status["error_category"] == "NOTION_NOTES_PROPERTY_TYPE"
    assert _revisions(wrong_type) == []


def test_partial_and_oversized_reads_never_replace_the_accepted_revision(tmp_path):
    fixture = _fixture(tmp_path, notes="complete accepted note")
    fixture.transport.batch = [
        _read_remote(text="complete accepted note"),
        _read_remote(text="complete accepted note truncated later", mentions=MENTION_LIMIT),
        _read_remote(text="x" * (MAX_NOTES_CHARS + 25)),
    ]
    _refresh_once(fixture)
    accepted = fixture.service.status(fixture.run)["current_text"]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["state"] == "STALE"
    assert status["current_text"] == accepted, "a partial read must keep the last complete revision"
    assert status["partial_reason"] == "NOTION_NOTES_MENTION_LIMIT"
    assert status["required_action"] == notes_app.ACTION_MENTION_LIMIT
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["current_text"] == accepted
    assert status["current_truncated"] is False
    assert status["partial_reason"] == "NOTION_NOTES_OVERSIZED"
    assert len(status["partial_text"]) == MAX_NOTES_CHARS
    revisions = _revisions(fixture)
    assert [item["complete"] for item in revisions] == [True, False, False]
    assert revisions[0]["mentions"] == 0 and revisions[1]["mentions"] == MENTION_LIMIT


def test_an_incomplete_first_read_is_never_an_authoritative_import(tmp_path):
    fixture = _fixture(tmp_path, notes="maybe incomplete")
    fixture.transport.behavior = None
    fixture.transport.batch = [_read_remote(text="maybe incomplete", provider_complete=False)]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["state"] == "WAITING_USER"
    assert status["current_revision"] is None and status["current_text"] is None
    assert status["partial_reason"] == "NOTION_NOTES_INCOMPLETE"
    assert len(_revisions(fixture)) == 1 and _revisions(fixture)[0]["complete"] is False


def test_the_mention_limit_and_unusable_values_are_exactly_bounded():
    complete = plan(_read_remote(text="note", mentions=MENTION_LIMIT - 1))[0]
    assert complete.complete is True and complete.truncated is False
    at_limit = plan(_read_remote(text="note", mentions=MENTION_LIMIT))[0]
    assert at_limit.complete is False and at_limit.partial_reason == "NOTION_NOTES_MENTION_LIMIT"
    malformed = plan(_read_remote(text="", provider_complete=False))
    assert malformed[0] is None and malformed[1] == "NOTION_NOTES_MALFORMED"
    redacted = plan(_read_remote(text=SECRET))[0]
    assert redacted.complete is True and "[redacted]" in redacted.text
    assert "sk-live-abcdefghijklmnopqrstuvwxyz012345" not in redacted.text
    exact = plan(_read_remote(text="y" * MAX_NOTES_CHARS))[0]
    assert exact.complete is True and exact.truncated is False and exact.text_chars == MAX_NOTES_CHARS
    over = plan(_read_remote(text="y" * (MAX_NOTES_CHARS + 1)))[0]
    assert over.complete is False and over.truncated is True
    # The digest covers the whole normalized value, not the stored excerpt: a
    # change past the displayed bound is still a new observation.
    long_a = plan(_read_remote(text="z" * MAX_NOTES_CHARS + "A"))[0]
    long_b = plan(_read_remote(text="z" * MAX_NOTES_CHARS + "B"))[0]
    assert long_a.text == long_b.text and long_a.digest != long_b.digest
    assert plan(_read_remote(text="a\r\nb"))[0].digest == plan(_read_remote(text="a\nb"))[0].digest


def test_a_secret_value_is_redacted_before_persist_and_residue_fails_closed(tmp_path, monkeypatch):
    fixture = _fixture(tmp_path)
    fixture.transport.batch = [_read_remote(text=f"deploy note {SECRET}")]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["state"] == "IMPORTED" and status["current_complete"] is True
    assert "[redacted]" in status["current_text"]
    assert "sk-live-abcdefghijklmnopqrstuvwxyz012345" not in fixture.path.read_bytes().decode("utf-8", "ignore")

    unsafe = _fixture(tmp_path, name="unsafe")
    monkeypatch.setattr(logs_app, "_has_sensitive_field", lambda value: True)
    unsafe.transport.batch = [_read_remote(text="residual credential value")]
    _refresh_once(unsafe)
    status = unsafe.service.status(unsafe.run)
    assert status["state"] == "WAITING_USER" and status["error_category"] == "NOTION_NOTES_UNSAFE"
    assert status["required_action"] == notes_app.ACTION_UNSAFE
    assert _revisions(unsafe) == []
    assert "residual credential value" not in unsafe.path.read_bytes().decode("utf-8", "ignore")


def test_local_and_remote_changes_set_a_durable_conflict_with_both_baselines(tmp_path):
    fixture = _fixture(tmp_path, notes="remote one")
    fixture.transport.batch = [
        _read_remote(text="remote one"), _read_remote(text="remote two"),
        _read_remote(text="remote two"),
    ]
    _refresh_once(fixture)
    baseline = _row(fixture)["baseline_platform_revision"]
    assert _row(fixture)["conflict"] == 0
    _platform_note(fixture, "local note added")
    _refresh_once(fixture)
    row = _row(fixture)
    refs = json.loads(row["conflict_refs"])
    assert row["conflict"] == 1
    assert refs["kind"] == "edited_in_both_places"
    assert (refs["remote_before"], refs["remote_after"]) == (1, 2)
    assert refs["platform_before"] == baseline
    assert refs["platform_after"] != baseline
    # The record is durable: it is not recomputed to false once the baseline moved.
    _refresh_once(fixture)
    assert _row(fixture)["conflict"] == 1
    assert json.loads(_row(fixture)["conflict_refs"])["observed_at"] == refs["observed_at"]
    status = fixture.service.status(fixture.run)
    assert status["conflict"]["remote_after"] == 2 and status["conflict"]["platform_before"] == baseline
    assert [item["text"] for item in _revisions(fixture)] == ["remote one", "remote two"]


def test_a_local_only_change_reports_no_notion_change_and_keeps_both_texts(tmp_path):
    fixture = _fixture(tmp_path, notes="shared text")
    fixture.transport.batch = [_read_remote(text="shared text"), _read_remote(text="shared text")]
    _refresh_once(fixture)
    _platform_comment(fixture, "platform-side discussion")
    before = fixture.service.status(fixture.run)
    assert before["platform_changed_since_observation"] is True
    assert before["conflict"] is None
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["conflict"] is None
    assert status["current_text"] == "shared text"
    assert len(_revisions(fixture)) == 1, "an unchanged remote value is not a Notion change"
    assert _row(fixture)["conflict"] == 0
    with closing(connect(fixture.path)) as db:
        body = json.loads(db.execute("SELECT payload FROM comments").fetchone()["payload"])["body"]
    assert body == "platform-side discussion"


def test_a_stale_lease_changed_binding_or_moved_page_cannot_advance_a_revision(tmp_path):
    for mutation, parameters in (
        ("UPDATE jobs SET lease_token='replaced' WHERE id=(SELECT id FROM jobs WHERE kind=? LIMIT 1)",
         (notes_app.KIND,)),
        ("UPDATE notion_mirror SET binding_version=2 WHERE singleton=1", ()),
        ("UPDATE notion_mirror SET enabled=0 WHERE singleton=1", ()),
        ("UPDATE notion_run_mirrors SET remote_page_id='9ed281b5-5ea0-8196-b28e-f480fc93c926'", ()),
    ):
        fixture = _fixture(tmp_path, name="fence-" + hashlib.sha256(str(mutation).encode()).hexdigest()[:8])
        fixture.transport.hooks = [lambda fixture=fixture, mutation=mutation, parameters=parameters: (
            _mutate(fixture, mutation, parameters))]
        fixture.service.refresh(run_id=fixture.run)
        job, outcome = _run_job(fixture)
        assert outcome.category == "" and outcome.retry is False
        assert len(fixture.transport.read_calls) <= 1
        assert _revisions(fixture) == []
        row = _row(fixture)
        assert row is None or row["current_revision"] is None
    # The mid-flight case: the fence is re-proved after the read, before any write.
    fixture = _fixture(tmp_path, name="mid-flight")
    fixture.transport.hooks = [lambda: _mutate(fixture, "UPDATE notion_mirror SET binding_version=2 "
                                                         "WHERE singleton=1")]
    fixture.service.refresh(run_id=fixture.run)
    _run_job(fixture)
    assert len(fixture.transport.read_calls) == 1
    assert _revisions(fixture) == []
    row = _row(fixture)
    assert row is not None and row["current_revision"] is None and row["state"] == "RUNNING"


def _mutate(fixture, statement, parameters=()):
    with closing(connect(fixture.path)) as db:
        db.execute(statement, parameters)


def test_a_revoked_lease_after_the_read_leaves_the_state_untouched(tmp_path):
    fixture = _fixture(tmp_path)
    fixture.transport.hooks = [lambda: _mutate(
        fixture, "UPDATE jobs SET leased_until='2000-01-01T00:00:00.000000+00:00' WHERE kind=?",
        (notes_app.KIND,))]
    fixture.service.refresh(run_id=fixture.run)
    job, outcome = _run_job(fixture)
    assert job is not None and outcome.category == ""
    assert _revisions(fixture) == []
    row = _row(fixture)
    assert row["current_revision"] is None and row["state"] == "RUNNING" and row["job_id"] == job.id


def test_provider_failures_park_or_defer_without_a_fake_revision(tmp_path):
    for behavior, state, category, retry in (
        ("forbidden", "WAITING_USER", "NOTION_FORBIDDEN", False),
        ("not_found", "WAITING_USER", "NOTION_NOT_FOUND", False),
        ("identity", "WAITING_USER", "NOTION_NOTES_PAGE_IDENTITY", False),
        ("malformed_response", "ERROR", "NOTION_INVALID_RESPONSE", False),
        ("timeout", "PENDING", "NOTION_TIMEOUT", True),
        ("rate_limited", "PENDING", "NOTION_RATE_LIMITED", True),
        ("overload", "PENDING", "NOTION_UNAVAILABLE", True),
    ):
        fixture = _fixture(tmp_path, name=behavior)
        fixture.transport.behavior = behavior
        fixture.service.refresh(run_id=fixture.run)
        job, outcome = _run_job(fixture)
        row = _row(fixture)
        assert row["state"] == state, behavior
        assert row["error_category"] == category
        assert outcome.retry is retry
        if retry:
            assert outcome.retry_after_seconds == (7 if behavior == "rate_limited" else None)
            assert row["required_action"] is None
        else:
            assert row["required_action"], "a parked failure needs an explicit action"
        assert _revisions(fixture) == []
        assert _row(fixture)["current_revision"] is None
        assert fixture.transport.only_reads()


def test_a_retry_never_writes_a_revision_and_the_third_attempt_is_the_last(tmp_path):
    fixture = _fixture(tmp_path)
    fixture.service.refresh(run_id=fixture.run)
    outcomes = []
    for _ in range(3):
        with closing(connect(fixture.path)) as db:
            db.execute("UPDATE jobs SET state='pending',available_at=? WHERE kind=?",
                       ("2000-01-01T00:00:00.000000+00:00", notes_app.KIND))
        fixture.transport.behavior = "timeout"
        _, outcome = _run_job(fixture)
        outcomes.append(outcome.retry)
    assert outcomes == [True, True, True]
    assert _revisions(fixture) == []
    row = _row(fixture)
    assert row["state"] == "PENDING" and row["current_revision"] is None
    assert len(fixture.transport.read_calls) == 3
    with closing(connect(fixture.path)) as db:
        job = db.execute("SELECT state,attempts FROM jobs WHERE kind=?", (notes_app.KIND,)).fetchone()
    assert job["attempts"] == 3 and job["state"] == "failed", "the released queue bounds this at three attempts"
    assert fixture.jobs.dequeue(kind=notes_app.KIND) is None


def test_cached_reads_write_nothing_and_call_no_provider(tmp_path):
    fixture = _fixture(tmp_path, notes="imported human note")
    _refresh_once(fixture)
    before = _execution_digest(fixture)
    calls = len(fixture.transport.calls)
    state_before = _row(fixture)["updated_at"]
    status = fixture.service.status(fixture.run)
    history = fixture.service.history(run_id=fixture.run)
    assert status["current_text"] == "imported human note" and status["notes_author"] == "unknown"
    assert status["page_editor_id"] == "user-page-editor"
    assert history["revisions"][0]["text"] == "imported human note"
    assert len(fixture.transport.calls) == calls, "a cached read may not call the provider"
    assert _row(fixture)["updated_at"] == state_before
    assert _execution_digest(fixture) == before


def test_an_import_never_touches_the_run_execution_record_or_another_workspace(tmp_path):
    fixture = _fixture(tmp_path, run_notes="platform launch note", notes="team note")
    before = _execution_digest(fixture)
    _refresh_once(fixture)
    assert _execution_digest(fixture) == before
    assert fixture.service.status(fixture.run)["current_text"] == "team note"
    with closing(connect(fixture.path)) as db:
        payload = json.loads(db.execute("SELECT payload FROM runs").fetchone()["payload"])
    assert payload["notes"] == "platform launch note"


# --- P2: the concrete transport read, its identity pins and its bounds --------
#
# The HTTP boundary is stubbed, never called: every case below exercises the real
# adapter's validation and projection over a local fixture body.

PAGE_BODY = {
    "object": "page", "id": PAGE,
    "parent": {"type": "data_source_id", "data_source_id": DS},
    "properties": {
        "AI Lab Run ID": {"type": "rich_text", "rich_text": [{"plain_text": RUN}]},
        "AI Lab Create Marker": {"type": "rich_text", "rich_text": [{"plain_text": MARKER}]},
        "Notes": {"type": "rich_text", "rich_text": [{"plain_text": "human note"}]},
    },
    "last_edited_time": NOW, "last_edited_by": {"id": "user-page-editor"},
}


def _page_body(**overrides):
    body = json.loads(json.dumps(PAGE_BODY))
    for key, value in overrides.items():
        if key in ("id", "object", "in_trash", "is_archived", "request_status"):
            body[key] = value
        elif key == "parent":
            body["parent"] = value
        elif key == "notes_rich_text":
            body["properties"]["Notes"] = {"type": "rich_text", "rich_text": value}
        elif key == "notes_has_more":
            body["properties"]["Notes"]["has_more"] = value
        elif key == "notes_request_status":
            body["properties"]["Notes"]["request_status"] = value
        elif key == "notes_title":
            body["properties"]["Notes"] = {"type": "title", "title": value}
        elif key == "run_rich_text":
            body["properties"]["AI Lab Run ID"] = {"type": "rich_text", "rich_text": value}
        elif key == "marker":
            body["properties"]["AI Lab Create Marker"] = value
        elif key == "drop_notes":
            body["properties"].pop("Notes", None)
        else:
            body[key] = value
    return body


class StubNotesTransport(NotionHttpTransport):
    """The real adapter with its one HTTP boundary replaced by a recorder."""

    def __init__(self, body):
        super().__init__("stub-token-never-used", timeout_seconds=0.01)
        self.body = body
        self.requests = []

    def _request(self, method, path, body=None):
        self.requests.append((method, path, body))
        return self.body


def _expected():
    return NotesIdentity(run_id=RUN, marker=MARKER, data_source_id=DS)


def test_the_transport_reads_only_the_mapped_page_and_projects_the_notes_value():
    transport = StubNotesTransport(_page_body())
    with transport.job_scope(5.0):
        remote = transport.get_run_notes(PAGE, expected=_expected())
    assert transport.requests == [("GET", f"/pages/{PAGE}", None)], "one read, and no upstream write"
    assert remote.page_id == PAGE and remote.parent_data_source_id == DS
    assert remote.present is True and remote.property_type == "rich_text"
    assert remote.text == "human note" and remote.mentions == 0
    assert remote.provider_complete is True and remote.provider_incomplete_reason is None
    assert remote.page_editor_id == "user-page-editor" and remote.page_last_edited_time == NOW


@pytest.mark.parametrize("overrides, category", [
    ({"id": "9ed281b5-5ea0-8196-b28e-f480fc93c926"}, "NOTION_NOTES_PAGE_IDENTITY"),
    ({"object": "database"}, "NOTION_NOTES_PAGE_IDENTITY"),
    ({"parent": {"type": "page_id", "page_id": PARENT}}, "NOTION_NOTES_PAGE_UNREADABLE"),
    ({"parent": {"type": "data_source_id", "data_source_id": "9ed281b5-5ea0-8196-b28e-f480fc93c926"}},
     "NOTION_NOTES_PAGE_IDENTITY"),
    ({"run_rich_text": [{"plain_text": "run_other"}]}, "NOTION_NOTES_PAGE_IDENTITY"),
    ({"marker": {"type": "rich_text", "rich_text": [{"plain_text": "ailab:run:other:marker"}]}},
     "NOTION_NOTES_PAGE_IDENTITY"),
    ({"in_trash": True}, "NOTION_NOTES_PAGE_UNREADABLE"),
    ({"is_archived": True}, "NOTION_NOTES_PAGE_UNREADABLE"),
])
def test_the_transport_refuses_a_page_that_is_not_this_runs_mapped_page(overrides, category):
    transport = StubNotesTransport(_page_body(**overrides))
    with transport.job_scope(5.0):
        with pytest.raises(NotionTransportError) as error:
            transport.get_run_notes(PAGE, expected=_expected())
    assert error.value.category == category
    assert all(method == "GET" for method, _, _ in transport.requests)


@pytest.mark.parametrize("body", [{}, None, {"object": "page"}, {"id": PAGE}])
def test_the_transport_never_treats_an_unreadable_body_as_notes(body):
    transport = StubNotesTransport(body)
    with transport.job_scope(5.0):
        with pytest.raises(NotionTransportError) as error:
            transport.get_run_notes(PAGE, expected=_expected())
    assert error.value.category == "NOTION_NOTES_PAGE_UNVERIFIED"


def test_the_transport_reports_the_mention_limit_and_unusable_values():
    def read(overrides):
        transport = StubNotesTransport(_page_body(**overrides))
        with transport.job_scope(5.0):
            return transport.get_run_notes(PAGE, expected=_expected())

    at_limit = read({"notes_rich_text": [{"type": "mention", "plain_text": f"@user{index}"}
                                         for index in range(MENTION_LIMIT)]})
    assert at_limit.mentions == MENTION_LIMIT
    assert at_limit.provider_complete is False
    assert at_limit.provider_incomplete_reason == "NOTION_NOTES_MENTION_LIMIT"
    under = read({"notes_rich_text": [{"type": "mention", "plain_text": "@user"}]
                  + [{"plain_text": "note"}]})
    assert under.mentions == 1 and under.provider_complete is True
    incomplete = read({"request_status": {"type": "incomplete"}})
    assert incomplete.provider_complete is False
    assert incomplete.provider_incomplete_reason == "NOTION_NOTES_INCOMPLETE"
    malformed = read({"notes_rich_text": [{"type": "text"}]})
    assert malformed.provider_complete is False
    assert malformed.provider_incomplete_reason == "NOTION_NOTES_MALFORMED"
    wrong_shape = read({"notes_rich_text": "not a list"})
    assert wrong_shape.provider_incomplete_reason == "NOTION_NOTES_MALFORMED"
    missing = read({"drop_notes": True})
    assert missing.present is False and missing.property_type is None and missing.text == ""
    assert missing.provider_complete is True, "an absent property is a refusal, not a truncation"
    wrong_type = read({"notes_title": {"type": "title", "title": [{"plain_text": "team"}]}})
    assert wrong_type.present is True and wrong_type.property_type == "title" and wrong_type.text == ""
    fallback = read({"notes_rich_text": [{"text": {"content": "from the documented fallback"}}]})
    assert fallback.text == "from the documented fallback" and fallback.provider_complete is True


def test_the_notes_kind_is_composed_onto_the_same_lane_and_unknown_kinds_still_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3", notion_api_token="stub-token"))
    try:
        platform.initialize()
        platform.scheduler.stop()
        workspace = platform.workspaces.create(name="notes-wiring", slug="notes-wiring", actor_id="local-user")
        platform.catalog.provision(workspace.id)
        runtime = platform.workspace(workspace.id)
        assert notes_app.KIND in bootstrap_module._NOTION_JOB_KINDS
        assert bootstrap_module.Platform._notion_service(runtime, notes_app.KIND) is runtime.notion_notes
        assert runtime.notion_notes.workspace_id == workspace.id
        assert runtime.notion_notes.store.session is runtime.session
        assert runtime.notion_notes.store.jobs is runtime.jobs
        assert runtime.notion_notes.transport is platform.notion_transport
        assert runtime.notion_notes.transport is runtime.notion_logs.transport
        assert bootstrap_module.Platform._notion_service(runtime, "notion.unknown.kind") is None
        assert bootstrap_module.Platform._notion_service(
            runtime, "notion.logs.sync") is runtime.notion_logs
        # The notes service declares no provider write: its transport protocol is
        # the two read methods only.
        assert not hasattr(runtime.notion_notes, "write")
        assert [name for name in vars(NotionNotesService) if not name.startswith("_")] == [
            "status", "history", "refresh", "process_job"]
    finally:
        platform.close()


class _EmptyInventory:
    def list(self):
        return []


# --- P3: typed API, roles, workspace scope, lane and CLI parity ---------------
#
# The app runs through its own `TestClient` pattern in shared mode: the configured
# HTTPS origin as `base_url` and a loopback client address, exactly like the
# released Tailscale suites. No provider is contacted; the platform's transport is
# a local fixture.

ALLOWED = ("coordinator@example.com", "wsowner@example.com", "member@example.com",
           "viewer@example.com", "outsider@example.com")
COORD_LOGIN, WS_OWNER, MEMBER, VIEWER, OUTSIDER = ALLOWED
COORD_ID = tailscale_actor_id(COORD_LOGIN)
PUBLIC = "https://qa-coordinator.example.ts.net"
TOKEN = "fixture-notion-token-not-real-000000"
EXECUTION = {
    "notebook_type": "Processing", "source_sha256": "a" * 64, "data_path_sha256": "b" * 64,
    "evaluation": {"metric": "processed_value", "synthetic_data_policy": "fixture-generated"},
}


@dataclass
class ApiFixture:
    platform: Platform
    workspace_id: str
    other_workspace: str
    run_id: str
    other_run: str
    app: object
    transport: FakeNotesTransport

    @property
    def runtime(self):
        return self.platform.workspace(self.workspace_id)

    def bind(self, *, enabled=True, collection_state="READY"):
        session = self.runtime.session
        with session.transaction(), session.connection() as db:
            db.execute("DELETE FROM notion_mirror")
            db.execute(
                "INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                "data_source_id) VALUES(1,?,1,?,?,?)",
                (1 if enabled else 0, PARENT, collection_state, DS))

    def map_run(self, run_id, *, create_state="ACK"):
        session = self.runtime.session
        with session.transaction(), session.connection() as db:
            db.execute(
                "INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,?,1,?,?,1,?,'SYNCED',?)",
                (run_id, PAGE, f"ailab:run:{self.workspace_id}:{run_id}", create_state,
                 "a" * 64, json.dumps({}), "a" * 64, NOW))

    def import_once(self, text="imported team note"):
        """Drive one real import through the durable queue, without the lane."""
        self.transport.batch = [_read_remote(text=text)]
        self.runtime.notion_notes.refresh(run_id=self.run_id, actor_id=COORD_ID)
        job = self.runtime.jobs.dequeue(kind=notes_app.KIND)
        assert job is not None
        outcome = self.runtime.notion_notes.process_job(job)
        self.runtime.jobs.ack(job)
        return outcome


def _launch_run(platform, workspace_id, *, actor_id=COORD_ID):
    runtime = platform.workspace(workspace_id)
    experiment = runtime.experiments.create(workspace_id=workspace_id, name="baseline", objective="score",
                                            actor_id=actor_id)
    runtime.experiments.attach_code(experiment.id, code_ref="abc123", notebook_path="fixture.ipynb",
                                    actor_id=actor_id)
    run = runtime.runs.launch(experiment.id, provider="local", actor_id=actor_id, execution_spec=EXECUTION)
    submit = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    if submit is not None:
        runtime.jobs.ack(submit)
    return run.id


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(
        catalog_path=tmp_path / "catalog.sqlite3", notion_api_token=TOKEN, auth_mode="tailscale",
        tailscale_allowed_logins=ALLOWED, tailscale_owner_login=COORD_LOGIN, public_url=PUBLIC))
    transport = FakeNotesTransport()
    # The local fixture is installed before any runtime is derived, so every
    # service and the lane share it and no real provider call is possible.
    platform.notion_transport = transport
    platform.initialize()
    platform.scheduler.stop()
    main = platform.workspaces.create(name="notes", slug="notes", actor_id=COORD_ID)
    platform.catalog.provision(main.id)
    platform.catalog.add_owner_membership(main.id, tailscale_actor_id(WS_OWNER))
    platform.catalog.grant(main.id, COORD_ID, tailscale_actor_id(MEMBER), "member")
    platform.catalog.grant(main.id, COORD_ID, tailscale_actor_id(VIEWER), "viewer")
    other = platform.workspaces.create(name="other", slug="other", actor_id=COORD_ID)
    platform.catalog.provision(other.id)
    fixture = ApiFixture(platform, main.id, other.id, _launch_run(platform, main.id),
                         _launch_run(platform, other.id), create_app(platform=platform), transport)
    try:
        yield fixture
    finally:
        platform.close()


@contextmanager
def _as(fixture, login, *, headers=None):
    with TestClient(fixture.app, base_url=PUBLIC, client=("127.0.0.1", 50000),
                    headers={"tailscale-user-login": login, **(headers or {})}) as client:
        yield client


def _notes_path(fixture, run_id, suffix=""):
    return f"/v1/workspaces/{fixture.workspace_id}/runs/{run_id}/notion/notes{suffix}"


def _job_rows(fixture, kind=notes_app.KIND):
    session = fixture.runtime.session
    with session.connection() as db:
        return db.execute("SELECT id,state,attempts,payload FROM jobs WHERE kind=? ORDER BY id", (kind,)).fetchall()


def _execution_rows(fixture):
    session = fixture.runtime.session
    with session.connection() as db:
        runs = db.execute("SELECT id,status,version,payload FROM runs ORDER BY id").fetchall()
        comments = db.execute("SELECT id,payload FROM comments ORDER BY id").fetchall()
    return json.dumps([[tuple(row) for row in runs], [tuple(row) for row in comments]], sort_keys=True)


def test_the_api_serves_cached_team_notes_to_every_authorized_role_without_a_call(api):
    api.bind()
    api.map_run(api.run_id)
    api.import_once("release decision: keep the seed")
    calls = len(api.transport.calls)
    execution = _execution_rows(api)
    jobs = len(_job_rows(api))

    for login in (WS_OWNER, MEMBER, VIEWER, COORD_LOGIN):
        with _as(api, login) as client:
            response = client.get(_notes_path(api, api.run_id))
            assert response.status_code == 200, login
            body = response.json()
            assert body["state"] == "IMPORTED" and body["current_text"] == "release decision: keep the seed"
            assert body["notes_author"] == "unknown" and body["page_editor_id"] == "user-page-editor"
            assert body["enabled"] is True and body["remote_page_id"] == PAGE
            assert "platform_revision" not in json.dumps(body)
            history = client.get(_notes_path(api, api.run_id, "/history")).json()
            assert [item["revision"] for item in history["revisions"]] == [1]
            assert history["revisions"][0]["text"] == "release decision: keep the seed"
            assert "digest" not in json.dumps(history)
            assert client.get(_notes_path(api, api.run_id, "/history?limit=0")).status_code == 422
            assert client.get(_notes_path(api, api.run_id, "/history?limit=101")).status_code == 422
            assert client.get(_notes_path(api, api.run_id, "/history?after_revision=-1")).status_code == 422
    assert len(api.transport.calls) == calls, "a cached read never contacts the provider"
    assert len(_job_rows(api)) == jobs, "a cached read never queues a job"
    assert _execution_rows(api) == execution, "a cached read never writes"

    with _as(api, OUTSIDER) as client:
        # A workspace this actor cannot see is indistinguishable from a missing one.
        assert client.get(_notes_path(api, api.run_id)).status_code == 404
        assert client.get(_notes_path(api, api.run_id, "/history")).status_code == 404
        assert client.post(_notes_path(api, api.run_id, "/refresh")).status_code == 404
    assert len(api.transport.calls) == calls
    assert len(_job_rows(api)) == jobs


def test_the_api_queues_a_refresh_only_for_an_owner_and_coalesces_it(api):
    api.bind()
    api.map_run(api.run_id)
    for login in (MEMBER, VIEWER):
        with _as(api, login) as client:
            assert client.post(_notes_path(api, api.run_id, "/refresh")).status_code == 403, login
    with _as(api, OUTSIDER) as client:
        assert client.post(_notes_path(api, api.run_id, "/refresh")).status_code == 404
    assert _job_rows(api) == []
    assert api.transport.calls == []

    with _as(api, COORD_LOGIN) as client:
        first = client.post(_notes_path(api, api.run_id, "/refresh"))
        assert first.status_code == 202
        body = first.json()
        assert body["state"] == "PENDING" and body["job_id"]
        second = client.post(_notes_path(api, api.run_id, "/refresh"))
        assert second.status_code == 202 and second.json()["job_id"] == body["job_id"]
        assert len(_job_rows(api)) == 1
        assert client.post(_notes_path(api, api.run_id, "/refresh"), json={"run_id": "other"}).status_code == 400
    assert len(_job_rows(api)) == 1, "a refused body queues nothing"
    assert api.transport.calls == [], "queueing performs no provider read"

    with _as(api, WS_OWNER) as client:
        # A workspace owner who is not the coordinator owner may read, not queue.
        assert client.get(_notes_path(api, api.run_id)).status_code == 200
        assert client.post(_notes_path(api, api.run_id, "/refresh")).status_code == 403
    assert len(_job_rows(api)) == 1


def test_the_api_refuses_cross_workspace_and_unknown_runs_and_unmapped_refreshes(api):
    api.bind()
    with _as(api, COORD_LOGIN) as client:
        assert client.get(_notes_path(api, api.other_run)).status_code == 404
        assert client.get(_notes_path(api, api.run_id)).status_code == 200
        assert client.get(_notes_path(api, "run_" + "9" * 32)).status_code == 404
        # A known run in this workspace whose page is not mapped refuses with an
        # explicit conflict, queues nothing and reads nothing.
        refused = client.post(_notes_path(api, api.run_id, "/refresh"))
        assert refused.status_code == 409
        assert "Mirror this run's Notion page" in refused.text, "the conflict names the missing step"
        assert client.get(_notes_path(api, api.run_id)).json()["state"] == "OFF"
        # The other workspace's own run is readable there and carries no import.
        other = f"/v1/workspaces/{api.other_workspace}/runs/{api.other_run}/notion/notes"
        assert client.get(other).status_code == 200
        assert client.post(other + "/refresh").status_code == 409
    assert _job_rows(api) == []
    assert api.transport.calls == []


def test_the_lane_serves_a_notes_job_and_a_failing_import_never_blocks_the_runner(api):
    api.bind()
    api.map_run(api.run_id)
    transport = api.transport
    transport.batch = [_read_remote(text="lane-imported note")]
    api.runtime.notion_notes.refresh(run_id=api.run_id, actor_id=COORD_ID)
    api.platform._dispatch_jobs()
    worker = api.platform._notion_worker
    if worker is not None:
        worker.join(timeout=20.0)
        assert not worker.is_alive()
    assert len(transport.read_calls) == 1
    assert transport.only_reads(), "the lane performed no upstream write"
    row = api.runtime.notion_notes.status(api.run_id)
    assert row["state"] == "IMPORTED" and row["current_text"] == "lane-imported note"
    assert [item["state"] for item in _job_rows(api)] == ["done"]

    # A failing import (retryable outage) must not stop another job or the runner.
    execution = _execution_rows(api)
    transport.behavior = "overload"
    api.runtime.notion_notes.refresh(run_id=api.run_id, actor_id=COORD_ID)
    submitted = _launch_run(api.platform, api.workspace_id)
    api.platform._dispatch_jobs()
    worker = api.platform._notion_worker
    if worker is not None:
        worker.join(timeout=20.0)
        assert not worker.is_alive()
    states = [item["state"] for item in _job_rows(api)]
    assert states.count("done") == 1 and "pending" in states, "the outage is retried, not fatal"
    assert any(item["state"] == "done" for item in _job_rows(api, kind="run.submit")), \
        "the runner's own queue keeps moving while the notes import fails"
    assert api.runtime.notion_notes.status(api.run_id)["current_text"] == "lane-imported note"
    with api.runtime.session.connection() as db:
        status = db.execute("SELECT status FROM runs WHERE id=?", (submitted,)).fetchone()["status"]
    assert status in ("QUEUED", "RUNNING", "SUCCEEDED")
    assert _execution_rows(api).count('"notes"') == execution.count('"notes"')


def test_a_queued_import_is_refused_when_the_requesting_owner_loses_access(api):
    """Owner captured when queued, re-checked in the lane before any provider I/O."""
    api.bind()
    api.map_run(api.run_id)
    with _as(api, COORD_LOGIN) as client:
        assert client.post(_notes_path(api, api.run_id, "/refresh")).status_code == 202
    job = _job_rows(api)[0]
    assert json.loads(job["payload"])["actor_id"] == COORD_ID, "the requester is captured server-side"

    # Revoked while the import is still queued: no provider read, no revision.
    with closing(api.platform.catalog._connect()) as db:
        db.execute("DELETE FROM workspace_members WHERE workspace_id=? AND user_id=?",
                   (api.workspace_id, COORD_ID))
        db.commit()
    api.platform._dispatch_jobs()
    worker = api.platform._notion_worker
    if worker is not None:
        worker.join(timeout=20.0)
        assert not worker.is_alive()
    assert api.transport.calls == [], "a revoked requester never reaches the provider"
    assert api.transport.read_calls == []
    row = api.runtime.notion_notes.status(api.run_id)
    assert row["state"] == "WAITING_USER"
    assert row["error_category"] == "NOTION_NOTES_ACTOR_REVOKED"
    assert row["required_action"] == notes_app.ACTION_ACTOR_REVOKED
    assert row["current_revision"] is None and row["current_text"] is None
    assert api.runtime.notion_notes.history(api.run_id)["revisions"] == []
    assert [item["state"] for item in _job_rows(api)] == ["done"]

    # A probe for a workspace the actor never owned, and an unusable probe, are refusals.
    platform = api.platform
    probe = platform._notion_owner_probe(api.workspace_id)
    assert probe(COORD_ID) is False and probe("") is False and probe(None) is False
    assert probe(tailscale_actor_id(MEMBER)) is False
    assert platform._notion_owner_probe("ws_missing")(COORD_ID) is False


def test_the_cached_api_projection_carries_exactly_the_service_allowlist(api):
    """The route cannot drift into echoing a stored digest or a raw conflict body."""
    api.bind()
    api.map_run(api.run_id)
    api.import_once("allowlist check")
    with _as(api, COORD_LOGIN) as client:
        body = client.get(_notes_path(api, api.run_id)).json()
        history = client.get(_notes_path(api, api.run_id, "/history")).json()
    assert sorted(body) == sorted(set(main_module._NOTION_NOTES_STATUS_FIELDS))
    assert set(body) <= set(notes_app.STATUS_FIELDS) | {"job_id"}
    assert sorted(history) == ["after_revision", "limit", "revisions", "run_id"]
    for revision in history["revisions"]:
        # The run id stays on the envelope; a revision carries only its own fields.
        assert sorted(revision) == sorted(set(main_module._NOTION_NOTES_REVISION_FIELDS))
        assert set(revision) <= set(notes_app.REVISION_FIELDS)
    assert not {"digest", "platform_revision", "baseline_revision", "conflict_refs"} & set(body)
    assert "digest" not in json.dumps(history)


def test_the_read_only_notes_layers_import_no_http_sql_or_vendor_client():
    """The contract and the semantics stay pure: no HTTP, SQL, filesystem or vendor SDK.

    Only the infrastructure adapter may speak HTTP, and only the SQLite store may
    speak SQL; this test pins that split for the notes slice so a future edit
    cannot quietly move a transport or a query into the application layer.
    """
    forbidden = ("import httpx", "import requests", "import sqlite3", "from sqlite3",
                 "import urllib", "from urllib", "import http.client", "notion_client",
                 "import socket", "import subprocess")
    for module in (notes_ports, notes_app):
        source = Path(inspect.getsourcefile(module)).read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, (module.__name__, token)
    application = Path(inspect.getsourcefile(notes_app)).read_text(encoding="utf-8")
    # The application layer may take stdlib helpers and the platform's own
    # contracts, and nothing else: no vendor SDK, no HTTP client, no DB driver.
    roots = set()
    for node in ast.walk(ast.parse(application)):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"datetime", "hashlib", "json", "agent_platform"}, roots
    adapter = Path(inspect.getsourcefile(NotionHttpTransport)).read_text(encoding="utf-8")
    assert "import httpx" in adapter, "the HTTP boundary stays in infrastructure"


# --- Review corrections: observed dedup, actor, fences, shapes, cost, handles --


def _partial_read(**overrides):
    """One provider read the response itself declares as not complete."""
    fields = dict(text="", mentions=MENTION_LIMIT, provider_complete=False,
                  provider_incomplete_reason="NOTION_NOTES_MENTION_LIMIT")
    fields.update(overrides)
    return _read_remote(**fields)


def test_a_repeated_partial_observation_appends_exactly_one_diagnostic(tmp_path):
    """The same partial value observed again, before or after a restart, is one entry."""
    fixture = _fixture(tmp_path)
    fixture.transport.batch = [_partial_read()]
    _refresh_once(fixture)
    fixture.transport.batch = [_partial_read()]
    _refresh_once(fixture)
    fixture = _reopen(fixture)
    fixture.transport.batch = [_partial_read()]
    _refresh_once(fixture)

    revisions = _revisions(fixture)
    assert [item["source"] for item in revisions] == ["diagnostic"], \
        "a repeat of the identical partial value is not a new observation"
    assert revisions[0]["complete"] is False
    assert revisions[0]["partial_reason"] == "NOTION_NOTES_MENTION_LIMIT"
    state = fixture.service.status(fixture.run)
    assert state["state"] == "WAITING_USER" and state["current_revision"] is None
    assert state["current_text"] is None and state["partial_revision"] == 1
    assert state["partial_text"] == ""


def test_a_partial_after_an_accepted_value_appends_once_and_never_replaces_it(tmp_path):
    fixture = _fixture(tmp_path, notes="accepted text")
    _refresh_once(fixture)
    fixture.transport.batch = [_partial_read(), _partial_read()]
    _refresh_once(fixture)
    _refresh_once(fixture)
    fixture = _reopen(fixture)
    fixture.transport.batch = [_partial_read()]
    _refresh_once(fixture)

    revisions = _revisions(fixture)
    assert [item["source"] for item in revisions] == ["text", "diagnostic"], \
        "the accepted revision and one labelled diagnostic, and nothing more"
    state = fixture.service.status(fixture.run)
    assert state["current_revision"] == 1 and state["current_text"] == "accepted text"
    assert state["current_complete"] is True and state["state"] == "STALE"
    assert state["partial_revision"] == 2
    assert _row(fixture)["current_revision"] == 1, "the last good value stays accepted"


def test_a_complete_revert_and_a_partial_transition_are_both_recorded(tmp_path):
    """A revert is a genuine observation, and no global digest rule may block it."""
    fixture = _fixture(tmp_path, notes="value A")
    _refresh_once(fixture)
    fixture.transport.batch = [_partial_read(text="value A",
                                             provider_incomplete_reason="NOTION_NOTES_INCOMPLETE")]
    _refresh_once(fixture)
    fixture.transport.batch = [_read_remote(text="value A")]
    _refresh_once(fixture)
    fixture.transport.batch = [_read_remote(text="value A")]
    _refresh_once(fixture)

    revisions = _revisions(fixture)
    assert [item["source"] for item in revisions] == ["text", "diagnostic", "text"]
    assert revisions[1]["partial_reason"] == "NOTION_NOTES_INCOMPLETE"
    assert revisions[1]["text"] == "value A", "the partial read keeps its labelled excerpt"
    with closing(connect(fixture.path)) as db:
        stored = db.execute(
            "SELECT revision,source,digest FROM notion_run_note_revisions WHERE binding_version=1 "
            "AND local_run_id=? ORDER BY revision", (fixture.run,)).fetchall()
    assert stored[0]["digest"] == stored[2]["digest"], "the revert is stored, not deduplicated away"
    assert len({row["digest"] for row in stored}) == 2
    assert [row["revision"] for row in stored] == [1, 2, 3], "one entry per real transition"
    state = fixture.service.status(fixture.run)
    assert state["current_revision"] == 3 and state["current_text"] == "value A"
    assert state["state"] == "IMPORTED" and state["partial_revision"] == 2


def test_an_explicit_partial_declaration_is_never_accepted_as_complete(tmp_path):
    """`has_more` and a property-level `incomplete` are honoured in the real reader."""
    fixture = _fixture(tmp_path, notes="last good value")
    _refresh_once(fixture)
    fixture.transport.batch = [_read_remote(text="truncated tail", provider_complete=False,
                                            provider_incomplete_reason="NOTION_NOTES_INCOMPLETE")]
    _refresh_once(fixture)
    state = fixture.service.status(fixture.run)
    assert state["current_text"] == "last good value", "a partial read never clears the accepted value"
    assert state["partial_reason"] == "NOTION_NOTES_INCOMPLETE"
    assert [item["source"] for item in _revisions(fixture)] == ["text", "diagnostic"]


def test_the_transport_honours_declared_partial_shapes_and_unknown_item_types():
    def read(overrides):
        transport = StubNotesTransport(_page_body(**overrides))
        with transport.job_scope(5.0):
            return transport.get_run_notes(PAGE, expected=_expected())

    has_more = read({"notes_has_more": True})
    assert has_more.provider_complete is False
    assert has_more.provider_incomplete_reason == "NOTION_NOTES_INCOMPLETE"
    assert has_more.text == "human note", "the labelled excerpt stays available"
    property_status = read({"notes_request_status": {"type": "incomplete"}})
    assert property_status.provider_complete is False
    assert property_status.provider_incomplete_reason == "NOTION_NOTES_INCOMPLETE"
    unknown_type = read({"notes_rich_text": [{"type": "some_future_shape", "plain_text": "looks readable"}]})
    assert unknown_type.provider_complete is False, \
        "an unaccounted item type is not complete merely because plain_text exists"
    assert unknown_type.provider_incomplete_reason == "NOTION_NOTES_MALFORMED"
    assert unknown_type.text == ""
    equation = read({"notes_rich_text": [{"type": "equation", "plain_text": "E=mc^2"}]})
    assert equation.provider_complete is True and equation.text == "E=mc^2"


@pytest.mark.parametrize("actor", [None, "", 123, True, ["owner"], {"id": "owner"}])
def test_an_import_without_a_usable_captured_actor_is_refused_before_any_call(api, actor):
    """With a production probe configured, an uncaptured job never reaches the provider."""
    api.bind()
    api.map_run(api.run_id)
    payload = {"binding_version": 1, "run_id": api.run_id}
    if actor is not None:
        payload["actor_id"] = actor
    job = api.runtime.jobs.enqueue(notes_app.KIND, payload)
    claimed = api.runtime.jobs.dequeue(kind=notes_app.KIND)
    assert claimed is not None and claimed.id == job.id
    outcome = api.runtime.notion_notes.process_job(claimed)
    assert not outcome.retry and not outcome.category

    assert api.transport.calls == [] and api.transport.read_calls == []
    state = api.runtime.notion_notes.status(api.run_id)
    assert (state["state"], state["error_category"], state["required_action"]) == (
        "WAITING_USER", "NOTION_NOTES_ACTOR_MISSING", notes_app.ACTION_ACTOR_MISSING)
    assert api.runtime.notion_notes.history(api.run_id)["revisions"] == []
    assert state["current_text"] is None


def test_a_claim_of_another_kind_or_run_cannot_begin_or_mutate_the_notes_row(api):
    api.bind()
    api.map_run(api.run_id)
    api.import_once("owner imported value")
    before = api.runtime.notion_notes.status(api.run_id)
    revisions = api.runtime.notion_notes.history(api.run_id)["revisions"]
    calls = len(api.transport.calls)

    foreign_kind = api.runtime.jobs.enqueue("notion.logs.sync",
                                            {"binding_version": 1, "run_id": api.run_id})
    claimed = api.runtime.jobs.dequeue(kind="notion.logs.sync")
    assert claimed is not None and claimed.id == foreign_kind.id
    assert not api.runtime.notion_notes.process_job(claimed).category

    other_run = api.runtime.jobs.enqueue(notes_app.KIND, {
        "binding_version": 1, "run_id": "run_" + "9" * 32, "actor_id": COORD_ID})
    claimed = api.runtime.jobs.dequeue(kind=notes_app.KIND)
    assert claimed is not None and claimed.id == other_run.id
    assert not api.runtime.notion_notes.process_job(claimed).category

    assert len(api.transport.calls) == calls, "a foreign claim never reaches the provider"
    assert api.runtime.notion_notes.status(api.run_id) == before
    assert api.runtime.notion_notes.history(api.run_id)["revisions"] == revisions
    assert api.runtime.notion_notes.status(api.run_id)["current_text"] == "owner imported value"


def test_a_superseded_import_cannot_take_over_the_row(api):
    """An older attempt that returns after a newer click must not read or write."""
    api.bind()
    api.map_run(api.run_id)
    run_id, store = api.run_id, api.runtime.notion_notes.store
    api.runtime.notion_notes.refresh(run_id=run_id, actor_id=COORD_ID)
    first = api.runtime.jobs.dequeue(kind=notes_app.KIND)
    assert first is not None
    assert store.defer(first.id, 1, first.lease_token, run_id, category="NOTION_TIMEOUT") is True
    api.runtime.jobs.fail(first, "NOTION_TIMEOUT", retry=True, retry_after_seconds=1)
    # A newer click while the old attempt still exists in the queue.
    api.runtime.notion_notes.refresh(run_id=run_id, actor_id=COORD_ID)
    second_id = _row_of(api, "job_id")
    assert second_id != first.id

    with closing(connect(api.platform.catalog.workspace_path(api.workspace_id))) as db:
        db.execute("UPDATE jobs SET available_at=? WHERE id=?", ("2020-01-01T00:00:00.000000+00:00", first.id))
    stale = api.runtime.jobs.dequeue(kind=notes_app.KIND)
    assert stale is not None and stale.id == first.id
    calls = len(api.transport.calls)
    assert not api.runtime.notion_notes.process_job(stale).category
    assert len(api.transport.calls) == calls, "the superseded attempt never read the provider"
    assert _row_of(api, "job_id") == second_id, "the newer intent still owns the row"
    assert api.runtime.notion_notes.history(run_id)["revisions"] == []

    api.runtime.jobs.ack(stale)
    current = api.runtime.jobs.dequeue(kind=notes_app.KIND)
    assert current is not None and current.id == second_id
    api.transport.batch = [_read_remote(text="winner")]
    assert not api.runtime.notion_notes.process_job(current).category
    api.runtime.jobs.ack(current)
    assert api.runtime.notion_notes.status(run_id)["current_text"] == "winner"


def _row_of(api, column):
    with closing(connect(api.platform.catalog.workspace_path(api.workspace_id))) as db:
        row = db.execute(f"SELECT {column} AS value FROM notion_run_notes WHERE local_run_id=?",
                         (api.run_id,)).fetchone()
    return row["value"] if row is not None else None


def test_a_cached_read_never_touches_comment_bodies(tmp_path):
    """The cost of a polled status read is independent of the discussion size."""
    fixture = _fixture(tmp_path, notes="accepted text")
    _refresh_once(fixture)
    with closing(connect(fixture.path)) as db:
        for index in range(200):
            comment_id = f"cmt_bulk{index:04d}"
            db.execute("INSERT INTO comments(id,workspace_id,run_id,created_at,payload) VALUES(?,?,?,?,?)",
                       (comment_id, fixture.ws, fixture.run, NOW,
                        json.dumps({"id": comment_id, "body": "x" * 2000})))

    reads = []
    # A fresh session over the same file is a fresh process: none of its statements
    # are prepared yet, so the authorizer sees exactly what this cached read
    # prepares. `transaction()` pins one connection for the whole read.
    session = SQLiteSession(fixture.path, fixture.ws)
    service = NotionNotesService(fixture.ws, SQLiteNotionNotesStore(session, JobQueue(session)),
                                 fixture.transport)
    with session.transaction(), session.connection() as db:
        db.set_authorizer(
            lambda action, table, column, database, source: reads.append((table, column)) or 0)
        try:
            status = service.status(fixture.run)
        finally:
            db.set_authorizer(None)
    assert status["current_text"] == "accepted text"
    assert [table for table, _ in reads if table == "comments"], \
        "the watermark still comes from the indexed comment columns"
    assert ("comments", "payload") not in reads, "no comment body is read or marshalled"
    assert ("runs", "payload") in reads, "the run's own bounded note field is still read"


def test_the_comment_watermark_tracks_supported_appends_and_is_stable(tmp_path):
    fixture = _fixture(tmp_path, notes="accepted text")
    _refresh_once(fixture)
    before = fixture.store.platform_revision(fixture.run)
    assert fixture.store.platform_revision(fixture.run) == before, "repeat reads are stable"
    fixture = _reopen(fixture)
    assert fixture.store.platform_revision(fixture.run) == before, "a restart keeps the marker"

    _platform_comment(fixture, "a second voice", run=fixture.run)
    appended = fixture.store.platform_revision(fixture.run)
    assert appended != before, "an append is detected, even at the same timestamp"
    _platform_note(fixture, "accepted text plus a local edit")
    assert fixture.store.platform_revision(fixture.run) != appended, \
        "the platform's own note text stays part of the marker"


@pytest.mark.parametrize("handle", ["not-a-uuid", "../../pages/x", "4ed281b5-5ea0-8196-b28e", "", " "])
def test_an_unvalidated_page_handle_never_becomes_a_path_or_a_projection(tmp_path, handle):
    fixture = _fixture(tmp_path)
    with closing(connect(fixture.path)) as db:
        db.execute("UPDATE notion_run_mirrors SET remote_page_id=?", (handle,))
    assert fixture.store.run_identity(fixture.run, 1) is None
    with pytest.raises(ConflictError):
        fixture.service.refresh(fixture.run)
    assert fixture.transport.calls == []
    assert _jobs(fixture) == []
    assert fixture.service.status(fixture.run)["remote_page_id"] is None

    # A row written earlier with an unusable handle is never projected either.
    with fixture.session.transaction(), fixture.session.connection() as db:
        db.execute(
            """INSERT INTO notion_run_notes(binding_version,local_run_id,remote_page_id,state,
               current_revision,current_digest,current_complete,current_truncated,partial_revision,
               baseline_revision,baseline_platform_revision,conflict,conflict_refs,observed_at,
               page_last_edited_time,page_editor_id,job_id,error_category,required_action,updated_at)
               VALUES(1,?,?,'IMPORTED',1,'digest',1,0,NULL,1,'platform',0,NULL,?,?,NULL,NULL,NULL,NULL,?)""",
            (fixture.run, handle, NOW, NOW, NOW))
    assert fixture.service.status(fixture.run)["remote_page_id"] is None

    # And the transport refuses the same handle before building any request.
    transport = StubNotesTransport(_page_body())
    with transport.job_scope(5.0):
        with pytest.raises(NotionTransportError) as error:
            transport.get_run_notes(handle, expected=NotesIdentity(run_id=RUN, marker=MARKER,
                                                                  data_source_id=handle))
    assert error.value.category == "NOTION_NOTES_PAGE_IDENTITY"
    assert transport.requests == []


def test_the_cli_drives_the_same_paths_without_touching_the_provider(api, monkeypatch, capsys):
    api.bind()
    api.map_run(api.run_id)
    api.import_once("cli-visible note")
    project = str(Path(__file__).resolve().parents[2])
    provider_calls = len(api.transport.calls)
    calls = []
    original = ApiClient.call

    def record(self, method, path, body=None, *, headers=None):
        calls.append((method, path, body))
        return {"run_id": api.run_id, "state": "IMPORTED", "revisions": [], "job_id": "job-fixture"}

    monkeypatch.setattr(ApiClient, "call", record)
    try:
        for argv in (
            ["--json", "--project", project, "--workspace", api.workspace_id,
             "notion", "notes-status", api.run_id],
            ["--json", "--project", project, "--workspace", api.workspace_id,
             "notion", "notes-history", api.run_id, "--after", "2", "--limit", "5"],
            ["--json", "--project", project, "--workspace", api.workspace_id,
             "notion", "notes-refresh", api.run_id],
        ):
            assert cli_main(list(argv)) == 0
    finally:
        monkeypatch.setattr(ApiClient, "call", original)
    prefix = f"/v1/workspaces/{api.workspace_id}/runs/{api.run_id}/notion/notes"
    assert [(method, path) for method, path, _ in calls] == [
        ("GET", prefix),
        ("GET", prefix + "/history?after_revision=2&limit=5"),
        ("POST", prefix + "/refresh"),
    ]
    assert calls[1][2] is None and calls[2][2] is None
    # An out-of-range history request is refused by the CLI before any call.
    calls.clear()
    assert cli_main(["--json", "--project", project, "--workspace", api.workspace_id,
                     "notion", "notes-history", api.run_id, "--limit", "0"]) != 0
    assert calls == []
    assert len(api.transport.calls) == provider_calls, "the CLI path adds no provider call"


# --- the imported discussion rides in the same immutable notes snapshot --------


def _comment(comment_id="cmt-1", *, text="please check the seed", created=NOW,
             author="user-external-1", edited=None):
    return RemoteComment(comment_id=comment_id, created_time=created, last_edited_time=edited,
                         created_by_id=author, text=text, edited=bool(edited and edited != created))


class FakeCommentsTransport(FakeNotesTransport):
    """The notes fixture plus the one bounded comments read this slice adds.

    Kept apart from `FakeNotesTransport` on purpose: every released case keeps using
    a transport that declares no comments capability at all.
    """

    def __init__(self, batch=()):
        super().__init__()
        self.comment_batch = list(batch)
        self.comment_behavior = None

    def get_run_comments(self, page_id, *, expected):
        self._tick("get_run_comments", page_id, expected)
        behavior, self.comment_behavior = self.comment_behavior, None
        if behavior is not None:
            raise behavior
        return self.comment_batch.pop(0) if self.comment_batch else RemoteComments()


def _comments_fixture(tmp_path, *, comments=()):
    return _reopen(_fixture(tmp_path), transport=FakeCommentsTransport(comments))


def _run_payload(fixture):
    with closing(connect(fixture.path)) as db:
        row = db.execute("SELECT payload FROM runs WHERE id=?", (fixture.run,)).fetchone()
    return json.loads(row["payload"])


def test_the_transport_reads_one_bounded_comments_page_and_drops_foreign_ones():
    body = {
        "object": "list", "type": "comment", "has_more": True, "next_cursor": "cursor-2",
        "results": [
            {"id": "cmt-1", "parent": {"type": "page_id", "page_id": PAGE}, "created_time": NOW,
             "last_edited_time": NOW, "created_by": {"object": "user", "id": "user-external-1"},
             "rich_text": [{"plain_text": "please "}, {"plain_text": "check the seed"}]},
            {"id": "cmt-foreign", "parent": {"type": "page_id", "page_id": PARENT},
             "created_time": NOW, "created_by": {"id": "user-external-2"},
             "rich_text": [{"plain_text": "another page's discussion"}]},
            {"id": "  ", "parent": {"type": "page_id", "page_id": PAGE}, "created_time": NOW},
        ],
    }
    transport = StubNotesTransport(body)
    with transport.job_scope(5.0):
        remote = transport.get_run_comments(PAGE, expected=_expected())
    assert transport.requests == [("GET", f"/comments?block_id={PAGE}&page_size=25", None)], \
        "exactly one bounded read, and no cursor is followed"
    assert remote.has_more is True and len(remote.comments) == 1
    assert remote.omitted == 2, "an unreadable entry and a foreign page's entry are both reported, not hidden"
    comment = remote.comments[0]
    assert comment.comment_id == "cmt-1" and comment.text == "please check the seed"
    assert comment.created_by_id == "user-external-1" and comment.created_time == NOW
    assert comment.edited is False and comment.last_edited_time == NOW
    with transport.job_scope(5.0):
        with pytest.raises(NotionTransportError) as error:
            transport.get_run_comments("not-a-uuid", expected=_expected())
    assert error.value.category == "NOTION_NOTES_PAGE_IDENTITY"
    assert len(transport.requests) == 1, "an unvalidated handle never becomes a provider path"


def test_the_transport_marks_an_edited_or_incomplete_comments_read():
    edited_at = "2026-10-04T01:00:00.000000+00:00"
    body = {"object": "list", "has_more": False, "request_status": {"type": "incomplete"},
            "results": [{"id": "cmt-1", "parent": {"type": "page_id", "page_id": PAGE},
                         "created_time": NOW, "last_edited_time": edited_at,
                         "created_by": {"id": "user-external-1"},
                         "rich_text": [{"plain_text": "edited"}]}]}
    transport = StubNotesTransport(body)
    with transport.job_scope(5.0):
        remote = transport.get_run_comments(PAGE, expected=_expected())
    assert remote.has_more is True, "a declared incomplete list is never presented as complete"
    assert remote.comments[0].edited is True and remote.comments[0].last_edited_time == edited_at


def test_a_transport_without_a_comments_read_imports_the_notes_unchanged(tmp_path):
    fixture = _fixture(tmp_path, notes="notes only")
    assert not hasattr(fixture.transport, "get_run_comments"), "the released fixture declares no read"
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert status["current_text"] == "notes only" and status["current_revision"] == 1
    assert fixture.transport.only_reads()


def test_comments_are_imported_into_the_snapshot_with_their_own_ids_author_and_time(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(
        RemoteComments(comments=(_comment("cmt-1"),
                                 _comment("cmt-2", text="second thought", author="user-external-2")),),
    ))
    before = _execution_digest(fixture)
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    text = status["current_text"]
    assert status["state"] == "IMPORTED" and status["notes_author"] == "unknown"
    assert "first human note" in text
    assert "### Notion comments (unresolved, imported read-only, first 2)" in text
    assert "cmt-1" in text and "cmt-2" in text and "second thought" in text
    assert "user user-external-1" in text and "user user-external-2" in text and NOW in text
    assert status["current_chars"] == len(text) <= MAX_NOTES_CHARS
    assert status["current_complete"] is True and status["current_source"] == "text"
    payload = _run_payload(fixture)
    assert payload["notes"] == "" and payload["status"] == "SUCCEEDED", "manual notes stay separate"
    assert _execution_digest(fixture) == before, "an import never touches the run record"
    assert fixture.transport.only_reads()


def test_a_repeat_refresh_appends_nothing_and_a_changed_comment_appends_one_revision(tmp_path):
    same = RemoteComments(comments=(_comment("cmt-1"),))
    changed = RemoteComments(comments=(_comment("cmt-1", text="please check the seed twice"),))
    fixture = _comments_fixture(tmp_path, comments=(same, same, changed))
    _refresh_once(fixture)
    first = _revisions(fixture)
    _refresh_once(fixture)
    assert [r["revision"] for r in _revisions(fixture)] == [r["revision"] for r in first], \
        "an identical refresh appends no history"
    _refresh_once(fixture)
    revisions = _revisions(fixture)
    assert len(revisions) == len(first) + 1, "a changed comment is exactly one new snapshot"
    assert sum("check the seed twice" in r["text"] for r in revisions) == 1


def test_a_bounded_comments_page_is_labelled_partial_in_the_snapshot(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(
        RemoteComments(comments=(_comment("cmt-1"),), has_more=True),
    ))
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert "first 1, more available in Notion" in status["partial_text"], \
        "a bounded page is never the whole discussion"
    assert status["partial_reason"] == notes_app.COMMENTS_PARTIAL_REASON
    assert status["current_complete"] is None, "a bounded discussion is not a complete snapshot"


def test_an_unreadable_comments_read_is_never_reported_as_no_comments(tmp_path):
    fixture = _comments_fixture(tmp_path)
    fixture.transport.comment_behavior = NotionTransportError("NOTION_FORBIDDEN")
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    text = status["partial_text"]
    assert "first human note" in text, "the notes this refresh did read stay visible"
    assert "could not be read (NOTION_FORBIDDEN)" in text
    assert "No comments returned" not in text, "an unreadable discussion is not an empty one"
    assert status["state"] == "WAITING_USER" and status["current_revision"] is None
    assert status["current_complete"] is None, "an unreadable discussion is not a complete snapshot"
    assert status["partial_reason"] == "NOTION_FORBIDDEN"
    assert "comment capabilities" in status["required_action"]


def test_a_forbidden_comments_read_keeps_the_last_good_snapshot_and_an_explicit_state(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=(_comment("cmt-1"),)),))
    _refresh_once(fixture)
    before = _revisions(fixture)
    fixture.transport.comment_behavior = NotionTransportError("NOTION_FORBIDDEN")
    _refresh_once(fixture)
    assert [r["revision"] for r in _revisions(fixture)] == [r["revision"] for r in before]
    row = _row(fixture)
    assert row["state"] == "WAITING_USER" and row["error_category"] == "NOTION_FORBIDDEN"
    assert "comment capabilities" in row["required_action"]
    status = fixture.service.status(fixture.run)
    assert "cmt-1" in status["current_text"], "the accepted snapshot is untouched"
    assert status["error_category"] == "NOTION_FORBIDDEN"


def test_a_rate_limited_comments_read_defers_without_touching_the_snapshot(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=(_comment("cmt-1"),)),))
    _refresh_once(fixture)
    before = _revisions(fixture)
    fixture.transport.comment_behavior = NotionTransportError("NOTION_RATE_LIMITED", retryable=True,
                                                              retry_after_seconds=7)
    _, outcome = _refresh_once(fixture)
    assert outcome.retry is True and outcome.retry_after_seconds == 7
    assert outcome.category == "NOTION_RATE_LIMITED"
    assert [r["revision"] for r in _revisions(fixture)] == [r["revision"] for r in before]
    assert "cmt-1" in fixture.service.status(fixture.run)["current_text"]


def test_a_cached_read_after_a_comments_import_calls_no_provider(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=(_comment("cmt-1"),)),))
    _refresh_once(fixture)
    calls = len(fixture.transport.calls)
    status = fixture.service.status(fixture.run)
    history = fixture.service.history(run_id=fixture.run)
    assert "cmt-1" in status["current_text"] and "cmt-1" in history["revisions"][0]["text"]
    assert len(fixture.transport.calls) == calls, "a cached read may not call the provider"


# --- a bounded snapshot never hides what it could not hold ---------------------


def test_comments_are_never_silently_dropped_when_the_notes_fill_the_bound(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=(_comment("cmt-1"),)),))
    fixture.transport.batch = [_read_remote(text="n" * MAX_NOTES_CHARS)]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    text = status["partial_text"]
    assert len(text) <= MAX_NOTES_CHARS, "the stored snapshot still honours the bound"
    assert "### Notion comments" in text and "0 of 1 shown" in text
    assert notes_app.COMMENTS_MARKER.strip() in text, "the truncation marker survives a full notes excerpt"
    assert "cmt-1" not in text, "the dropped comment is not pretended to be present"
    assert text.startswith("n" * 100), "the notes excerpt is still the notes"
    assert status["state"] == "WAITING_USER" and status["current_revision"] is None
    assert status["partial_reason"] == notes_app.COMMENTS_TRUNCATED
    assert "snapshot bound" in status["required_action"]


def test_an_oversized_discussion_is_stored_as_a_visible_bounded_excerpt(tmp_path):
    comments = tuple(_comment(f"cmt-{n}", text="c" * 400) for n in range(MAX_COMMENTS))
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=comments),))
    fixture.transport.batch = [_read_remote(text="short note")]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    text = status["partial_text"]
    assert len(text) <= MAX_NOTES_CHARS
    assert text.startswith("short note"), "the notes value is not cut to make room"
    assert "of 25 shown" in text and "25 of 25 shown" not in text, "the real stored count is stated"
    assert notes_app.COMMENTS_MARKER.strip() in text
    assert status["partial_reason"] == notes_app.COMMENTS_TRUNCATED
    assert status["state"] == "WAITING_USER" and status["current_revision"] is None
    assert "cmt-24" not in text, "a comment that did not fit is not pretended to be present"
    assert fixture.transport.only_reads()


def test_an_identical_bounded_excerpt_appends_nothing_but_a_changed_one_does(tmp_path):
    comments = tuple(_comment(f"cmt-{n}", text="c" * 400) for n in range(MAX_COMMENTS))
    changed = tuple(_comment(f"cmt-{n}", text=("c" * 400 if n else "d" * 400)) for n in range(MAX_COMMENTS))
    fixture = _comments_fixture(tmp_path, comments=(RemoteComments(comments=comments),
                                                    RemoteComments(comments=comments),
                                                    RemoteComments(comments=changed)))
    fixture.transport.batch = [_read_remote(text="short note")] * 3
    _refresh_once(fixture)
    first = [r["revision"] for r in _revisions(fixture)]
    _refresh_once(fixture)
    assert [r["revision"] for r in _revisions(fixture)] == first, "an identical excerpt appends nothing"
    _refresh_once(fixture)
    assert len(_revisions(fixture)) == len(first) + 1, \
        "a change past the bound is still one new observed revision"


def test_a_body_longer_than_the_per_comment_bound_is_reported_and_not_accepted(tmp_path):
    body = {"object": "list", "has_more": False, "results": [
        {"id": "cmt-long", "parent": {"type": "page_id", "page_id": PAGE}, "created_time": NOW,
         "created_by": {"id": "user-external-1"},
         "rich_text": [{"plain_text": "x" * 2_500}]}]}
    transport = StubNotesTransport(body)
    with transport.job_scope(5.0):
        remote = transport.get_run_comments(PAGE, expected=_expected())
    assert remote.comments[0].truncated is True and len(remote.comments[0].text) == 2_000

    fixture = _comments_fixture(tmp_path)
    fixture.transport.comment_batch = [RemoteComments(comments=(RemoteComment(
        comment_id="cmt-long", created_time=NOW, last_edited_time=None,
        created_by_id="user-external-1", text="x" * 2_000, truncated=True),))]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert "body truncated" in status["partial_text"]
    assert status["partial_reason"] == notes_app.COMMENTS_TRUNCATED and status["current_revision"] is None


def test_a_longer_discussion_and_omitted_entries_are_named_and_are_not_complete(tmp_path):
    fixture = _comments_fixture(tmp_path, comments=(
        RemoteComments(comments=(_comment("cmt-1"),), has_more=True, omitted=2),
    ))
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    text = status["partial_text"]
    assert "more available in Notion" in text and "2 entries omitted" in text
    assert "first 1" in text, "the one comment this read returned in full is shown"
    assert "first human note" in text, "the imported notes stay visible in the partial excerpt"
    assert status["state"] == "WAITING_USER" and status["current_revision"] is None
    assert status["current_complete"] is None
    assert status["partial_reason"] == notes_app.COMMENTS_PARTIAL_REASON
    assert "part of this run page's discussion" in status["required_action"]


def test_a_malformed_body_list_is_omitted_rather_than_raised(tmp_path):
    body = {"object": "list", "has_more": False, "results": [
        {"id": "cmt-ok", "parent": {"type": "page_id", "page_id": PAGE}, "created_time": NOW,
         "created_by": {"id": "user-external-1"}, "rich_text": [{"plain_text": "fine"}]},
        {"id": "cmt-bad", "parent": {"type": "page_id", "page_id": PAGE}, "created_time": NOW,
         "created_by": {"id": "user-external-2"}, "rich_text": 5},
    ]}
    transport = StubNotesTransport(body)
    with transport.job_scope(5.0):
        remote = transport.get_run_comments(PAGE, expected=_expected())
    assert [c.comment_id for c in remote.comments] == ["cmt-ok"]
    assert remote.omitted == 1, "a body that is not a rich-text list is counted, not raised"

    fixture = _comments_fixture(tmp_path)
    fixture.transport.comment_batch = [remote]
    _refresh_once(fixture)
    status = fixture.service.status(fixture.run)
    assert "1 entries omitted" in status["partial_text"] and "cmt-ok" in status["partial_text"]
    assert status["state"] == "WAITING_USER" and status["partial_reason"] == notes_app.COMMENTS_PARTIAL_REASON


def test_an_own_bound_cut_also_marks_the_observation_truncated():
    comment = RemoteComment(comment_id="cmt-long", created_time=NOW, last_edited_time=None,
                            created_by_id="user-external-1", text="x" * 2_000, truncated=True)
    body_cut, _, _ = plan(_read_remote(), comments=RemoteComments(comments=(comment,)))
    assert body_cut.complete is False and body_cut.truncated is True, \
        "a body this platform shortened is a truncation of its own bound"
    assert "body truncated" in body_cut.text

    crowded = RemoteComments(comments=tuple(_comment(f"cmt-{n}", text="c" * 400)
                                            for n in range(MAX_COMMENTS)))
    aggregate, _, _ = plan(_read_remote(text="short note"), comments=crowded)
    assert aggregate.complete is False and aggregate.truncated is True
    assert notes_app.COMMENTS_MARKER.strip() in aggregate.text

    at_cap, _, _ = plan(_read_remote(text="n" * MAX_NOTES_CHARS),
                        comments=RemoteComments(comments=(_comment("cmt-1"),)))
    assert at_cap.complete is False and at_cap.truncated is True
    assert len(at_cap.text) <= MAX_NOTES_CHARS


def test_a_partial_provider_read_alone_is_not_a_complete_snapshot():
    observation, _, _ = plan(_read_remote(), comments=RemoteComments(
        comments=(_comment("cmt-1"),), has_more=True))
    assert observation.complete is False, "a discussion the provider returned in part is not complete"
    assert observation.truncated is False, "nothing of the platform's own bound was cut"
    assert observation.partial_reason == notes_app.COMMENTS_PARTIAL_REASON
    assert "more available in Notion" in observation.text and "cmt-1" in observation.text


@pytest.mark.parametrize("notes_len, body", [
    (0, "c"), (0, "c" * 6_000), (100, "c" * 400), (7_990, "c"), (8_000, "c"), (9_500, "c" * 1_200),
])
def test_the_snapshot_bound_and_its_marker_hold_for_any_notes_and_discussion_size(notes_len, body):
    comments = RemoteComments(comments=(_comment("cmt-1", text=body),))
    observation, category, _ = plan(_read_remote(text="n" * notes_len), comments=comments)
    assert category is None and observation is not None
    assert len(observation.text) <= MAX_NOTES_CHARS, "no combination may outgrow the snapshot bound"
    dropped = "cmt-1" not in observation.text
    assert not (observation.truncated and observation.complete), \
        "a truncated value is never a complete one"
    if dropped:
        assert notes_app.COMMENTS_MARKER.strip() in observation.text, "a dropped comment is always declared"
        assert observation.complete is False
    if not observation.complete:
        assert notes_app.COMMENTS_MARKER.strip() in observation.text or "body truncated" in observation.text, \
            "an incomplete snapshot always shows why in its own text"
    if observation.complete:
        assert "### Notion comments" in observation.text, "a complete snapshot holds the section it read"
        assert "of 1 shown" not in observation.text
