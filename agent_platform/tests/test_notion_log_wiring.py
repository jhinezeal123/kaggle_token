"""N2 WIRING: the app lane, the scoped API/CLI and the bounded automatic producer.

Every case runs against real temporary SQLite files (catalog + workspace) and, for
the API/CLI cases, a real uvicorn server on an ephemeral loopback port that this
module owns and stops in teardown. Nothing here contacts Notion: the only
transport is a local fixture, and a socket guard turns any non-loopback connect or
name-resolution attempt into a failure.

Scheduler policy for this module (documented once, applied everywhere):
`Platform.initialize()` starts the real coordinator scheduler; every fixture stops
it immediately and calls `Platform._dispatch_jobs()` explicitly instead. No case
asserts the production 0.5 s cadence — the cases assert the decisions one tick
makes, which is what this wiring owns.
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_platform.apps import bootstrap
from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.application.notion_logs import NotionLogService
from agent_platform.tests.test_notion_logs import FakeNotion


PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCAL_USER = "local-user"
TOKEN = "fixture-notion-token-not-real-000000"
PARENT = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
PAGE = "4ed281b5-5ea0-8196-b28e-f480fc93c926"
DS = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
NOW = "2026-10-05T00:00:00.000000+00:00"
LOG_KIND = "notion.logs.sync"
MIRROR_KIND = "notion.collection.initialize"
ALLOWED = ("coordinator@example.com", "wsowner@example.com", "member@example.com",
           "viewer@example.com", "outsider@example.com")
COORD_LOGIN, WS_OWNER, MEMBER, VIEWER, OUTSIDER = ALLOWED
COORD_ID = tailscale_actor_id(COORD_LOGIN)
PUBLIC = "https://qa-coordinator.example.ts.net"   # the canonical shared-mode origin
EXECUTION = {
    "notebook_type": "Processing", "source_sha256": "a" * 64, "data_path_sha256": "b" * 64,
    "evaluation": {"metric": "processed_value", "synthetic_data_policy": "fixture-generated"},
}


def _page(index):
    return f"{index:08d}-2222-3333-4444-555555555555"


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("An access read must never refresh accounts")


class _NoTransport:
    """Any use of the transport is a failure: this path must not call out at all."""

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        def boom(*args, **kwargs):
            raise AssertionError(f"transport.{name} must not be reached")
        return boom


def _free_port():
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _port_closed(port):
    with closing(socket.socket()) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _wait_ready(base, timeout=40.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(base + "/health", timeout=2.0).status_code == 200:
                return
        except Exception:
            time.sleep(0.05)
    raise AssertionError("the owned loopback API did not become ready")


def _loopback_host(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ConnectGuard:
    """Fails the case on any non-loopback connect or lookup; records every attempt."""

    def __init__(self):
        self.attempts, self.external = [], []

    def install(self, monkeypatch):
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        original_getaddrinfo = socket.getaddrinfo

        def record(address):
            host = address[0] if isinstance(address, tuple) and address else str(address)
            port = address[1] if isinstance(address, tuple) and len(address) > 1 else 0
            self.attempts.append((str(host), port))
            if not _loopback_host(str(host)):
                self.external.append((str(host), port))
                raise AssertionError(f"non-loopback connection attempted: {host}:{port}")

        def connect(sock, address):
            record(address)
            return original_connect(sock, address)

        def connect_ex(sock, address):
            record(address)
            return original_connect_ex(sock, address)

        def getaddrinfo(host, port, *args, **kwargs):
            if not _loopback_host(str(host)):
                self.external.append((str(host), port))
                raise AssertionError(f"non-loopback name resolution attempted: {host}")
            return original_getaddrinfo(host, port, *args, **kwargs)

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        return self


@pytest.fixture
def guard(monkeypatch):
    return ConnectGuard().install(monkeypatch)


@contextmanager
def loopback_api(platform, port):
    """One owned in-process uvicorn server; the port is provably released after."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        create_app(platform=platform), host="127.0.0.1", port=port, log_level="warning",
        access_log=False, lifespan="on", proxy_headers=False,
    ))
    thread = threading.Thread(target=server.run, name="n2-wiring-uvicorn", daemon=True)
    thread.start()
    try:
        _wait_ready(f"http://127.0.0.1:{port}")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        assert not thread.is_alive(), "the owned API server did not stop"
        assert _port_closed(port), f"port {port} is still bound after teardown"


