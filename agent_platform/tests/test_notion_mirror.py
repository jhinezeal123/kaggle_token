from contextlib import closing, contextmanager
from dataclasses import replace
import asyncio
import json
from pathlib import Path
import time
from datetime import timedelta

from fastapi.testclient import TestClient
import httpx
import pytest

from agent_platform.apps.api.auth import SESSION_COOKIE
from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform, build_report_exporter
from agent_platform.apps.settings import Settings
from agent_platform.application.notion_mirror import NotionMirrorService
from agent_platform.domain.entities import utcnow
from agent_platform.infrastructure.notion_transport import MAX_RESPONSE_BYTES, NOTION_VERSION, NotionHttpTransport
from agent_platform.infrastructure.persistence.notion_mirror import SQLiteNotionMirrorStore
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect
from agent_platform.ports.notion import NotionTransportError, RemoteCollection, RemotePage
from agent_platform.tests.test_sqlite import setup_experiment


PARENT_PAGE = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
OWNED_FIELDS = set(NotionMirrorService._values({
    "name": "", "run_id": "", "state": "", "notebook_type": "", "idea": "",
    "launcher": "", "pins": {}, "measurements": {}, "data_scope": "", "eta_seconds": None,
}, "marker"))


class FixtureNotionTransport:
    """Sanitized local remote-state fixture; all authoritative intent/state stays in SQLite."""

    def __init__(self):
        self.calls = 0
        self.collections = []
        self.pages = {}
        self.created_pages = 0
        self.create_behavior = None
        self.collection_error = None
        self.corrupt_readback = False
        self.reject_updates = False
        self.runtime = None
        self.create_intent_seen = False

    def assert_job_active(self):
        return None

    def find_collections(self, parent_page_id, title, marker):
        self.calls += 1
        return [collection for collection in self.collections
                if collection.parent_page_id == parent_page_id and collection.marker == marker]

    def create_collection(self, parent_page_id, title, marker):
        self.calls += 1
        self.create_intent_seen = self.runtime.notion.store.status().collection_state == "CREATE_INTENT"
        if self.collection_error is not None:
            raise self.collection_error
        collection = RemoteCollection(
            database_id=f"db_{len(self.collections) + 1}",
            data_source_id=f"ds_{len(self.collections) + 1}",
            url=f"https://www.notion.so/{len(self.collections) + 1}",
            parent_page_id=parent_page_id, marker=marker,
        )
        self.collections.append(collection)
        return collection

    def find_run_pages(self, data_source_id, marker):
        self.calls += 1
        return [self._remote(page_id) for page_id, row in self.pages.items()
                if row["data_source_id"] == data_source_id
                and row["values"].get("AI Lab Create Marker") == marker]

    def create_run_page(self, data_source_id, values):
        self.calls += 1
        with self.runtime.session.connection() as db:
            row = db.execute(
                "SELECT create_state FROM notion_run_mirrors WHERE local_run_id=? ORDER BY binding_version DESC LIMIT 1",
                (values["AI Lab Run ID"],),
            ).fetchone()
        self.create_intent_seen = bool(row and row["create_state"] == "CREATE_INTENT")
        self.created_pages += 1
        if self.create_behavior == "timeout_before_create":
            self.create_behavior = None
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        page_id = f"page_{self.created_pages}"
        stored = dict(values)
        if self.corrupt_readback:
            stored["Measurements"] = "not-the-requested-measurements"
        self.pages[page_id] = {
            "data_source_id": data_source_id,
            "values": stored,
            "member_fields": {"Notes": "Member-owned note"},
        }
        page = self._remote(page_id)
        if self.create_behavior == "timeout_after_create":
            self.create_behavior = None
            raise NotionTransportError("NOTION_TIMEOUT", outcome_unknown=True)
        return page

    def get_run_page(self, page_id):
        self.calls += 1
        return self._remote(page_id)

    def update_run_page(self, page_id, values):
        self.calls += 1
        row = self.pages[page_id]
        for key, value in values.items():
            if key not in OWNED_FIELDS:
                raise AssertionError("The mirror attempted to write a member-owned property")
            if not self.reject_updates or key != "Measurements":
                row["values"][key] = value
        return self._remote(page_id)

    def _remote(self, page_id):
        row = self.pages[page_id]
        return RemotePage(page_id, f"https://www.notion.so/{page_id}", dict(row["values"]))


def _install_fixture(platform, runtime):
    platform._stopping = True
    transport = FixtureNotionTransport()
    platform.notion_transport = transport
    runtime = platform.workspace(runtime.session.workspace_id)
    runtime.notion.transport = transport
    transport.runtime = runtime
    return runtime, transport


def _service_job(runtime, kind):
    job = runtime.jobs.dequeue(kind=kind)
    assert job is not None
    outcome = runtime.notion.process_job(job)
    if outcome.retry:
        runtime.jobs.fail(job, outcome.category or "NOTION_RETRYABLE", retry=True,
                          retry_after_seconds=outcome.retry_after_seconds)
    elif outcome.category:
        runtime.jobs.fail(job, outcome.category, retry=False)
    else:
        runtime.jobs.ack(job)
    return job, outcome


def _initialize(runtime):
    result = runtime.notion.initialize()
    assert result["pending"] is True
    job, outcome = _service_job(runtime, "notion.collection.initialize")
    assert not outcome.retry and not outcome.category
    assert runtime.notion.status()["collection_state"] == "READY"
    return job


def test_platform_notion_job_dispatch_uses_transport_scope_and_settles_sqlite_job(platform):
    platform._stopping = True
    workspace = platform.workspaces.create(name="Dispatch", slug="dispatch", actor_id="local-user")
    runtime = platform.workspace(workspace.id)
    runtime, transport = _install_fixture(platform, runtime)
    budgets = []
    scope_events = []

    @contextmanager
    def job_scope(budget_seconds=None):
        budgets.append(budget_seconds)
        scope_events.append("entered")
        try:
            yield
        finally:
            scope_events.append("exited")

    transport.job_scope = job_scope
    _configured(runtime)
    queued = runtime.notion.initialize()
    job = runtime.jobs.dequeue(kind="notion.collection.initialize")
    assert job is not None and job.id == queued["job_id"]

    Platform._process_notion_job(runtime, job)

    assert len(budgets) == 1 and budgets[0] > 0
    assert scope_events == ["entered", "exited"]
    with runtime.session.connection() as db:
        settled = db.execute("SELECT state,attempts FROM jobs WHERE id=?", (job.id,)).fetchone()
    assert settled["state"] == "done" and settled["attempts"] == 1
    assert runtime.notion.status()["collection_state"] == "READY"