class Clock:
    def __init__(self, start=1_000.0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


@dataclass
class Harness:
    platform: Platform
    workspace_id: str
    experiment_id: str
    run_id: str

    @property
    def runtime(self):
        return self.platform.workspace(self.workspace_id)

    def swap_transport(self, transport):
        """Install a local transport, then rebuild the runtime over it."""
        self.platform.notion_transport = transport
        return self.runtime

    @contextmanager
    def _write(self):
        """Seed rows through one session object, exactly like a service does.

        The runtime must be resolved exactly once: `SQLiteSession` holds its
        connection in a per-instance context variable, so re-deriving the runtime
        between `transaction()` and `connection()` would open a second connection
        and block the write against the transaction's own `BEGIN IMMEDIATE`.
        """
        session = self.runtime.session
        with session.transaction(), session.connection() as db:
            yield db

    def sql(self, statement, parameters=()):
        with self._write() as db:
            return db.execute(statement, parameters)

    def bind(self, *, enabled=True, collection_state="READY", data_source=DS):
        with self._write() as db:
            db.execute("DELETE FROM notion_mirror")
            db.execute(
                "INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_state,"
                "data_source_id) VALUES(1,?,1,?,?,?)",
                (1 if enabled else 0, PARENT, collection_state, data_source))

    def map_run(self, run_id, *, page=PAGE, create_state="ACK"):
        with self._write() as db:
            db.execute(
                "INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,"
                "create_state,desired_version,desired_hash,desired_snapshot,acknowledged_version,"
                "acknowledged_hash,state,updated_at) VALUES(1,?,?,?,?,1,?,?,1,?,'SYNCED',?)",
                (run_id, page, f"ailab:run:{self.workspace_id}:{run_id}", create_state,
                 "a" * 64, json.dumps({}), "a" * 64, NOW))

    def log_row(self, run_id, *, acknowledged_through, state="SYNCED", toggle_phase="READY",
                pending_phase=None, toggle_block_id=None, error_category=None, page=PAGE):
        with self._write() as db:
            db.execute(
                "INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,toggle_block_id,"
                "toggle_marker,toggle_phase,acknowledged_through,pending_phase,state,error_category,updated_at)"
                " VALUES(1,?,?,?,?,?,?,?,?,?,?)",
                (run_id, page, toggle_block_id, f"ailab:logs:{self.workspace_id}:{run_id}:v1",
                 toggle_phase, acknowledged_through, pending_phase, state, error_category, NOW))

    def logs(self, run_id, *, count, start=1):
        with self._write() as db:
            for sequence in range(start, start + count):
                db.execute(
                    "INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                    (run_id, sequence, NOW, "INFO", f"line {sequence}"))

    def jobs(self, kind=LOG_KIND):
        with self.runtime.session.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,state,payload,attempts,last_error FROM jobs WHERE kind=? ORDER BY id", (kind,))]

    def counts(self, kind=LOG_KIND):
        result: dict[str, int] = {}
        for row in self.jobs(kind):
            result[row["state"]] = result.get(row["state"], 0) + 1
        return result

    def log_sync(self, run_id):
        with self.runtime.session.connection() as db:
            row = db.execute(
                "SELECT * FROM notion_log_syncs WHERE local_run_id=? ORDER BY binding_version DESC",
                (run_id,)).fetchone()
            return dict(row) if row else None

    def launch_run(self, index=0):
        """One more real run whose queued submission is settled so no executor starts."""
        runtime = self.runtime
        experiment = runtime.experiments.require(self.experiment_id)
        run = runtime.runs.launch(experiment.id, provider="local", actor_id=LOCAL_USER,
                                  execution_spec=EXECUTION)
        submit = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        if submit is not None:
            runtime.jobs.ack(submit)
        self.map_run(run.id, page=_page(index + 1))
        self.logs(run.id, count=1)
        return run.id

    def tick(self):
        self.platform._dispatch_jobs()

    def drain_lane(self, timeout=20.0):
        worker = self.platform._notion_worker
        if worker is not None:
            worker.join(timeout=timeout)
            assert not worker.is_alive(), "the single Notion lane did not finish in time"


def _build_platform(tmp_path, monkeypatch, *, extras=None, port=None):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    overrides = {"notion_api_token": TOKEN, **(extras or {})}
    if port:
        overrides["public_url"] = f"http://127.0.0.1:{port}"
    platform = Platform(Settings(catalog_path=Path(tmp_path) / "catalog.sqlite3", **overrides))
    platform.initialize()
    platform.scheduler.stop()
    return platform


def _create_workspace(platform, *, slug, actor_id=LOCAL_USER):
    workspace = platform.workspaces.create(name=slug, slug=slug, actor_id=actor_id)
    platform.catalog.provision(workspace.id)
    return workspace


def _create_run(platform, workspace_id, *, actor_id=LOCAL_USER):
    runtime = platform.workspace(workspace_id)
    experiment = runtime.experiments.create(workspace_id=workspace_id, name="baseline",
                                            objective="score", actor_id=actor_id)
    runtime.experiments.attach_code(experiment.id, code_ref="abc123", notebook_path="fixture.ipynb",
                                    actor_id=actor_id)
    run = runtime.runs.launch(experiment.id, provider="local", actor_id=actor_id, execution_spec=EXECUTION)
    submit = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    if submit is not None:
        runtime.jobs.ack(submit)
    return experiment.id, run.id


def _harness(tmp_path, monkeypatch, *, extras=None, port=None, slug="wiring"):
    platform = _build_platform(tmp_path, monkeypatch, extras=extras, port=port)
    workspace = _create_workspace(platform, slug=slug)
    experiment_id, run_id = _create_run(platform, workspace.id)
    return Harness(platform, workspace.id, experiment_id, run_id)


@pytest.fixture
def local(tmp_path, monkeypatch):
    harness = _harness(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.platform.close()


# --------------------------------------------------------------------------------- composition


def test_the_platform_composes_the_log_mirror_over_the_workspace_file(local):
    """One runtime, one workspace session, one shared transport, one local log reader."""
    runtime = local.runtime
    assert isinstance(runtime.notion_logs, NotionLogService)
    assert runtime.notion_logs.workspace_id == local.workspace_id
    assert runtime.notion_logs.store.session is runtime.session
    assert runtime.notion_logs.store.jobs is runtime.jobs
    assert runtime.notion_logs.logs is runtime.workbench
    assert runtime.notion_logs.transport is local.platform.notion_transport
    assert runtime.notion_logs.transport is runtime.notion.transport


def test_no_token_means_no_integration_job_is_created(tmp_path, monkeypatch):
    """A coordinator without a configured token never queues an integration intent."""
    harness = _harness(tmp_path, monkeypatch, extras={"notion_api_token": ""})
    try:
        harness.bind()
        harness.map_run(harness.run_id)
        harness.logs(harness.run_id, count=2)
        assert harness.platform._notion_configured is False
        harness.platform._queue_notion_log_deltas()
        assert harness.jobs() == []
    finally:
        harness.platform.close()


# ------------------------------------------------------------------------------------- producer


def test_a_new_delta_after_ack_and_a_fresh_mapping_are_both_queued(local, monkeypatch):
    """New retained rows after the acknowledged cursor, and a mapped run never synced."""
    clock = Clock()
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
    local.bind()
    local.map_run(local.run_id)
    local.logs(local.run_id, count=3)
    local.log_row(local.run_id, acknowledged_through=3)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {}

    clock.advance(11.0)   # each pass is rate-gated per workspace, so reopen the interval
    local.logs(local.run_id, count=2, start=4)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"pending": 1}
    assert json.loads(local.jobs()[0]["payload"]) == {"binding_version": 1, "run_id": local.run_id}

    # A mapped run that was never synced is a delta candidate of its own.
    clock.advance(11.0)
    fresh = local.launch_run(0)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"pending": 2}
    assert {json.loads(job["payload"])["run_id"] for job in local.jobs()} == {local.run_id, fresh}


def test_an_unsettled_intent_is_coalesced_and_never_duplicated(local, monkeypatch):
    """A pending claim, and an expired-but-unsettled one, are reused, not doubled."""
    clock = Clock()
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
    local.bind()
    local.map_run(local.run_id)
    local.logs(local.run_id, count=2)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"pending": 1}

    clock.advance(11.0)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"pending": 1}

    claimed = local.runtime.jobs.dequeue(kind=LOG_KIND)
    assert claimed is not None
    local.sql("UPDATE jobs SET leased_until=? WHERE id=?",
              ((datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat(), claimed.id))
    clock.advance(11.0)
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"running": 1}, "the producer never creates a second intent for one run"


@pytest.mark.parametrize("shape", [
    "pinned_batch", "uncertain_append", "waiting_user", "error_state", "toggle_send_intent",
    "disabled_binding", "uninitialized_binding", "no_ack_mapping", "no_page_id",
])
def test_blocked_shapes_are_never_auto_queued(local, shape):
    """Pinned, ambiguous, failed, unbound or unmapped shapes need an owner decision."""
    local.bind(enabled=shape != "disabled_binding",
               collection_state="CONFIGURED" if shape == "uninitialized_binding" else "READY")
    if shape != "no_ack_mapping":
        local.map_run(local.run_id)
    if shape == "no_page_id":
        local.sql("UPDATE notion_run_mirrors SET remote_page_id=NULL")
    local.logs(local.run_id, count=4)
    if shape == "pinned_batch":
        local.log_row(local.run_id, acknowledged_through=1, state="PENDING", toggle_phase="PREPARED",
                      pending_phase="PREPARED")
    elif shape == "uncertain_append":
        local.log_row(local.run_id, acknowledged_through=1, state="WAITING_USER", toggle_phase="UNCERTAIN",
                      pending_phase="UNCERTAIN")
    elif shape == "waiting_user":
        local.log_row(local.run_id, acknowledged_through=1, state="WAITING_USER", toggle_phase="WAITING_USER")
    elif shape == "error_state":
        local.log_row(local.run_id, acknowledged_through=1, state="ERROR", toggle_phase="ERROR",
                      error_category="NOTION_FORBIDDEN")
    elif shape == "toggle_send_intent":
        local.log_row(local.run_id, acknowledged_through=1, state="RUNNING", toggle_phase="SEND_INTENT")
    local.platform._queue_notion_log_deltas()
    assert local.jobs() == []


def test_one_pass_creates_at_most_ten_intents(local, monkeypatch):
    """The bound is on returned candidates and created intents, not on rows examined."""
    clock = Clock()
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
    local.bind()
    runs = [local.launch_run(index) for index in range(12)]
    local.platform._queue_notion_log_deltas()
    assert local.counts() == {"pending": 10}

    # The next pass must not starve the two runs the bound left behind: an unsettled
    # intent is ordered last, so the remaining candidates are served first.
    clock.advance(11.0)
    local.platform._queue_notion_log_deltas()
    assert sum(local.counts().values()) == 12
    assert {json.loads(job["payload"])["run_id"] for job in local.jobs()} == set(runs)


def test_the_producer_runs_at_most_once_per_workspace_per_interval(local, monkeypatch):
    """A monotonic gate, not a durable cursor: one pass per workspace per interval."""
    clock = Clock()
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
    local.bind()
    local.launch_run(0)
    local.platform._queue_notion_log_deltas()
    first_pass = sum(local.counts().values())
    assert first_pass >= 1

    clock.advance(9.0)
    local.launch_run(1)
    local.platform._queue_notion_log_deltas()
    assert sum(local.counts().values()) == first_pass, "a second pass inside the interval is refused"

    clock.advance(2.0)
    local.platform._queue_notion_log_deltas()
    assert sum(local.counts().values()) == 2, "the interval reopening lets the waiting run queue"


def test_the_producer_skips_a_gated_workspace_and_serves_the_next_one(tmp_path, monkeypatch):
    """At most one workspace per tick, but a gated first choice never blocks the rest."""
    clock = Clock()
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
    platform = _build_platform(tmp_path, monkeypatch)
    workspaces = [_create_workspace(platform, slug=slug) for slug in ("alpha", "beta")]
    harnesses = [Harness(platform, workspace.id, *_create_run(platform, workspace.id))
                 for workspace in workspaces]
    try:
        for index, item in enumerate(harnesses):
            item.bind()
            item.map_run(item.run_id, page=_page(index + 1))
            item.logs(item.run_id, count=1)
        first = platform.catalog.ready_workspace_ids()[0]
        platform._notion_log_queue_at[first] = clock()
        platform._queue_notion_log_deltas()
        served = [item for item in harnesses if item.counts()]
        assert len(served) == 1 and served[0].workspace_id != first, "the gated workspace blocked the tick"

        for _ in range(3):
            clock.advance(11.0)
            platform._queue_notion_log_deltas()
        assert [item.counts() for item in harnesses] == [{"pending": 1}, {"pending": 1}]
    finally:
        platform.close()