def _new_run(runtime, experiment, *, metric=2.0, eta=31):
    run = runtime.runs.launch(
        experiment.id, provider="local", actor_id="local-user",
        execution_spec={
            "notebook_type": "Processing",
            "source_sha256": "a" * 64,
            "data_path_sha256": "b" * 64,
            "evaluation": {"metric": "processed_value", "synthetic_data_policy": "fixture-generated"},
        },
    )
    return runtime.runs.heartbeat(
        run.id, metrics={"processed_value": metric}, eta_seconds=eta, actor_id="local-user",
    )


def _configured(runtime):
    result = runtime.notion.configure(PARENT_PAGE)
    assert result["enabled"] is True
    return result


def _new_page_values(run_id, marker, *, measurements="{}"):
    return {
        "Name": "run", "AI Lab Run ID": run_id, "AI Lab Create Marker": marker,
        "State": "RUNNING", "Notebook Type": "Processing", "Idea": "goal",
        "Launcher": "local-user", "Pins": "{}", "Measurements": measurements,
        "Data Scope": "unspecified", "ETA seconds": None,
    }


def test_workspace_owner_controls_mirror_and_cached_reads_never_open_http_or_reread_settings(platform, monkeypatch):
    platform._stopping = True
    workspace = platform.workspaces.create(name="Mirror", slug="mirror", actor_id="local-user")
    platform.catalog.ensure_user("member-1", "member")
    platform.catalog.ensure_user("viewer-1", "viewer")
    platform.catalog.grant(workspace.id, "local-user", "member-1", "member")
    platform.catalog.grant(workspace.id, "local-user", "viewer-1", "viewer")
    platform.settings = replace(
        platform.settings, auth_mode="github", github_client_id="fixture-id",
        github_client_secret="fixture-only", github_allowed_logins=("owner",),
        public_url="https://team.example",
    )
    runtime = platform.workspace(workspace.id)
    assert runtime.notion.status()["enabled"] is False
    observed = []
    adapter = NotionHttpTransport("fixture-token", transport=httpx.MockTransport(lambda request: observed.append(request)))
    platform.notion_transport = adapter

    with TestClient(create_app(platform=platform), base_url="https://team.example") as client:
        original_http_client = httpx.Client
        original_async_http_client = httpx.AsyncClient
        def forbidden_client(*args, **kwargs):
            raise AssertionError("cached Notion GET constructed an HTTP client")
        monkeypatch.setattr(httpx, "Client", forbidden_client)
        monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
        monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls, **kwargs: (_ for _ in ()).throw(AssertionError("cached GET reread environment settings"))))
        for user_id, expected_role in (("member-1", "member"), ("viewer-1", "viewer")):
            token = platform.catalog.create_session(user_id)
            client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
            identity = client.get("/v1/me").json()
            csrf = {"X-AI-Lab-CSRF": identity["csrf_token"]}
            path = f"/v1/workspaces/{workspace.id}/notion"
            for _ in range(3):
                response = client.get(path)
                assert response.status_code == 200
                assert response.json()["enabled"] is False
            assert client.put(path, json={"parent_page_id": PARENT_PAGE}, headers=csrf).status_code == 403
            assert client.post(path + "/initialize", json={}, headers=csrf).status_code == 403
            assert expected_role in {"member", "viewer"}

        owner_token = platform.catalog.create_session("local-user")
        client.cookies.set(SESSION_COOKIE, owner_token, domain="team.example", path="/")
        identity = client.get("/v1/me").json()
        csrf = {"X-AI-Lab-CSRF": identity["csrf_token"]}
        path = f"/v1/workspaces/{workspace.id}/notion"
        configured = client.put(path, json={"parent_page_id": PARENT_PAGE}, headers=csrf)
        assert configured.status_code == 200 and configured.json()["collection_state"] == "CONFIGURED"
        queued = client.post(path + "/initialize", json={}, headers=csrf)
        assert queued.status_code == 202 and queued.json()["collection_state"] == "QUEUED"
        assert client.get(path).json()["parent_page_id"] == PARENT_PAGE
        assert client.get("/health").status_code == 200
    monkeypatch.setattr(httpx, "Client", original_http_client)
    monkeypatch.setattr(httpx, "AsyncClient", original_async_http_client)
    assert observed == []
    with runtime.session.connection() as db:
        job = db.execute("SELECT kind,payload,state FROM jobs WHERE kind='notion.collection.initialize'").fetchone()
    assert job["state"] == "pending" and job["kind"] == "notion.collection.initialize"
    assert "fixture-token" not in job["payload"]


def test_durable_intents_snapshot_readback_and_member_owned_notes_are_preserved(platform):
    workspace, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    assert transport.create_intent_seen is True

    run = _new_run(runtime, experiment, metric=6.0, eta=47)
    queued = runtime.notion.request_sync()
    job_id = queued["job_id"]
    with runtime.session.connection() as db:
        pending = db.execute("SELECT state,payload FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert pending["state"] == "pending"
    assert json.loads(pending["payload"]) == {"binding_version": queued["binding_version"]}
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.category and not outcome.retry
    status = runtime.notion.status()
    assert status["sync_state"] == "READY" and status["pending"] is False
    assert len(transport.pages) == 1 and transport.create_intent_seen is True
    page_id, page = next(iter(transport.pages.items()))
    expected_measurements = json.dumps({"processed_value": 6.0}, sort_keys=True, separators=(",", ":"))
    assert page["values"]["Measurements"] == expected_measurements
    assert page["values"]["AI Lab Run ID"] == run.id
    assert page["values"]["Launcher"] == "local-user"
    assert page["values"]["ETA seconds"] == 47
    assert page["values"]["Notebook Type"] == "Processing"
    assert "score" not in page["values"]["Measurements"].lower()
    assert page["member_fields"]["Notes"] == "Member-owned note"
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
    assert mirror["state"] == "SYNCED"
    assert mirror["acknowledged_version"] == mirror["desired_version"] == run.version
    assert mirror["acknowledged_hash"] == mirror["desired_hash"]

    transport.pages[page_id]["member_fields"]["Notes"] = "Edited by a workspace member"
    updated = runtime.runs.heartbeat(run.id, metrics={"processed_value": 8.0}, eta_seconds=23, actor_id="local-user")
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.category and not outcome.retry
    assert transport.pages[page_id]["values"]["Measurements"] == '{"processed_value":8.0}'
    assert transport.pages[page_id]["member_fields"]["Notes"] == "Edited by a workspace member"
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
    assert mirror["acknowledged_version"] == updated.version
    assert mirror["acknowledged_hash"] == mirror["desired_hash"]


def test_newer_coalesced_run_behind_cursor_is_revisited_after_fresh_runtime(platform):
    workspace, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    runs = []
    for _ in range(4):
        runs.append(_new_run(runtime, experiment))
        time.sleep(0.002)
    runs.sort(key=lambda value: (value.created_at.isoformat(), value.id))

    first_request = runtime.notion.request_sync()
    first_job, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.category and not outcome.retry
    with runtime.session.connection() as db:
        state = db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()
    assert state["sync_state"] == "QUEUED"
    cursor = (state["sync_cursor_created_at"], state["sync_cursor_run_id"])
    assert cursor[1] == runs[2].id
    assert [run.id for run in runtime.run_repository.list_page(after=cursor, limit=10)] == [runs[3].id]

    updated = runtime.runs.heartbeat(runs[0].id, metrics={"processed_value": 12.0}, eta_seconds=9,
                                     actor_id="local-user")
    coalesced = runtime.notion.request_sync()
    assert coalesced["job_id"] != first_request["job_id"]
    assert coalesced["desired_sync_version"] == first_request["desired_sync_version"] + 1

    # A newly composed runtime sees the same file-backed job, cursor and desired version.
    restarted = platform.workspace(workspace.id)
    restarted.notion.transport = transport
    transport.runtime = restarted
    while restarted.notion.status()["sync_state"] != "READY":
        _, outcome = _service_job(restarted, "notion.runs.sync")
        assert not outcome.category and not outcome.retry

    with restarted.session.connection() as db:
        binding = db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (runs[0].id,)).fetchone()
    assert binding["sync_acknowledged_version"] == binding["sync_requested_version"] == 2
    assert mirror["acknowledged_version"] == updated.version
    assert json.loads(mirror["desired_snapshot"])["measurements"] == {"processed_value": 12.0}
    assert mirror["state"] == "SYNCED"