def test_a_failing_workspace_never_stops_the_tick(tmp_path, monkeypatch):
    """One broken workspace is logged and skipped; the other one is still served."""
    platform = _build_platform(tmp_path, monkeypatch)
    healthy = _create_workspace(platform, slug="healthy")
    broken = _create_workspace(platform, slug="broken")
    good = Harness(platform, healthy.id, *_create_run(platform, healthy.id))
    try:
        good.bind()
        good.map_run(good.run_id)
        good.logs(good.run_id, count=1)
        platform.catalog.workspace_path(broken.id).unlink()
        platform._notion_log_queue_at.clear()
        for _ in range(4):
            platform._queue_notion_log_deltas()
            platform._notion_log_queue_at.clear()
        assert good.counts() == {"pending": 1}
    finally:
        platform.close()


# --------------------------------------------------------------------------------------- lane


def test_the_lane_dispatches_a_log_job_through_the_log_service_and_acks_it(local):
    """End to end in-process: durable intent -> one lane thread -> positive ack."""
    local.bind()
    local.map_run(local.run_id)
    local.logs(local.run_id, count=2)
    transport = FakeNotion(run_id=local.run_id, marker=f"ailab:run:{local.workspace_id}:{local.run_id}")
    runtime = local.swap_transport(transport)
    runtime.notion_logs.request_sync(run_id=local.run_id)
    assert local.counts() == {"pending": 1}

    local.tick()
    local.drain_lane()

    assert local.counts() == {"done": 1}
    row = local.log_sync(local.run_id)
    assert row["state"] == "SYNCED" and row["acknowledged_through"] == 2
    assert transport.kinds()[0] == "get_page_ref"
    assert "create_logs_toggle" in transport.kinds()
    assert transport.toggle_ids(), "the lane created the collapsed logs toggle"
    assert local.platform._notion_worker is not None
    assert local.platform._notion_worker.name == "ailab-notion-sync"


def test_an_unknown_notion_job_kind_fails_closed_without_touching_the_transport(local):
    runtime = local.swap_transport(_NoTransport())
    job = runtime.jobs.enqueue("notion.logs.rotate", {"run_id": local.run_id})
    local.tick()
    local.drain_lane()
    assert local.jobs("notion.logs.rotate")[0]["state"] == "pending", "the lane serves only known kinds"

    claimed = runtime.jobs.dequeue(kind="notion.logs.rotate")
    assert claimed is not None and claimed.id == job.id
    Platform._process_notion_job(runtime, claimed)
    row = local.jobs("notion.logs.rotate")[0]
    assert (row["id"], row["state"], row["last_error"]) == (job.id, "failed", "NOTION_UNKNOWN_JOB")


def test_the_lane_rotates_the_kind_preference_inside_one_workspace(local, monkeypatch):
    """A continuous metadata stream in one workspace cannot starve its own log job."""
    dispatched = []

    def record(runtime, job):
        dispatched.append((runtime.session.workspace_id, job.kind))
        runtime.jobs.ack(job)

    monkeypatch.setattr(Platform, "_process_notion_job", staticmethod(record))
    runtime = local.runtime
    for _ in range(5):
        runtime.jobs.enqueue(MIRROR_KIND, {"binding_version": 1})
    runtime.jobs.enqueue(LOG_KIND, {"binding_version": 1, "run_id": local.run_id})
    for _ in range(3):
        local.tick()
        local.drain_lane()
    assert len(dispatched) == 3, "one job per tick, never two"
    assert (local.workspace_id, LOG_KIND) in dispatched


def test_workspace_rotation_stops_a_metadata_workspace_from_starving_another(tmp_path, monkeypatch):
    """Two workspaces, one endless metadata stream: the other one still reaches the lane."""
    dispatched = []

    def record(runtime, job):
        dispatched.append((runtime.session.workspace_id, job.kind))
        runtime.jobs.ack(job)

    monkeypatch.setattr(Platform, "_process_notion_job", staticmethod(record))
    platform = _build_platform(tmp_path, monkeypatch)
    alpha = _create_workspace(platform, slug="alpha")
    beta = _create_workspace(platform, slug="beta")
    try:
        for _ in range(30):
            platform.workspace(alpha.id).jobs.enqueue(MIRROR_KIND, {"binding_version": 1})
        platform.workspace(beta.id).jobs.enqueue(LOG_KIND, {"binding_version": 1, "run_id": "run_beta"})
        for _ in range(4):
            platform._dispatch_jobs()
            worker = platform._notion_worker
            if worker is not None:
                worker.join(timeout=10)
                assert not worker.is_alive()
        assert (beta.id, LOG_KIND) in dispatched
        assert len(dispatched) >= 2, "the lane kept working while the stream continued"
    finally:
        platform.close()


def test_three_workspaces_and_three_kinds_are_all_served_within_a_bounded_sequence(tmp_path, monkeypatch):
    """The aliasing case the one/two-workspace tests cannot see.

    With three workspaces and three kinds, a single global kind cursor advances in
    lockstep with the workspace index, so every workspace would pin one fixed kind
    forever and a workspace whose metadata stream never runs dry would never serve
    its own log jobs. Each workspace must reach all three kinds within a bounded
    sequence, with exactly one job per tick and never two Notion threads.
    """
    dispatched = []

    def record(runtime, job):
        dispatched.append((runtime.session.workspace_id, job.kind))
        runtime.jobs.ack(job)

    monkeypatch.setattr(Platform, "_process_notion_job", staticmethod(record))
    platform = _build_platform(tmp_path, monkeypatch)
    workspaces = [_create_workspace(platform, slug=slug) for slug in ("alias-a", "alias-b", "alias-c")]
    expected_pairs = len(workspaces) * len(bootstrap._NOTION_JOB_KINDS)
    try:
        # Every workspace has all three kinds available on every tick, so no dispatch
        # below can be explained by some other queue running dry.
        for workspace in workspaces:
            runtime = platform.workspace(workspace.id)
            for _ in range(5):
                for kind in bootstrap._NOTION_JOB_KINDS:
                    runtime.jobs.enqueue(kind, {"binding_version": 1, "run_id": "run_" + workspace.id[-4:]})
        assert set(platform.catalog.ready_workspace_ids()) == {workspace.id for workspace in workspaces}
        first_full = 0
        for tick in range(1, 13):
            previous = platform._notion_worker
            platform._dispatch_jobs()
            worker = platform._notion_worker
            if previous is not None and worker is not previous:
                assert not previous.is_alive(), f"tick {tick} started a second Notion thread"
            if worker is not None:
                worker.join(timeout=10)
                assert not worker.is_alive(), f"tick {tick} left its Notion thread running"
            assert len(dispatched) == tick, f"tick {tick} dispatched {len(dispatched) - tick + 1} jobs"
            if not first_full and len(set(dispatched)) == expected_pairs:
                first_full = tick
        served = {workspace.id: {kind for workspace_id, kind in dispatched if workspace_id == workspace.id}
                  for workspace in workspaces}
        assert first_full, f"some workspace-kind pair was never served: {sorted(set(dispatched))}"
        assert first_full <= 12, f"the last pair needed {first_full} dispatches"
        assert all(kinds == set(bootstrap._NOTION_JOB_KINDS) for kinds in served.values()), served
        assert len(dispatched) == 12
    finally:
        platform.close()


def test_the_lane_is_single_and_a_held_attempt_never_blocks_cancel(local, monkeypatch):
    """One Notion thread at a time; holding it does not hold the other lanes."""
    started, release = threading.Event(), threading.Event()

    def hold(runtime, job):
        started.set()
        assert release.wait(timeout=20)
        runtime.jobs.ack(job)

    monkeypatch.setattr(Platform, "_process_notion_job", staticmethod(hold))
    runtime = local.runtime
    runtime.jobs.enqueue(LOG_KIND, {"binding_version": 1, "run_id": local.run_id})
    local.tick()
    assert started.wait(timeout=5)
    held = local.platform._notion_worker

    cancel = runtime.jobs.enqueue("run.cancel", {"run_id": local.run_id})
    began = time.monotonic()
    local.tick()
    elapsed = time.monotonic() - began

    assert local.platform._notion_worker is held, "a second Notion worker started while the lane was busy"
    assert elapsed < 5.0, "the dispatch tick waited on the held attempt"
    assert local.jobs("run.cancel")[0]["state"] in {"running", "done"}
    assert held.is_alive(), "the held attempt stayed in flight while the tick ran"
    release.set()
    local.drain_lane()
    assert local.counts() == {"done": 1}
    assert cancel.id in {row["id"] for row in local.jobs("run.cancel")}


def test_a_repeated_outage_defers_with_a_static_state_and_keeps_one_pinned_batch(local):
    """A definite refusal defers the same attempt: one intent, one unchanged batch."""
    local.bind()
    local.map_run(local.run_id)
    local.logs(local.run_id, count=2)
    transport = FakeNotion(run_id=local.run_id, marker=f"ailab:run:{local.workspace_id}:{local.run_id}")
    runtime = local.swap_transport(transport)
    runtime.notion_logs.request_sync(run_id=local.run_id)

    transport.append_behavior = "rate_limited"
    local.tick()
    local.drain_lane()
    first = local.log_sync(local.run_id)
    assert first["state"] == "PENDING" and first["pending_phase"] == "PREPARED"
    assert first["pending_payload"] is not None and first["error_category"] == "NOTION_RATE_LIMITED"
    assert local.counts() == {"pending": 1}, "a retryable outage leaves the durable intent pending"
    appends = [call for call in transport.calls if call[0] == "append_log_parts"]
    assert len(appends) == 1, "one attempt dispatched the batch once"
    assert transport.kinds().count("create_logs_toggle") == 1

    # Only the lane's own backoff stands between the retry and the pinned batch.
    local.sql("UPDATE jobs SET state='pending',available_at=?,attempts=0 WHERE id=?",
              ("2000-01-01T00:00:00.000000+00:00", local.jobs()[0]["id"]))
    transport.append_behavior = "rate_limited"
    local.tick()
    local.drain_lane()
    second = local.log_sync(local.run_id)
    assert second["pending_payload"] == first["pending_payload"], "the pinned batch is byte exact"
    assert second["pending_sha256"] == first["pending_sha256"]
    assert second["pending_phase"] == "PREPARED" and second["state"] == "PENDING"
    assert len([call for call in transport.calls if call[0] == "append_log_parts"]) == 2
    assert transport.kinds().count("create_logs_toggle") == 1, "a retry never duplicates the toggle"
    assert local.counts() == {"pending": 1}, "the retry reuses one durable intent"


def test_an_ambiguous_timeout_parks_the_row_and_keeps_the_pinned_bytes(local):
    """Unknown outcome -> UNCERTAIN with the exact pinned batch; nothing is re-sent."""
    local.bind()
    local.map_run(local.run_id)
    local.logs(local.run_id, count=2)
    transport = FakeNotion(run_id=local.run_id, marker=f"ailab:run:{local.workspace_id}:{local.run_id}")
    runtime = local.swap_transport(transport)
    runtime.notion_logs.request_sync(run_id=local.run_id)

    transport.append_behavior = "timeout_before_commit"
    local.tick()
    local.drain_lane()
    parked = local.log_sync(local.run_id)
    assert parked["state"] == "WAITING_USER" and parked["pending_phase"] == "UNCERTAIN"
    assert parked["required_action"], "a static required action is recorded"
    assert local.counts().get("pending", 0) == 0 and local.counts().get("running", 0) == 0, \
        "an ambiguous outcome is never auto-retried"
    pinned = parked["pending_payload"]
    appends = len([call for call in transport.calls if call[0] == "append_log_parts"])

    # Even an explicit owner request may only read back while the phase is ambiguous.
    runtime.notion_logs.request_sync(run_id=local.run_id)
    local.tick()
    local.drain_lane()
    assert len([call for call in transport.calls if call[0] == "append_log_parts"]) == appends, \
        "an ambiguous phase is never re-sent, not even on request"
    rechecked = local.log_sync(local.run_id)
    assert rechecked["pending_payload"] == pinned and rechecked["pending_phase"] == "UNCERTAIN"
    assert rechecked["state"] == "WAITING_USER"