def test_ambiguous_create_reconciles_existing_page_and_never_blindly_duplicates(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    transport.create_behavior = "timeout_after_create"
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_TIMEOUT"
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
    assert mirror["create_state"] == "UNCERTAIN" and mirror["state"] == "WAITING_USER"
    assert transport.created_pages == 1

    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.category and not outcome.retry
    assert transport.created_pages == 1 and len(transport.pages) == 1
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
    assert mirror["create_state"] == "ACK" and mirror["state"] == "SYNCED"


def test_ambiguous_absent_create_waits_for_explicit_confirmation(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    transport.create_behavior = "timeout_before_create"
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_TIMEOUT" and transport.created_pages == 1

    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_CREATE_UNRESOLVED"
    assert transport.created_pages == 1 and not transport.pages

    runtime.notion.request_sync(confirm_absent_run_id=run.id)
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.category and not outcome.retry
    assert transport.created_pages == 2 and len(transport.pages) == 1


def test_definite_collection_rate_limit_resets_intent_for_safe_retry(platform):
    _, runtime, _ = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    transport.collection_error = NotionTransportError(
        "NOTION_RATE_LIMITED", retryable=True, retry_after_seconds=7,
    )
    runtime.notion.initialize()
    job, outcome = _service_job(runtime, "notion.collection.initialize")
    assert outcome.retry and outcome.retry_after_seconds == 7
    assert transport.create_intent_seen is True and not transport.collections
    status = runtime.notion.status()
    assert status["collection_state"] == "QUEUED"
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT collection_create_attempted FROM notion_mirror WHERE singleton=1").fetchone()
        persisted_job = db.execute("SELECT state,available_at,last_error FROM jobs WHERE id=?", (job.id,)).fetchone()
    assert mirror["collection_create_attempted"] == 0
    assert persisted_job["state"] == "pending"
    assert persisted_job["last_error"] == "NOTION_RATE_LIMITED"


def test_owned_property_readback_mismatch_blocks_ack_even_with_matching_marker(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    transport.corrupt_readback = True
    transport.reject_updates = True
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_READBACK_MISMATCH"
    page = next(iter(transport.pages.values()))
    assert page["values"]["AI Lab Create Marker"] == f"ailab:run:{runtime.session.workspace_id}:{run.id}"
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
        binding = db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()
    assert mirror["acknowledged_version"] is None and mirror["acknowledged_hash"] is None
    assert mirror["state"] == "ERROR" and binding["error_category"] == "NOTION_READBACK_MISMATCH"


def test_stale_binding_and_snapshot_jobs_are_fenced(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    old = _configured(runtime)
    queued = runtime.notion.initialize()
    old_job_id = queued["job_id"]
    changed_parent = "11111111-1111-4111-8111-111111111111"
    new_binding = runtime.notion.configure(changed_parent)
    assert new_binding["binding_version"] == old["binding_version"] + 1
    stale = runtime.notion.store.begin_collection(old_job_id, old["binding_version"], None)
    assert stale is None
    with runtime.session.connection() as db:
        old_job = db.execute("SELECT state FROM jobs WHERE id=?", (old_job_id,)).fetchone()
    assert old_job["state"] == "failed"

    _initialize(runtime)
    run = _new_run(runtime, experiment)
    request = runtime.notion.request_sync()
    job = runtime.jobs.dequeue(kind="notion.runs.sync")
    binding = runtime.notion.store.begin_sync(job.id, request["binding_version"], job.lease_token)
    snapshot = runtime.notion._snapshot(run)
    digest = runtime.notion._digest(snapshot)
    marker = f"ailab:run:{runtime.session.workspace_id}:{run.id}"
    desired = runtime.notion.store.prepare_run(job.id, binding.version, job.lease_token,
                                              run.id, run.version, marker, snapshot, digest)
    assert desired is not None
    assert runtime.notion.store.mark_run_create_intent(job.id, binding.version, job.lease_token,
                                                       run.id, run.version, digest)
    newer = runtime.runs.heartbeat(run.id, metrics={"processed_value": 77.0}, actor_id="local-user")
    latest_snapshot = runtime.notion._snapshot(newer)
    latest_hash = runtime.notion._digest(latest_snapshot)
    latest = runtime.notion.store.prepare_run(job.id, binding.version, job.lease_token, run.id, newer.version, marker,
                                              latest_snapshot, latest_hash)
    assert latest.desired_version == newer.version and latest.desired_hash == latest_hash
    assert not runtime.notion.store.acknowledge_run(
        job.id, binding.version, job.lease_token, run.id, desired.desired_version, desired.desired_hash,
        RemotePage("page_stale", "", _new_page_values(run.id, marker)), run.created_at.isoformat(),
    )
    with runtime.session.connection() as db:
        row = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
        state = db.execute("SELECT sync_cursor_run_id FROM notion_mirror WHERE singleton=1").fetchone()
    assert row["acknowledged_version"] is None and row["desired_version"] == newer.version
    assert state["sync_cursor_run_id"] is None
    runtime.jobs.fail(job, "fixture ended before external work", retry=False)


def _expire_job_claim(runtime, job):
    expired = (utcnow() - timedelta(seconds=1)).isoformat(timespec="microseconds")
    with runtime.session.transaction(), runtime.session.connection() as db:
        db.execute("UPDATE jobs SET leased_until=? WHERE id=?", (expired, job.id))


def test_reclaimed_same_collection_job_cannot_reset_old_create_intent(platform):
    _, runtime, _ = setup_experiment(platform)
    runtime, _ = _install_fixture(platform, runtime)
    _configured(runtime)
    queued = runtime.notion.initialize()
    old = runtime.jobs.dequeue(kind="notion.collection.initialize")
    assert old.id == queued["job_id"] and old.lease_token
    version = queued["binding_version"]
    assert runtime.notion.store.begin_collection(old.id, version, old.lease_token) is not None
    assert runtime.notion.store.mark_collection_create_intent(old.id, version, old.lease_token)

    _expire_job_claim(runtime, old)
    current = runtime.jobs.dequeue(kind="notion.collection.initialize")
    assert current.id == old.id and current.lease_token != old.lease_token
    assert not runtime.notion.store.reset_collection_create_intent(old.id, version, old.lease_token)
    assert not runtime.notion.store.save_collection(
        old.id, version, old.lease_token,
        RemoteCollection("db_stale", "ds_stale", "", PARENT_PAGE,
                         runtime.notion.store.status().collection_marker),
    )
    assert runtime.notion.store.owns_active_claim(current.id, current.lease_token)
    status = runtime.notion.status()
    assert status["collection_state"] == "CREATE_INTENT"
    with runtime.session.connection() as db:
        row = db.execute("SELECT collection_create_attempted FROM notion_mirror WHERE singleton=1").fetchone()
    assert row["collection_create_attempted"] == 1
    runtime.jobs.fail(current, "fixture ended while resolving the first attempt", retry=False)


def test_reclaimed_same_sync_job_cannot_overwrite_intent_ack_or_cursor(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, _ = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    requested = runtime.notion.request_sync()
    old = runtime.jobs.dequeue(kind="notion.runs.sync")
    version = requested["binding_version"]
    binding = runtime.notion.store.begin_sync(old.id, version, old.lease_token)
    snapshot = runtime.notion._snapshot(run)
    digest = runtime.notion._digest(snapshot)
    marker = f"ailab:run:{runtime.session.workspace_id}:{run.id}"
    prepared = runtime.notion.store.prepare_run(old.id, version, old.lease_token,
                                                run.id, run.version, marker, snapshot, digest)
    assert prepared and runtime.notion.store.mark_run_create_intent(
        old.id, version, old.lease_token, run.id, prepared.desired_version, prepared.desired_hash,
    )

    _expire_job_claim(runtime, old)
    current = runtime.jobs.dequeue(kind="notion.runs.sync")
    assert current.id == old.id and current.lease_token != old.lease_token
    current_binding = runtime.notion.store.begin_sync(current.id, version, current.lease_token)
    assert current_binding is not None
    newer_run = runtime.runs.heartbeat(run.id, metrics={"processed_value": 99.0}, actor_id="local-user")
    newer_snapshot = runtime.notion._snapshot(newer_run)
    newer_digest = runtime.notion._digest(newer_snapshot)
    latest = runtime.notion.store.prepare_run(
        current.id, version, current.lease_token, run.id, newer_run.version,
        marker, newer_snapshot, newer_digest,
    )
    assert latest.desired_version == newer_run.version

    forged = {**newer_snapshot, "measurements": {"processed_value": -1.0}}
    forged_digest = runtime.notion._digest(forged)
    assert runtime.notion.store.prepare_run(
        old.id, version, old.lease_token, run.id, newer_run.version + 1,
        marker, forged, forged_digest,
    ) is None
    assert not runtime.notion.store.mark_run_create_intent(
        old.id, version, old.lease_token, run.id, latest.desired_version, latest.desired_hash,
    )
    assert not runtime.notion.store.save_run_page(
        old.id, version, old.lease_token, run.id,
        RemotePage("page_stale", "", _new_page_values(run.id, marker)),
    )
    assert not runtime.notion.store.acknowledge_run(
        old.id, version, old.lease_token, run.id, prepared.desired_version, prepared.desired_hash,
        RemotePage("page_stale", "", _new_page_values(run.id, marker)), run.created_at.isoformat(),
    )
    assert not runtime.notion.store.fail_run(
        old.id, version, old.lease_token, run.id, state="ERROR", category="STALE_CALLBACK",
        create_state="PREPARED",
    )
    assert not runtime.notion.store.defer_job(
        old.id, version, old.lease_token, "notion.runs.sync", "STALE_CALLBACK",
        run_id=run.id, create_state="PREPARED",
    )
    assert runtime.notion.store.finish_sync_batch(
        old.id, version, old.lease_token, has_more=False,
    ) is None

    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
        binding_row = db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()
    assert mirror["desired_version"] == newer_run.version and mirror["desired_hash"] == newer_digest
    assert mirror["create_state"] == "CREATE_INTENT"
    assert mirror["acknowledged_version"] is None and mirror["remote_page_id"] is None
    assert binding_row["sync_job_id"] == current.id and binding_row["sync_state"] == "RUNNING"
    assert binding_row["sync_cursor_run_id"] is None
    runtime.jobs.fail(current, "fixture ended while resolving the first attempt", retry=False)


def test_async_drip_expires_aggregate_job_budget_and_cancels_create_body(platform):
    _, runtime, experiment = setup_experiment(platform)
    runtime, _ = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    runtime.notion.request_sync()
    job = runtime.jobs.dequeue(kind="notion.runs.sync")

    class DrippingBody(httpx.AsyncByteStream):
        def __init__(self):
            self.chunks = 0
            self.closed = False
            self.iter_started = False

        async def __aiter__(self):
            self.iter_started = True
            for chunk in (b'{"id":', b'"page_fixture",', b'"url":"fixture","properties":{}}'):
                self.chunks += 1
                yield chunk
                await asyncio.sleep(3.0)

        async def aclose(self):
            self.closed = True

    class DrippingTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.requests = []
            self.body = None

        async def handle_async_request(self, request):
            self.requests.append((request.method, request.url.path))
            if request.url.path == "/v1/data_sources/ds_1/query":
                return httpx.Response(200, json={"has_more": False, "results": []})
            if request.url.path == "/v1/pages" and request.method == "POST":
                self.body = DrippingBody()
                return httpx.Response(200, stream=self.body, headers={"content-type": "application/json"})
            raise AssertionError("deadline must prevent all later provider requests")

    wire = DrippingTransport()
    adapter = NotionHttpTransport("fixture-only-token", timeout_seconds=3,
                                  job_budget_seconds=2.0, transport=wire)
    platform.notion_transport = adapter
    runtime.notion.transport = adapter
    started = time.monotonic()
    with adapter.job_scope(2.0):
        outcome = runtime.notion.process_job(job)
    elapsed = time.monotonic() - started
    runtime.jobs.fail(job, outcome.category or "fixture", retry=outcome.retry,
                      retry_after_seconds=outcome.retry_after_seconds)
    assert elapsed < 3.0
    assert outcome.category == "NOTION_JOB_DEADLINE" and not outcome.retry
    assert wire.requests == [
        ("POST", "/v1/data_sources/ds_1/query"), ("POST", "/v1/pages"),
    ]
    assert wire.body is not None and wire.body.iter_started and wire.body.closed and wire.body.chunks == 1
    written_chunks = wire.body.chunks
    time.sleep(0.1)
    assert wire.body.chunks == written_chunks  # the cancelled response has no orphan reader/writer
    with runtime.session.connection() as db:
        mirror = db.execute("SELECT * FROM notion_run_mirrors WHERE local_run_id=?", (run.id,)).fetchone()
        binding = db.execute("SELECT * FROM notion_mirror WHERE singleton=1").fetchone()
    assert mirror["create_state"] == "UNCERTAIN" and mirror["state"] == "WAITING_USER"
    assert mirror["acknowledged_version"] is None and mirror["acknowledged_hash"] is None
    assert binding["sync_cursor_run_id"] is None


def test_collection_init_reads_all_parent_pages_before_accepting_existing_collection(platform):
    _, runtime, _ = setup_experiment(platform)
    runtime, _ = _install_fixture(platform, runtime)
    configured = _configured(runtime)
    runtime.notion.initialize()
    job = runtime.jobs.dequeue(kind="notion.collection.initialize")
    title = f"AI Experiment Runs · {runtime.session.workspace_id}"
    marker = runtime.notion.store.status().collection_marker
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path, request.url.params.get("start_cursor")))
        if request.url.path == f"/v1/blocks/{PARENT_PAGE}/children":
            assert request.url.params.get("page_size") == "100"
            if request.url.params.get("start_cursor") == "cursor-2":
                return httpx.Response(200, json={"has_more": False, "next_cursor": None, "results": [
                    {"id": "db_existing", "type": "child_database", "child_database": {"title": title}},
                    {"id": "extra_block", "type": "paragraph", "paragraph": {}},
                ]})
            return httpx.Response(200, json={"has_more": True, "next_cursor": "cursor-2", "results": [
                {"id": f"parent_block_{index}", "type": "paragraph", "paragraph": {}}
                for index in range(10)
            ]})
        if request.url.path == "/v1/databases/db_existing":
            return httpx.Response(200, json={
                "id": "db_existing", "url": "https://www.notion.so/db_existing",
                "parent": {"type": "page_id", "page_id": PARENT_PAGE},
                "description": [{"plain_text": "AI Lab collection marker: " + marker}],
                "data_sources": [{"id": "ds_existing"}],
            })
        raise AssertionError("an existing collection must prevent another CREATE")

    adapter = NotionHttpTransport("fixture-only-token", transport=httpx.MockTransport(handler))
    platform.notion_transport = adapter
    runtime.notion.transport = adapter
    with adapter.job_scope(2.0):
        outcome = runtime.notion.process_job(job)
    runtime.jobs.ack(job)
    assert not outcome.category and not outcome.retry
    assert requests == [
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children", None),
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children", "cursor-2"),
        ("GET", "/v1/databases/db_existing", None),
    ]
    status = runtime.notion.status()
    assert status["collection_state"] == "READY" and status["database_id"] == "db_existing"
    assert status["binding_version"] == configured["binding_version"]


def test_complete_collection_scan_can_prove_no_matching_marker(platform):
    title = "AI Experiment Runs · ws_fixture"
    marker = "ailab:workspace:ws_fixture:binding:1"
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path == f"/v1/blocks/{PARENT_PAGE}/children":
            assert request.url.params.get("page_size") == "100"
            return httpx.Response(200, json={"has_more": False, "next_cursor": None, "results": [{
                "id": "db_same_title", "type": "child_database", "child_database": {"title": title},
            }]})
        if request.url.path == "/v1/databases/db_same_title":
            return httpx.Response(200, json={
                "id": "db_same_title", "url": "https://www.notion.so/db_same_title",
                "parent": {"type": "page_id", "page_id": PARENT_PAGE},
                "description": [{"plain_text": "AI Lab collection marker: another workspace"}],
                "data_sources": [{"id": "ds_existing"}],
            })
        raise AssertionError("complete discovery never creates or mutates")

    adapter = NotionHttpTransport("fixture-only-token", transport=httpx.MockTransport(handler))
    with adapter.job_scope(1.0):
        assert adapter.find_collections(PARENT_PAGE, title, marker) == []
    assert requests == [
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children"),
        ("GET", "/v1/databases/db_same_title"),
    ]


def test_malformed_parent_and_run_search_pages_fail_closed():
    response_body = {}

    def handler(request):
        return httpx.Response(200, json=response_body["value"])

    adapter = NotionHttpTransport("fixture-only-token", transport=httpx.MockTransport(handler))
    parent_path = f"/blocks/{PARENT_PAGE}/children"
    for malformed in ({"results": []}, {"has_more": False, "results": {}},
                      {"has_more": False, "results": [None]}):
        response_body["value"] = malformed
        with adapter.job_scope(1.0), pytest.raises(NotionTransportError) as captured:
            adapter.find_collections(PARENT_PAGE, "runs", "marker")
        assert captured.value.category == "NOTION_COLLECTION_SEARCH_INCOMPLETE"

    query_path = "/data_sources/ds_fixture/query"
    for malformed in ({"has_more": False}, {"has_more": False, "results": {}},
                      {"has_more": 0, "results": []}, {"has_more": False, "results": [{}]}):
        response_body["value"] = malformed
        with adapter.job_scope(1.0), pytest.raises(NotionTransportError) as captured:
            adapter.find_run_pages("ds_fixture", "marker")
        assert captured.value.category == "NOTION_RUN_SEARCH_INCOMPLETE"


def test_incomplete_parent_scan_fails_closed_without_collection_create(platform):
    _, runtime, _ = setup_experiment(platform)
    runtime, _ = _install_fixture(platform, runtime)
    _configured(runtime)
    runtime.notion.initialize()
    job = runtime.jobs.dequeue(kind="notion.collection.initialize")
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path, request.url.params.get("start_cursor")))
        assert request.url.path == f"/v1/blocks/{PARENT_PAGE}/children"
        assert request.url.params.get("page_size") == "100"
        cursor = request.url.params.get("start_cursor")
        next_cursor = "cursor-2" if cursor is None else f"cursor-{int(cursor[-1]) + 1}"
        return httpx.Response(200, json={"has_more": True, "next_cursor": next_cursor, "results": [
            {"id": "ordinary_block", "type": "paragraph", "paragraph": {}}
        ]})

    adapter = NotionHttpTransport("fixture-only-token", transport=httpx.MockTransport(handler))
    platform.notion_transport = adapter
    runtime.notion.transport = adapter
    with adapter.job_scope(2.0):
        outcome = runtime.notion.process_job(job)
    runtime.jobs.fail(job, outcome.category or "fixture", retry=outcome.retry,
                      retry_after_seconds=outcome.retry_after_seconds)
    assert outcome.category == "NOTION_COLLECTION_SEARCH_INCOMPLETE"
    assert requests == [
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children", None),
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children", "cursor-2"),
        ("GET", f"/v1/blocks/{PARENT_PAGE}/children", "cursor-3"),
    ]
    status = runtime.notion.status()
    assert status["collection_state"] == "WAITING_USER"
    with runtime.session.connection() as db:
        row = db.execute("SELECT collection_create_attempted FROM notion_mirror WHERE singleton=1").fetchone()
    assert row["collection_create_attempted"] == 0


def test_notion_http_failures_are_retry_classified_and_sanitized():
    secret = "fixture-only-notion-token-4928"

    def failed_response(status, headers=None):
        def handler(request):
            assert request.headers["Authorization"] == f"Bearer {secret}"
            assert request.headers["Notion-Version"] == NOTION_VERSION
            return httpx.Response(status, json={"message": f"provider detail {secret}"}, headers=headers)
        return handler

    cases = [
        (403, {}, "NOTION_FORBIDDEN", False, False, None),
        (429, {"Retry-After": "7"}, "NOTION_RATE_LIMITED", True, False, 7),
    ]
    for status, headers, category, retryable, unknown, retry_after in cases:
        adapter = NotionHttpTransport(secret, transport=httpx.MockTransport(failed_response(status, headers)))
        with pytest.raises(NotionTransportError) as captured:
            adapter._request("POST", "/pages", {})
        error = captured.value
        assert (error.category, error.retryable, error.outcome_unknown, error.retry_after_seconds) == (
            category, retryable, unknown, retry_after,
        )
        assert secret not in str(error) and secret not in repr(error.__dict__)

    def timeout(request):
        assert request.headers["Authorization"] == f"Bearer {secret}"
        raise httpx.ReadTimeout("private response fixture", request=request)

    adapter = NotionHttpTransport(secret, transport=httpx.MockTransport(timeout))
    with pytest.raises(NotionTransportError) as captured:
        adapter.create_run_page("ds_fixture", _new_page_values("run_fixture", "marker"))
    error = captured.value
    assert error.category == "NOTION_TIMEOUT" and error.outcome_unknown is True and error.retryable is False
    assert secret not in str(error) and secret not in repr(error.__dict__)


def test_notion_transport_caps_streamed_response_body():
    class OversizedStream(httpx.AsyncByteStream):
        def __init__(self):
            self.closed = False

        async def __aiter__(self):
            yield b"x" * 600_000
            yield b"y" * 600_000

        async def aclose(self):
            self.closed = True

    class OversizedTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.stream = OversizedStream()

        async def handle_async_request(self, request):
            return httpx.Response(200, stream=self.stream)

    wire = OversizedTransport()
    adapter = NotionHttpTransport("fixture-only-token", transport=wire)
    with adapter.job_scope(2.0), pytest.raises(NotionTransportError) as captured:
        adapter._request("GET", "/fixture")
    assert captured.value.category == "NOTION_RESPONSE_TOO_LARGE"
    assert len(str(captured.value)) < 100
    assert wire.stream.closed


def test_production_http_adapter_matches_notion_data_source_contract_and_writes_owned_fields_only():
    title = "AI Experiment Runs · ws_fixture"
    marker = "ailab:workspace:ws_fixture:binding:1"
    run_marker = "ailab:run:ws_fixture:run_fixture"
    secret = "fixture-only-notion-token-4928"
    requests = []
    server_properties = {}
    query_has_more = False

    def rich_text(value):
        return [{"type": "text", "text": {"content": value}}]

    def response_properties(properties):
        response = {}
        for key, prop in properties.items():
            if "title" in prop:
                rows = [{"plain_text": item["text"]["content"]} for item in prop["title"]]
                response[key] = {"type": "title", "title": rows}
            elif "rich_text" in prop:
                rows = [{"plain_text": item["text"]["content"]} for item in prop["rich_text"]]
                response[key] = {"type": "rich_text", "rich_text": rows}
            else:
                response[key] = {"type": "number", "number": prop["number"]}
        return response

    def page_record(page_id="page_fixture"):
        props = dict(server_properties)
        props["Notes"] = {"type": "rich_text", "rich_text": [{"plain_text": "member authored"}]}
        return {"id": page_id, "url": "https://www.notion.so/page_fixture", "properties": props}

    def handler(request):
        nonlocal query_has_more
        assert request.headers["Authorization"] == f"Bearer {secret}"
        assert request.headers["Notion-Version"] == "2026-03-11"
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.url.path == f"/v1/blocks/{PARENT_PAGE}/children":
            assert request.url.params.get("page_size") == "100"
            if request.url.params.get("start_cursor") == "cursor-2":
                return httpx.Response(200, json={"has_more": False, "next_cursor": None, "results": [{
                    "id": "db_fixture", "type": "child_database",
                    "child_database": {"title": title},
                }]})
            return httpx.Response(200, json={"has_more": True, "next_cursor": "cursor-2", "results": [
                {"id": f"block_{index}", "type": "paragraph", "paragraph": {}}
                for index in range(10)
            ]})
        if request.url.path == "/v1/databases" and request.method == "POST":
            return httpx.Response(200, json={"id": "db_fixture"})
        if request.url.path == "/v1/databases/db_fixture":
            return httpx.Response(200, json={
                "id": "db_fixture", "url": "https://www.notion.so/db_fixture",
                "parent": {"type": "page_id", "page_id": PARENT_PAGE},
                "description": [{"plain_text": "AI Lab collection marker: " + marker}],
                "data_sources": [{"id": "ds_fixture"}],
            })
        if request.url.path == "/v1/data_sources/ds_fixture/query":
            return httpx.Response(200, json={"has_more": query_has_more, "results": [page_record()]})
        if request.url.path == "/v1/pages" and request.method == "POST":
            server_properties.clear()
            server_properties.update(response_properties(body["properties"]))
            server_properties["Notes"] = {"type": "rich_text", "rich_text": [{"plain_text": "member authored"}]}
            return httpx.Response(200, json=page_record())
        if request.url.path == "/v1/pages/page_fixture" and request.method == "GET":
            return httpx.Response(200, json=page_record())
        if request.url.path == "/v1/pages/page_fixture" and request.method == "PATCH":
            # The simulated remote preserves Notes while applying only the patch properties.
            server_properties.update(response_properties(body["properties"]))
            return httpx.Response(200, json=page_record())
        raise AssertionError("Unexpected fixture Notion endpoint")

    adapter = NotionHttpTransport(secret, transport=httpx.MockTransport(handler))
    assert adapter._timeout_seconds == 3.0
    found = adapter.find_collections(PARENT_PAGE, title, marker)
    assert len(found) == 1 and found[0].data_source_id == "ds_fixture"
    collection = adapter.create_collection(PARENT_PAGE, title, marker)
    assert collection.database_id == "db_fixture" and collection.data_source_id == "ds_fixture"
    create_db = next(body for method, path, body in requests if method == "POST" and path == "/v1/databases")
    assert create_db["parent"] == {"type": "page_id", "page_id": PARENT_PAGE}
    assert create_db["initial_data_source"]["properties"]["Name"] == {"title": {}}
    assert create_db["initial_data_source"]["properties"]["Notes"] == {"rich_text": {}}
    assert create_db["initial_data_source"]["properties"]["ETA seconds"] == {"number": {}}
    assert "AI Lab collection marker: " + marker in create_db["description"][0]["text"]["content"]

    values = _new_page_values("run_fixture", run_marker, measurements='{"processed_value":6.0}')
    server_properties.clear()
    server_properties.update(response_properties(adapter._encode_values(values)))
    pages = adapter.find_run_pages("ds_fixture", run_marker)
    query = next(body for method, path, body in requests if path == "/v1/data_sources/ds_fixture/query")
    assert query["filter"] == {"property": "AI Lab Create Marker", "rich_text": {"equals": run_marker}}
    assert query["page_size"] == 10 and pages[0].platform_values == values
    created = adapter.create_run_page("ds_fixture", values)
    assert created.page_id == "page_fixture" and created.platform_values == values
    create_page = next(body for method, path, body in requests if method == "POST" and path == "/v1/pages")
    assert create_page["parent"] == {"type": "data_source_id", "data_source_id": "ds_fixture"}
    assert set(create_page["properties"]) == OWNED_FIELDS
    assert "Notes" not in create_page["properties"]

    changed = {**values, "Measurements": '{"processed_value":8.0}'}
    adapter.update_run_page("page_fixture", changed)
    patch_body = next(body for method, path, body in requests if method == "PATCH" and path == "/v1/pages/page_fixture")
    assert set(patch_body["properties"]) == OWNED_FIELDS and "Notes" not in patch_body["properties"]
    assert adapter.get_run_page("page_fixture").platform_values == changed
    assert server_properties["Notes"]["rich_text"][0]["plain_text"] == "member authored"

    query_has_more = True
    with pytest.raises(NotionTransportError) as captured:
        adapter.find_run_pages("ds_fixture", run_marker)
    assert captured.value.category == "NOTION_RUN_SEARCH_INCOMPLETE"
    assert secret not in str(captured.value)


def test_secret_stays_out_of_settings_repr_api_cli_database_and_export(platform, monkeypatch, capsys, tmp_path):
    secret = "fixture-only-notion-token-4928"
    workspace = platform.workspaces.create(name="Secret isolation", slug="secret-isolation", actor_id="local-user")
    platform.settings = replace(platform.settings, notion_api_token=secret)
    adapter = NotionHttpTransport(secret)
    platform.notion_transport = adapter
    assert secret not in repr(platform.settings)

    with TestClient(create_app(platform=platform), base_url="http://127.0.0.1",
                    client=("127.0.0.1", 50000)) as client:
        assert client.get("/health").status_code == 200
        assert client.get(f"/v1/workspaces/{workspace.id}/notion").status_code == 200
        assert secret not in client.get("/health").text
        assert secret not in client.get(f"/v1/workspaces/{workspace.id}/health").text

        from agent_platform.apps.cli import __main__ as cli
        cli_calls = []

        class InProcessClient:
            def __init__(self, *args, **kwargs):
                pass
            def scope(self, workspace_id):
                return f"/v1/workspaces/{workspace_id}"
            def call(self, method, path, body=None, headers=None):
                cli_calls.append((method, path))
                response = client.request(method, path, json=body, headers=headers)
                if response.status_code >= 400:
                    raise AssertionError(f"scoped CLI fixture received {response.status_code}")
                return response.json()

        monkeypatch.setattr(cli, "ApiClient", InProcessClient)
        monkeypatch.setattr(cli, "read_config", lambda project: {})
        project = Path(__file__).resolve().parents[2]
        code = cli.main(["--project", str(project), "--workspace", workspace.id, "--json", "notion", "status"])
        output = capsys.readouterr().out
        assert code == 0 and cli_calls == [("GET", f"/v1/workspaces/{workspace.id}/notion")]
        assert secret not in output

    report = tmp_path.parent / f"{tmp_path.name}-markdown-export"
    build_report_exporter().export(platform.catalog.data_dir, workspace.id, report)
    assert secret not in (report / "report.md").read_text(encoding="utf-8")
    for path in (platform.catalog.path, platform.catalog.workspace_path(workspace.id)):
        assert secret.encode() not in Path(path).read_bytes()
    with closing(connect(platform.catalog.workspace_path(workspace.id))) as db:
        assert all(secret not in str(row) for row in db.execute("SELECT kind,payload,last_error FROM jobs"))


def test_cached_run_status_covers_off_unmapped_pending_uncertain_and_stale_binding(platform):
    workspace, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    run = _new_run(runtime, experiment)

    assert runtime.notion.run_status(run.id, run.version)["status"] == "DISABLED"
    _configured(runtime)
    assert runtime.notion.run_status(run.id, run.version)["status"] == "UNMAPPED"
    _initialize(runtime)

    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert not outcome.retry and not outcome.category
    calls_after_sync = transport.calls

    mapped = runtime.notion.run_status(run.id, run.version)
    assert mapped["status"] == "SYNCED"
    assert mapped["desired_version"] == mapped["acknowledged_version"] == run.version
    # The fixture's synthetic handle ("page_1") is not a UUID, so no page link is emitted.
    assert mapped["page_id"] is None and mapped["page_url"] is None
    assert mapped["collection_state"] == "READY"

    # A validated UUID becomes a canonical lowercase, dash-free public page URL.
    synthetic_page = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    with runtime.session.transaction(), runtime.session.connection() as db:
        db.execute("UPDATE notion_run_mirrors SET remote_page_id=? WHERE local_run_id=?", (synthetic_page, run.id))
    linked = runtime.notion.run_status(run.id, run.version)
    assert linked["page_id"] == synthetic_page.lower()
    assert linked["page_url"] == "https://www.notion.so/aaaaaaaabbbbccccddddeeeeeeeeeeee"

    newer = runtime.runs.heartbeat(run.id, metrics={"processed_value": 5.0}, eta_seconds=12, actor_id="local-user")
    pending = runtime.notion.run_status(run.id, newer.version)
    assert pending["status"] == "PENDING" and pending["pending"] is True
    assert pending["acknowledged_version"] < pending["current_run_version"]

    with runtime.session.transaction(), runtime.session.connection() as db:
        db.execute(
            "UPDATE notion_run_mirrors SET remote_page_id=NULL,create_state='UNCERTAIN',state='WAITING_USER' WHERE local_run_id=?",
            (run.id,),
        )
    uncertain = runtime.notion.run_status(run.id, newer.version)
    assert uncertain["status"] == "UNCERTAIN" and uncertain["page_url"] is None

    runtime.notion.configure("00aa00aa-1111-2222-3333-444444444444")
    stale = runtime.notion.run_status(run.id, newer.version)
    assert stale["status"] == "STALE_BINDING"
    assert stale["binding_version"] == 2 and stale["mirror_binding_version"] == 1
    assert stale["page_id"] is None and stale["page_url"] is None
    assert transport.calls == calls_after_sync


def test_run_notion_status_api_is_member_read_only_and_scopes_run_to_workspace(platform):
    workspace, runtime, experiment = setup_experiment(platform)
    run = _new_run(runtime, experiment)
    other_workspace, other_runtime, other_experiment = setup_experiment(platform)
    other_run = _new_run(other_runtime, other_experiment)
    platform.catalog.ensure_user("github:mirror-viewer", "mirror-viewer")
    platform.catalog.grant(workspace.id, "local-user", "github:mirror-viewer", "viewer")
    platform.settings = replace(
        platform.settings, auth_mode="github", github_client_id="fixture-id",
        github_client_secret="fixture-only", github_allowed_logins=("mirror-viewer",),
        public_url="https://team.example",
    )

    with TestClient(create_app(platform=platform), base_url="https://team.example") as client:
        token = platform.catalog.create_session("github:mirror-viewer")
        client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
        csrf = {"X-AI-Lab-CSRF": client.get("/v1/me").json()["csrf_token"]}
        route = f"/v1/workspaces/{workspace.id}/runs/{run.id}/notion"
        response = client.get(route)
        assert response.status_code == 200
        assert response.json()["status"] == "DISABLED"
        assert response.json()["current_run_version"] == run.version
        assert client.get(f"/v1/workspaces/{workspace.id}/runs/{other_run.id}/notion").status_code == 404
        assert client.get(f"/v1/workspaces/{workspace.id}/runs/missing/notion").status_code == 404
        assert client.post(f"/v1/workspaces/{workspace.id}/notion/initialize", json={}, headers=csrf).status_code == 403


def test_run_status_keeps_error_state_when_stored_revision_is_ahead_of_ack(platform):
    """A failed sync normally leaves desired > acknowledged; that must not mask the failure."""
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    transport.corrupt_readback = True
    transport.reject_updates = True
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_READBACK_MISMATCH"

    calls = transport.calls
    status = runtime.notion.run_status(run.id, run.version)
    assert status["status"] == "ERROR"
    assert status["error_category"] == "NOTION_READBACK_MISMATCH"
    assert status["acknowledged_version"] is None
    assert status["desired_version"] == run.version
    # Dirtiness is still reported, but only alongside the stored outcome.
    assert status["pending"] is True
    assert transport.calls == calls, "Reading cached status must not contact the vendor"


def test_run_status_keeps_waiting_user_state_when_create_is_not_uncertain(platform):
    """WAITING_USER survives even though the run revision is ahead of the acknowledged one."""
    _, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    marker = f"ailab:run:{runtime.session.workspace_id}:{run.id}"
    data_source_id = runtime.notion.status()["data_source_id"]
    for index in (1, 2):
        transport.pages[f"page_dup{index}"] = {
            "data_source_id": data_source_id,
            "values": {"AI Lab Run ID": run.id, "AI Lab Create Marker": marker},
            "member_fields": {},
        }
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_DUPLICATE_RUN_PAGE"

    calls = transport.calls
    status = runtime.notion.run_status(run.id, run.version)
    # The create outcome is not ambiguous here, so WAITING_USER is the state that must show.
    assert status["create_state"] != "UNCERTAIN"
    assert status["status"] == "WAITING_USER"
    assert status["error_category"] == "NOTION_DUPLICATE_RUN_PAGE"
    assert status["desired_version"] == run.version and status["acknowledged_version"] is None
    assert status["pending"] is True
    assert transport.calls == calls, "Reading cached status must not contact the vendor"


def test_run_status_keeps_running_state_for_a_real_claimed_create(platform):
    """An in-flight create holds RUNNING even while the local revision is unacknowledged."""
    _, runtime, experiment = setup_experiment(platform)
    runtime = _install_fixture(platform, runtime)[0]
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    runtime.notion.request_sync()
    job = runtime.jobs.dequeue(kind="notion.runs.sync")
    assert job is not None
    binding_version = runtime.notion.status()["binding_version"]
    marker = f"ailab:run:{runtime.session.workspace_id}:{run.id}"
    snapshot = runtime.notion._snapshot(run)
    mirror = runtime.notion.store.prepare_run(
        job.id, binding_version, job.lease_token, run.id, run.version, marker, snapshot,
        runtime.notion._digest(snapshot),
    )
    assert mirror is not None
    assert runtime.notion.store.mark_run_create_intent(
        job.id, binding_version, job.lease_token, run.id, mirror.desired_version, mirror.desired_hash,
    )

    status = runtime.notion.run_status(run.id, run.version)
    assert status["create_state"] == "CREATE_INTENT"
    assert status["status"] == "RUNNING"
    assert status["desired_version"] == run.version and status["acknowledged_version"] is None
    assert status["pending"] is True
    runtime.jobs.fail(job, "fixture ended mid-create", retry=False)


def test_run_notion_status_api_reports_stored_error_with_stale_ack(platform):
    """The cached member read route reports the real outcome, not a synthesised PENDING."""
    workspace, runtime, experiment = setup_experiment(platform)
    runtime, transport = _install_fixture(platform, runtime)
    _configured(runtime)
    _initialize(runtime)
    run = _new_run(runtime, experiment)
    transport.corrupt_readback = True
    transport.reject_updates = True
    runtime.notion.request_sync()
    _, outcome = _service_job(runtime, "notion.runs.sync")
    assert outcome.category == "NOTION_READBACK_MISMATCH"

    calls = transport.calls
    with TestClient(create_app(platform=platform), base_url="http://127.0.0.1",
                    client=("127.0.0.1", 50000)) as client:
        response = client.get(f"/v1/workspaces/{workspace.id}/runs/{run.id}/notion")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ERROR"
    assert body["error_category"] == "NOTION_READBACK_MISMATCH"
    assert body["acknowledged_version"] is None and body["desired_version"] == run.version
    assert body["pending"] is True
    assert transport.calls == calls, "The cached read route must not contact the vendor"