def test_a_restart_keeps_the_pinned_bytes_exactly_and_verifies_positively(tmp_path, monkeypatch):
    """Closing and reopening the coordinator changes no pinned byte, and read-back settles it."""
    harness = _harness(tmp_path, monkeypatch)
    platform = harness.platform
    harness.bind()
    harness.map_run(harness.run_id)
    harness.logs(harness.run_id, count=3)
    transport = FakeNotion(run_id=harness.run_id,
                           marker=f"ailab:run:{harness.workspace_id}:{harness.run_id}")
    runtime = harness.swap_transport(transport)
    runtime.notion_logs.request_sync(run_id=harness.run_id)
    transport.append_behavior = "vanish_after_commit"
    harness.tick()
    harness.drain_lane()
    before = harness.log_sync(harness.run_id)
    assert before["state"] == "WAITING_USER" and before["pending_phase"] == "SEND_INTENT"
    assert before["pending_payload"] and before["toggle_block_id"]
    platform.close()

    restarted = _build_platform(tmp_path, monkeypatch)
    try:
        restarted.notion_transport = transport
        runtime_after = restarted.workspace(harness.workspace_id)
        after = harness.log_sync(harness.run_id)
        assert after["pending_payload"] == before["pending_payload"]
        assert after["pending_sha256"] == before["pending_sha256"]
        assert after["toggle_block_id"] == before["toggle_block_id"]
        assert after["state"] == "WAITING_USER" and after["pending_phase"] == "SEND_INTENT"
        assert hashlib.sha256(after["pending_payload"].encode("utf-8")).hexdigest() == after["pending_sha256"]
        assert runtime_after.notion_logs.status(harness.run_id)["state"] == "WAITING_USER"

        # A positive read-back of the exact pinned parts is the only way this settles.
        appends = len([call for call in transport.calls if call[0] == "append_log_parts"])
        runtime_after.notion_logs.request_sync(run_id=harness.run_id)
        job = runtime_after.jobs.dequeue(kind=LOG_KIND)
        assert job is not None
        outcome = runtime_after.notion_logs.process_job(job)
        assert not outcome.retry and not outcome.category
        runtime_after.jobs.ack(job)
        assert len([call for call in transport.calls if call[0] == "append_log_parts"]) == appends, \
            "recovery verified the batch without dispatching a second write"
        settled = harness.log_sync(harness.run_id)
        assert settled["state"] == "SYNCED" and settled["acknowledged_through"] == 3
        assert settled["pending_payload"] is None and settled["recovery_reason"] is None
    finally:
        restarted.close()


# ---------------------------------------------------------------------------------- API + CLI


@pytest.fixture
def shared(tmp_path, monkeypatch):
    """Coordinator-owned workspace with a workspace owner, member, viewer and an outsider.

    Shared mode runs through the app's own `TestClient` pattern (the configured HTTPS
    origin as `base_url`, a loopback client address) exactly like
    `test_tailscale_access.py`: the Serve audience check needs the shared origin's Host
    header, which a plain loopback socket cannot present without a proxy shim, so the
    real-socket path is covered by the local-mode CLI case and the teardown case.
    """
    platform = _build_platform(tmp_path, monkeypatch, extras={
        "auth_mode": "tailscale", "tailscale_allowed_logins": ALLOWED,
        "tailscale_owner_login": COORD_LOGIN, "public_url": PUBLIC,
    })
    main = _create_workspace(platform, slug="shared", actor_id=COORD_ID)
    other = _create_workspace(platform, slug="other", actor_id=COORD_ID)
    platform.catalog.add_owner_membership(main.id, tailscale_actor_id(WS_OWNER))
    platform.catalog.grant(main.id, COORD_ID, tailscale_actor_id(MEMBER), "member")
    platform.catalog.grant(main.id, COORD_ID, tailscale_actor_id(VIEWER), "viewer")
    experiment_id, run_id = _create_run(platform, main.id, actor_id=COORD_ID)
    other_run = _create_run(platform, other.id, actor_id=COORD_ID)[1]
    harness = Harness(platform, main.id, experiment_id, run_id)
    harness.bind()
    harness.map_run(run_id)
    harness.logs(run_id, count=3)
    harness.log_row(run_id, acknowledged_through=1)
    harness.app = create_app(platform=platform)
    harness.other_run, harness.other_workspace = other_run, other.id
    try:
        yield harness
    finally:
        platform.close()


@contextmanager
def _as(harness, login):
    """One shared-mode client per actor, running the app lifespan like the app tests."""
    with TestClient(harness.app, base_url=PUBLIC, client=("127.0.0.1", 50000),
                    headers={"tailscale-user-login": login}) as client:
        yield client


def _status_path(harness):
    return f"/v1/workspaces/{harness.workspace_id}/runs/{harness.run_id}/notion/logs"


def test_the_scoped_matrix_reads_cached_state_and_only_the_coordinator_writes(shared, guard):
    """Owner/member/viewer read; a write needs the workspace owner and the coordinator."""
    path = _status_path(shared)
    for login, expected in ((COORD_LOGIN, 200), (WS_OWNER, 200), (MEMBER, 200), (VIEWER, 200),
                            (OUTSIDER, 404)):
        with _as(shared, login) as client:
            read = client.get(path)
            assert read.status_code == expected, (login, read.status_code, read.text)
            if expected == 200:
                body = read.json()
                assert body["run_id"] == shared.run_id and body["binding_version"] == 1
                assert body["acknowledged_through"] == 1 and body["retained_to"] == 3
                assert body["local_newer"] is True
                assert "recovery_reason" not in body and "toggle_marker" not in body
                assert "pending_payload" not in body and "pending_sha256" not in body
                assert TOKEN not in read.text
    assert shared.jobs() == [], "reads never queue a job"

    for login, expected in ((COORD_LOGIN, 202), (WS_OWNER, 403), (MEMBER, 403), (VIEWER, 403),
                            (OUTSIDER, 404)):
        with _as(shared, login) as client:
            wrote = client.post(path + "/sync")
            assert wrote.status_code == expected, (login, wrote.status_code, wrote.text)
            assert TOKEN not in wrote.text
    assert shared.counts() == {"pending": 1}, "only the coordinator's explicit request queued a job"


def test_writes_fail_before_any_job_row_and_a_cross_workspace_run_is_unreachable(shared):
    before = shared.jobs()
    with _as(shared, MEMBER) as client:
        assert client.post(_status_path(shared) + "/sync").status_code == 403
        assert client.post(_status_path(shared) + "/confirm-absent",
                           json={"reason": "inspected the toggle"}).status_code == 403
    with _as(shared, OUTSIDER) as client:
        assert client.post(_status_path(shared) + "/sync").status_code == 404
    foreign = f"/v1/workspaces/{shared.workspace_id}/runs/{shared.other_run}/notion/logs"
    missing = f"/v1/workspaces/{shared.workspace_id}/runs/run-does-not-exist/notion/logs"
    with _as(shared, COORD_LOGIN) as client:
        assert client.get(foreign).status_code == 404
        assert client.post(foreign + "/sync").status_code == 404
        assert client.get(missing).status_code == 404
        assert client.post(missing + "/confirm-absent",
                           json={"reason": "inspected the toggle"}).status_code == 404
        assert client.get(f"/v1/workspaces/{shared.other_workspace}"
                          f"/runs/{shared.run_id}/notion/logs").status_code == 404
    assert shared.jobs() == before, "no refused write reached the workspace file"


def test_an_invalid_reason_is_refused_with_a_static_error_and_no_echo(shared):
    path = _status_path(shared) + "/confirm-absent"
    secret = "sk-live-abcdefghijklmnopqrstuvwxyz012345"
    bodies = [
        {"reason": "line\nbreak in the reason"},
        {"reason": "token " + secret},
        {"reason": "   "},
        {"reason": ""},
        {"reason": "x" * 201},
        {"reason": secret, "api_token": secret},
        {"reason": 17},
        {},
    ]
    with _as(shared, COORD_LOGIN) as client:
        for body in bodies:
            response = client.post(path, json=body)
            assert response.status_code == 400, (body, response.status_code, response.text)
            assert secret not in response.text and "x" * 201 not in response.text
        raw = client.post(path, content=b"not json at all")
        assert raw.status_code == 400 and secret not in raw.text
        assert shared.jobs() == [], "no refused reason wrote a job or a state change"
        assert shared.log_sync(shared.run_id)["recovery_reason"] is None
    assert shared.counts() == {}, "a refused reason never queues work"


def test_a_log_command_body_is_empty_or_one_reason_and_nothing_else(shared):
    """Both log commands have a closed body contract, enforced before they queue."""
    secret = "sk-live-abcdefghijklmnopqrstuvwxyz012345"
    sync, confirm = _status_path(shared) + "/sync", _status_path(shared) + "/confirm-absent"
    oversized = b"x" * 5000
    with _as(shared, COORD_LOGIN) as client:
        for body in ({"reason": secret}, {"token": secret}, {"actor_id": secret}, {"enabled": True},
                     [1, 2, 3], "text", 17):
            response = client.post(sync, json=body)
            assert response.status_code == 400, (body, response.status_code, response.text)
            assert secret not in response.text and "enabled" not in response.text
        # A literal null is not the empty command, and text is not JSON at all.
        assert client.post(sync, content=b"null").status_code == 400
        assert client.post(sync, content=b"not json at all").status_code == 400
        assert shared.jobs() == [], "a refused sync body queued work"

        # An absent body and an empty object are the whole command, and a repeat
        # coalesces onto the intent already queued instead of adding a second one.
        assert client.post(sync).status_code == 202
        assert client.post(sync, json={}).status_code == 202
        assert shared.counts() == {"pending": 1}, "the sync command coalesced"

    # One client per oversized body: the server may answer before the upload finishes.
    with _as(shared, COORD_LOGIN) as client:
        assert client.post(confirm, content=oversized).status_code == 413
    with _as(shared, COORD_LOGIN) as client:
        assert client.post(sync, content=oversized).status_code == 413
    assert shared.counts() == {"pending": 1}, "no refused body changed the queue"
    assert shared.log_sync(shared.run_id)["recovery_reason"] is None


def test_a_refused_body_is_never_parsed_and_changes_nothing_for_other_actors(shared):
    """Authorisation resolves before the parser: a malformed body leaks nothing."""
    secret = "sk-live-abcdefghijklmnopqrstuvwxyz012345"
    before = shared.jobs()
    sync, confirm = _status_path(shared) + "/sync", _status_path(shared) + "/confirm-absent"
    malformed = {"reason": secret, "token": secret}
    oversized = b"y" * 5000
    for login, expected in ((MEMBER, 403), (VIEWER, 403), (OUTSIDER, 404)):
        for path in (sync, confirm):
            for kwargs in ({"json": malformed}, {"content": oversized}, {"json": {}}):
                # A fresh client per oversized body: the server answers before the upload ends.
                with _as(shared, login) as client:
                    response = client.post(path, **kwargs)
                assert response.status_code == expected, (login, path, response.status_code, response.text)
                assert secret not in response.text
    with _as(shared, COORD_LOGIN) as client:
        foreign = f"/v1/workspaces/{shared.workspace_id}/runs/{shared.other_run}/notion/logs/confirm-absent"
        for kwargs in ({"json": malformed}, {"content": oversized}, {"json": {}}):
            assert client.post(foreign, **kwargs).status_code == 404
    assert shared.jobs() == before, "a refused caller never reached the queue"
    assert shared.log_sync(shared.run_id)["recovery_reason"] is None


def test_confirm_absent_requires_the_exact_parked_phase(shared):
    path = _status_path(shared) + "/confirm-absent"
    body = {"reason": "checked the toggle, batch is not present"}
    with _as(shared, COORD_LOGIN) as client:
        refused = client.post(path, json=body)
        assert refused.status_code == 409 and body["reason"] not in refused.text

        shared.sql("UPDATE notion_log_syncs SET state='WAITING_USER', toggle_phase='UNCERTAIN',"
                   " pending_phase='UNCERTAIN' WHERE local_run_id=?", (shared.run_id,))
        accepted = client.post(path, json=body)
        assert accepted.status_code == 202, accepted.text
        assert "recovery_reason" not in accepted.json() and body["reason"] not in accepted.text
    row = shared.log_sync(shared.run_id)
    assert row["recovery_reason"] == body["reason"], "the owner's reason is recorded durably"
    assert shared.counts() == {"pending": 1}


def test_a_cached_read_changes_no_row_and_attempts_no_connection(shared, guard):
    """The read is a pure projection of the workspace file: no write, no socket, no provider."""
    def snapshot():
        with shared.runtime.session.connection() as db:
            digest = hashlib.sha256()
            for table in ("jobs", "notion_log_syncs", "notion_run_mirrors", "run_logs", "runs"):
                for row in db.execute(f"SELECT * FROM {table} ORDER BY 1, 2"):
                    digest.update(json.dumps(tuple(row), default=str, sort_keys=True).encode("utf-8"))
            return digest.hexdigest()

    before = snapshot()
    began = time.monotonic()
    with _as(shared, MEMBER) as client:
        for _ in range(20):
            read = client.get(_status_path(shared))
            assert read.status_code == 200
            assert read.json()["acknowledged_through"] == 1 and read.json()["retained_to"] == 3
    elapsed = time.monotonic() - began
    assert snapshot() == before, "a cached read mutated durable state"
    assert guard.external == [], "no non-loopback connection was attempted"
    assert elapsed < 10.0, f"20 cached reads took {elapsed:.2f}s"
    assert shared.log_sync(shared.run_id)["updated_at"] == NOW
    assert shared.jobs() == [], "a cached read queued no work"


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """Local-mode coordinator on an owned loopback port.

    The CLI authenticates with `AGENT_PLATFORM_SESSION`/`AGENT_PLATFORM_CSRF` only and
    cannot present the one `tailscale-user-login` header shared mode requires, so the
    CLI acceptance case runs against the local-mode actor instead of inventing a header.
    """
    port = _free_port()
    platform = _build_platform(tmp_path, monkeypatch, port=port)
    workspace = _create_workspace(platform, slug="cli")
    experiment_id, run_id = _create_run(platform, workspace.id)
    harness = Harness(platform, workspace.id, experiment_id, run_id)
    harness.bind()
    harness.map_run(run_id)
    harness.logs(run_id, count=3)
    harness.log_row(run_id, acknowledged_through=1)
    try:
        with loopback_api(platform, port) as base:
            yield harness, base
    finally:
        platform.close()


def test_the_cli_reports_cached_state_and_drives_the_owner_paths(cli_env, guard):
    """The real CLI against the real loopback API and the same SQLite files."""
    harness, base = cli_env

    def cli(*argv):
        return subprocess.run(
            [sys.executable, "-m", "agent_platform.apps.cli", "--api", base,
             "--workspace", harness.workspace_id, "--json", *argv],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=180,
        )

    read = cli("notion", "logs-status", harness.run_id)
    assert read.returncode == 0, read.stderr
    payload = json.loads(read.stdout)
    assert payload["run_id"] == harness.run_id and payload["acknowledged_through"] == 1
    assert payload["retained_to"] == 3 and payload["local_newer"] is True
    assert "recovery_reason" not in payload and "toggle_marker" not in payload
    assert TOKEN not in read.stdout
    assert harness.jobs() == [], "a CLI read queues nothing"

    queued = cli("notion", "logs-sync", harness.run_id)
    assert queued.returncode == 0, queued.stderr
    assert json.loads(queued.stdout)["state"] == "PENDING"
    assert harness.counts() == {"pending": 1}

    bad = cli("notion", "logs-confirm-absent", harness.run_id, "--reason", "x" * 201)
    assert bad.returncode != 0 and "recovery reason of 1-200 characters" in (bad.stdout + bad.stderr)
    refused = cli("notion", "logs-confirm-absent", harness.run_id, "--reason", "inspected the toggle")
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert harness.counts() == {"pending": 1}, "a refused recovery queues nothing"
    assert harness.log_sync(harness.run_id)["recovery_reason"] is None

    missing = cli("notion", "logs-status", "run-does-not-exist")
    assert missing.returncode == 4 and TOKEN not in missing.stdout + missing.stderr
    assert base.startswith("http://127.0.0.1:") and guard.external == [], \
        "the CLI was pointed at the owned loopback base and this process opened nothing else"


def test_the_owned_loopback_server_is_fully_stopped(local, guard):
    port = _free_port()
    with loopback_api(local.platform, port) as base:
        assert httpx.get(base + "/health", timeout=5.0).status_code == 200
        assert _port_closed(port) is False
    assert _port_closed(port) is True, "the owned API port must be released at teardown"
