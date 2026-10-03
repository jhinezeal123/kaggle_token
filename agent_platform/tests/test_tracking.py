from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.application.tracking_service import TrackingReadError
from agent_platform.domain.entities import utcnow
from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.session import connect
from agent_platform.infrastructure.wandb_reader import WandbSdkProcessReader
from agent_platform.infrastructure.wandb_sdk_worker import WorkerFailure, collect_history
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.tracking import TrackingBatch
from agent_platform.tests.test_sqlite import setup_experiment


def _batch(*, summary=(), history=(), artifacts=(), end=0, complete=False, artifact_cursor=None, artifacts_more=False):
    return TrackingBatch(tuple(summary), tuple(history), tuple(artifacts), end, complete, artifact_cursor, artifacts_more)


class _FakeReader:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def read(self, binding, cursor):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _workspace_run(platform):
    workspace, runtime, experiment = setup_experiment(platform)
    run = runtime.runs.launch(experiment.id, provider="local", actor_id="local-user")
    return workspace, runtime, run


def test_workspace_v7_migration_preserves_rows_and_adds_tracking_tables(tmp_path):
    path = tmp_path / "workspace-v7.sqlite3"
    with connect(path) as connection:
        schema.migrate_workspace(connection, target_version=7)
        now = utcnow().isoformat()
        connection.execute(
            "INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
            ("exp_saved", "ws_migration", "DRAFT", now, 1, json.dumps({"id": "exp_saved"})),
        )
        connection.execute(
            """INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("run_saved", "ws_migration", "exp_saved", "QUEUED", now, 1, None,
             json.dumps({"id": "run_saved", "status": "QUEUED"})),
        )
        connection.execute(
            "INSERT INTO jobs(id,kind,payload,state,attempts,available_at,last_error) VALUES(?,?,?,?,?,?,?)",
            ("old-job", "run.inspect", '{"run_id":"run_saved"}', "pending", 0, now, "preserve"),
        )
        connection.commit()
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7
        schema.migrate_workspace(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == schema.WORKSPACE_VERSION
        assert connection.execute("SELECT id,status FROM runs WHERE id='run_saved'").fetchone()[:] == ("run_saved", "QUEUED")
        assert connection.execute("SELECT last_error FROM jobs WHERE id='old-job'").fetchone()[0] == "preserve"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"tracking_bindings", "tracking_sync_state", "tracking_metrics", "tracking_artifacts"} <= tables
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_cache_binding_is_immutable_refresh_coalesces_and_failure_keeps_last_good(platform):
    platform.scheduler.stop()
    workspace, runtime, run = _workspace_run(platform)
    service = runtime.tracking
    first = service.bind(run.id, "team", "project", "remote123", "local-user")
    assert first["remote_run_id"] == "remote123"
    assert service.bind(run.id, "team", "project", "remote123", "local-user") == first
    with pytest.raises(ConflictError, match="immutable"):
        service.bind(run.id, "team", "project", "different", "local-user")
    other_run = runtime.runs.launch(runtime.experiments.require(run.experiment_id).id,
                                    provider="local", actor_id="local-user")
    with pytest.raises(ConflictError, match="already bound"):
        service.bind(other_run.id, "team", "project", "remote123", "local-user")

    fake = _FakeReader(
        _batch(summary=(("loss", 2.0),), history=(("loss", 4, 1.5),), end=10),
        TrackingReadError("RATE_LIMITED"),
        _batch(summary=(("loss", 1.0),), history=(("loss", 4, 1.25),), end=10, complete=True),
    )
    service.reader = fake
    with ThreadPoolExecutor(max_workers=4) as pool:
        queued = list(pool.map(lambda _: service.request_refresh(run.id), range(4)))
    assert len({item["job_id"] for item in queued}) == 1
    job = runtime.jobs.dequeue(kind="tracking.refresh")
    assert job is not None
    assert service.process_job(job) is True
    runtime.jobs.ack(job)
    last_good = service.snapshot(run.id)
    assert last_good["status"] == "READY" and last_good["history"] == [{"key": "loss", "step": 4, "value": 1.5}]

    failed = service.request_refresh(run.id)
    job = runtime.jobs.dequeue(kind="tracking.refresh")
    assert failed["job_id"] == job.id
    assert service.process_job(job) is False
    runtime.jobs.fail(job, "safe bounded refresh failure", retry=False)
    stale = service.snapshot(run.id)
    assert stale["status"] == "ERROR" and stale["error_category"] == "RATE_LIMITED"
    assert stale["history"] == last_good["history"] and stale["summary"] == last_good["summary"]
    assert runtime.runs.require(run.id).status == run.status

    # A failed job does not prevent a new explicit owner refresh; same-step
    # corrections replace the previous cached value without duplicating rows.
    requested = service.request_refresh(run.id)
    job = runtime.jobs.dequeue(kind="tracking.refresh")
    assert requested["job_id"] == job.id and requested["job_id"] != failed["job_id"]
    assert service.process_job(job) is True
    runtime.jobs.ack(job)
    corrected = service.snapshot(run.id)
    assert corrected["history"] == [{"key": "loss", "step": 4, "value": 1.25}]
    assert corrected["status"] == "READY" and corrected["error_category"] is None
    assert fake.calls == 3


def test_expired_refresh_lease_quarantines_cache_and_fences_late_result(platform):
    platform.scheduler.stop()
    _, runtime, run = _workspace_run(platform)
    service = runtime.tracking
    service.bind(run.id, "team", "project", "remote123", "local-user")

    service.reader = _FakeReader(_batch(summary=(("loss", 1.0),), history=(("loss", 4, 1.0),), end=10))
    first = runtime.jobs.dequeue(kind="tracking.refresh") if service.request_refresh(run.id) else None
    assert first is not None and service.process_job(first)
    runtime.jobs.ack(first)

    service.request_refresh(run.id)
    expired = runtime.jobs.dequeue(kind="tracking.refresh")
    assert expired is not None
    assert runtime.tracking.cache.begin_refresh(run.id, expired.id, expired.lease_token)
    expired_at = (utcnow() - timedelta(seconds=2)).isoformat(timespec="microseconds")
    with runtime.session.transaction(), runtime.session.connection() as connection:
        connection.execute("UPDATE jobs SET leased_until=? WHERE id=?", (expired_at, expired.id))

    assert runtime.jobs.dequeue(kind="tracking.refresh") is None
    stale = service.snapshot(run.id)
    assert stale["status"] == "ERROR" and stale["error_category"] == "INTERRUPTED"
    assert stale["history"] == [{"key": "loss", "step": 4, "value": 1.0}]

    service.request_refresh(run.id)
    replacement = runtime.jobs.dequeue(kind="tracking.refresh")
    assert replacement is not None and replacement.id != expired.id
    assert runtime.tracking.cache.begin_refresh(run.id, replacement.id, replacement.lease_token)

    with pytest.raises(ConflictError, match="lost its active cache claim"):
        runtime.tracking.cache.commit_batch(
            run.id, expired.id, expired.lease_token,
            _batch(summary=(("loss", 99.0),), history=(("loss", 4, 99.0),), end=99, complete=True),
        )
    assert runtime.tracking.cache.fail_refresh(
        run.id, expired.id, expired.lease_token, "REMOTE_AUTH") is False
    running = service.snapshot(run.id)
    assert running["status"] == "RUNNING"
    assert running["history"] == [{"key": "loss", "step": 4, "value": 1.0}]
    with runtime.session.connection() as connection:
        state = connection.execute(
            "SELECT active_job_id,status FROM tracking_sync_state WHERE local_run_id=?", (run.id,)
        ).fetchone()
        old_job_state = connection.execute("SELECT state FROM jobs WHERE id=?", (expired.id,)).fetchone()[0]
    assert tuple(state) == (replacement.id, "RUNNING") and old_job_state == "failed"

    runtime.tracking.cache.commit_batch(
        run.id, replacement.id, replacement.lease_token,
        _batch(summary=(("loss", 2.0),), history=(("loss", 4, 2.0),), end=10, complete=True),
    )
    runtime.jobs.ack(replacement)
    fresh = service.snapshot(run.id)
    assert fresh["status"] == "READY" and fresh["history"] == [{"key": "loss", "step": 4, "value": 2.0}]


def test_refresh_restart_quarantines_intent_without_clearing_cache(tmp_path, monkeypatch):
    class EmptyInventory:
        def discover(self): return []
        def refresh(self, account_ref): raise AssertionError("unexpected account refresh")
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory", lambda *a, **k: EmptyInventory())
    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3")
    first = Platform(settings)
    try:
        first.initialize()
        # The coordinator ticks every 0.5s and dispatches tracking.refresh jobs itself, so this test
        # must own the only consumer of that queue before it dequeues anything by hand. Stopping here
        # also keeps the coordinator's non-daemon thread from outliving a failing assertion.
        first.scheduler.stop()
        assert not first.scheduler.running
        workspace, runtime, run = _workspace_run(first)
        runtime.tracking.bind(run.id, "team", "project", "remote123", "local-user")
        runtime.tracking.reader = _FakeReader(_batch(summary=(("score", 1.0),), history=(("score", 3, 1.0),), end=8))
        job_id = runtime.tracking.request_refresh(run.id)["job_id"]
        job = runtime.jobs.dequeue(kind="tracking.refresh")
        assert job and job.id == job_id and runtime.tracking.process_job(job)
        runtime.jobs.ack(job)
        second_id = runtime.tracking.request_refresh(run.id)["job_id"]
        orphan = runtime.jobs.dequeue(kind="tracking.refresh")
        assert orphan and orphan.id == second_id
        assert runtime.tracking.cache.begin_refresh(run.id, orphan.id, orphan.lease_token)
    finally:
        # Close this exact app even when an assertion above raised; the still-pending refresh claim
        # stays durable for the restart below.
        first.close()

    restarted = Platform(settings)
    try:
        restarted.initialize()          # initialization recovery quarantines the interrupted claim
        restarted.scheduler.stop()
        assert not restarted.scheduler.running
        restored = restarted.workspace(workspace.id).tracking.snapshot(run.id)
        assert restored["status"] == "ERROR" and restored["error_category"] == "INTERRUPTED"
        assert restored["history"] == [{"key": "score", "step": 3, "value": 1.0}]
        with restarted.workspace(workspace.id).session.connection() as connection:
            row = connection.execute("SELECT state FROM jobs WHERE id=?", (orphan.id,)).fetchone()
            assert row[0] == "failed"
    finally:
        restarted.close()


class _FakeScan:
    def __init__(self, min_step, max_step, page_size, pages):
        self.page_offset, self._max_step, self.page_size = min_step, max_step, page_size
        self._pages = list(pages)
        self.rows = []
    def _load_next(self):
        self.rows = self._pages.pop(0) if self._pages else []
        self.page_offset += self.page_size


class _FakeRun:
    def __init__(self, last_step, pages):
        self.lastHistoryStep = last_step
        self.pages = pages
        self.calls = []
    def scan_history(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeScan(kwargs["min_step"], kwargs["max_step"], kwargs["page_size"], self.pages)


def test_history_scan_uses_bounded_complete_sparse_ranges_and_overlap_progress():
    empty_gap = _FakeRun(20_000, [[], [], []])
    history, end, complete = collect_history(empty_gap, 0)
    assert history == [] and end == 750 and complete is False
    assert empty_gap.calls == [{"keys": None, "min_step": 0, "max_step": 20_001, "page_size": 250, "use_cache": False}]

    rows = [[{"_step": step, "loss": 1.0}] for step in (400, 650, 900)]
    overlap = _FakeRun(3000, rows)
    history, end, complete = collect_history(overlap, 500)
    assert overlap.calls[0]["min_step"] == 400
    assert [point[1] for point in history] == [400, 650, 900]
    assert end == 1150 and complete is False


def test_history_partial_point_budget_keeps_cursor_before_unconsumed_page():
    first = [{"_step": step, "loss": 1.0} for step in range(250)]
    second = []
    for step in range(250, 500):
        second.append({"_step": step, **{f"metric-{index}": float(index) for index in range(40)}})
    run = _FakeRun(1000, [first, second, []])
    history, end, complete = collect_history(run, 0)
    assert len(history) == 250 and end == 250 and complete is False


def test_bounded_child_deadline_and_success_cleanup_kill_descendants(tmp_path):
    reader = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "test-key", timeout_seconds=5)
    marker = tmp_path / "child-outlived-parent.txt"
    grandchild = "import time,pathlib;time.sleep(1.1);pathlib.Path(r'%s').write_text('alive')" % marker
    code = ("import subprocess,sys;subprocess.Popen([sys.executable,'-c',%r]);"
            "sys.stdout.write('{\\\"ok\\\":true}')") % grandchild
    payload = reader._run_bounded([sys.executable, "-c", code], cwd=tmp_path,
                                  env=WandbSdkProcessReader._child_environment(tmp_path, "test-key"), request=b"{}")
    assert json.loads(payload) == {"ok": True}
    time.sleep(1.3)
    assert not marker.exists()

    timed_marker = tmp_path / "timeout-descendant.txt"
    timed_child = "import time,pathlib;time.sleep(1.1);pathlib.Path(r'%s').write_text('alive')" % timed_marker
    hanging = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',%r]);time.sleep(30)" % timed_child
    short = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "test-key", timeout_seconds=0.25)
    with pytest.raises(TrackingReadError, match="TIMEOUT"):
        short._run_bounded([sys.executable, "-c", hanging], cwd=tmp_path,
                           env=WandbSdkProcessReader._child_environment(tmp_path, "test-key"), request=b"{}")
    time.sleep(1.3)
    assert not timed_marker.exists()


def test_tracking_api_requires_owner_to_bind_or_refresh_but_members_read_cache(platform):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from agent_platform.apps.api.auth import SESSION_COOKIE
    from agent_platform.apps.api.main import create_app

    workspace, runtime, run = _workspace_run(platform)
    other_workspace, _, other_run = _workspace_run(platform)
    platform.catalog.ensure_user("github:77", "viewer")
    platform.catalog.grant(workspace.id, "local-user", "github:77", "viewer")
    platform.settings = replace(platform.settings, auth_mode="github", github_client_id="fixture",
                                github_client_secret="fixture-secret", github_allowed_logins=("viewer",),
                                public_url="https://team.example")
    route = f"/v1/workspaces/{workspace.id}/runs/{run.id}/tracking"
    with TestClient(create_app(platform=platform), base_url="https://team.example") as owner:
        owner.cookies.set(SESSION_COOKIE, platform.catalog.create_session("local-user"), domain="team.example", path="/")
        who = owner.get("/v1/me").json()
        csrf = {"X-AI-Lab-CSRF": who["csrf_token"]}
        assert owner.get("/v1/workspaces").json()[0]["role"] == "owner"
        assert owner.post(route + "/binding", json={
            "entity": "team", "project": "project", "remote_run_id": "remote123",
        }).status_code == 403
        bound = owner.post(route + "/binding", headers=csrf, json={
            "entity": "team", "project": "project", "remote_run_id": "remote123",
        })
        assert bound.status_code == 201 and bound.json()["remote_run_id"] == "remote123"

    class NeverRead:
        calls = 0
        def read(self, binding, cursor):
            self.calls += 1
            raise AssertionError("cached tracking GET must not call the remote reader")

    never_read = NeverRead()
    runtime.tracking.reader = never_read
    summary = [(run.id, "summary", f"metric-{index:04d}", -1, float(index)) for index in range(1002)]
    history = [(run.id, "history", "loss", step, float(step)) for step in range(505)]
    artifacts = [
        (run.id, f"artifact-{index:04d}", "model", f"model-{index}", f"v{index}", "COMMITTED",
         index, f"digest-{index}", f"2026-01-01T00:00:00.{index:06d}Z")
        for index in range(103)
    ]
    with runtime.session.transaction(), runtime.session.connection() as connection:
        connection.executemany(
            "INSERT INTO tracking_metrics(local_run_id,source,metric_key,step,value) VALUES(?,?,?,?,?)",
            [(run.id, "history", "sparse", step, float(step)) for step in (0, 3, 9, 1000)],
        )
        connection.executemany(
            "INSERT INTO tracking_metrics(local_run_id,source,metric_key,step,value) VALUES(?,?,?,?,?)",
            [(run.id, "history", f"aaa-hist-{index:03d}", 0, float(index)) for index in range(102)],
        )
        connection.executemany(
            "INSERT INTO tracking_metrics(local_run_id,source,metric_key,step,value) VALUES(?,?,?,?,?)", summary + history
        )
        connection.executemany(
            """INSERT INTO tracking_artifacts(local_run_id,remote_artifact_id,artifact_type,name,version,state,
                   size_bytes,digest,created_at) VALUES(?,?,?,?,?,?,?,?,?)""", artifacts
        )
        connection.execute(
            """UPDATE tracking_sync_state SET status='READY',history_traversed_end=505,
               history_complete=1,artifact_has_more=1 WHERE local_run_id=?""", (run.id,)
        )

    with TestClient(create_app(platform=platform), base_url="https://team.example") as member:
        member.cookies.set(SESSION_COOKIE, platform.catalog.create_session("github:77"), domain="team.example", path="/")
        memberships = {item["id"]: item["role"] for item in member.get("/v1/workspaces").json()}
        assert memberships == {workspace.id: "viewer"}
        response = member.get(route)
        assert response.status_code == 200
        projected = response.json()
        assert projected["status"] == "READY" and projected["history_complete"] is True
        assert projected["reader_readiness"] == "DISABLED"
        assert projected["history_truncated"] is True and len(projected["history"]) == 500
        assert (projected["history"][0]["step"], projected["history"][-1]["step"]) == (7, 1000)
        assert len(projected["history_metric_keys"]) == 100 and projected["history_metric_keys_truncated"] is True
        assert projected["summary_truncated"] is True and len(projected["summary"]) == 1000
        assert projected["artifacts_truncated"] is True and len(projected["artifacts"]) == 100
        assert (projected["artifacts"][0]["remote_artifact_id"],
                projected["artifacts"][-1]["remote_artifact_id"]) == ("artifact-0003", "artifact-0102")
        # `artifact_has_more` is the upstream cursor state, separate from this bounded list window.
        assert projected["artifact_has_more"] is True
        assert never_read.calls == 0
        history_route = route + "/history"
        latest = member.get(history_route, params={"metric_key": "sparse", "limit": 2})
        assert latest.status_code == 200
        latest_page = latest.json()
        assert [(row["step"], row["value"]) for row in latest_page["items"]] == [(9, 9.0), (1000, 1000.0)]
        assert latest_page["has_more"] is True and latest_page["next_before_step"] == 9
        older = member.get(history_route, params={
            "metric_key": "sparse", "before_step": latest_page["next_before_step"], "limit": 2,
        })
        older_page = older.json()
        assert [(row["step"], row["value"]) for row in older_page["items"]] == [(0, 0.0), (3, 3.0)]
        assert older_page["has_more"] is False and older_page["next_before_step"] is None
        assert sorted(row["step"] for row in latest_page["items"] + older_page["items"]) == [0, 3, 9, 1000]
        assert member.get(history_route, params={"metric_key": "api_key"}).status_code == 400
        assert member.get(history_route, params={"metric_key": "sparse", "limit": 501}).status_code == 422
        assert member.get(history_route, params={
            "metric_key": "sparse", "before_step": 9223372036854775808,
        }).status_code == 400
        other_history = f"/v1/workspaces/{other_workspace.id}/runs/{other_run.id}/tracking/history"
        assert member.get(other_history, params={"metric_key": "loss"}).status_code == 404
        with runtime.session.connection() as connection:
            page_plan = connection.execute(
                """EXPLAIN QUERY PLAN SELECT step,value FROM tracking_metrics
                   WHERE local_run_id=? AND source='history' AND metric_key=? AND step<?
                   ORDER BY step DESC LIMIT ?""", (run.id, "sparse", 9, 3),
            ).fetchall()
        assert any("sqlite_autoindex_tracking_metrics_1" in row[3] for row in page_plan)
        assert not any("TEMP B-TREE" in row[3].upper() for row in page_plan)
        csrf = {"X-AI-Lab-CSRF": member.get("/v1/me").json()["csrf_token"]}
        payload = {"entity": "team", "project": "other", "remote_run_id": "other123"}
        assert member.post(route + "/binding", headers=csrf, json=payload).status_code == 403
        assert member.post(route + "/refresh", headers=csrf).status_code == 403

    with runtime.session.connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM tracking_metrics WHERE local_run_id=? AND source='summary'", (run.id,)
        ).fetchone()[0] == 1002
        assert connection.execute(
            "SELECT COUNT(*) FROM tracking_metrics WHERE local_run_id=? AND source='history'", (run.id,)
        ).fetchone()[0] == 611
        assert connection.execute(
            "SELECT COUNT(*) FROM tracking_artifacts WHERE local_run_id=?", (run.id,)
        ).fetchone()[0] == 103

        projection_queries = (
            ("""SELECT metric_key,value FROM tracking_metrics WHERE local_run_id=? AND source='summary'
                AND step=-1 ORDER BY metric_key LIMIT ?""", (run.id, 1001)),
            ("""SELECT metric_key,step,value FROM tracking_metrics WHERE local_run_id=? AND source='history'
                ORDER BY step DESC,metric_key DESC LIMIT ?""", (run.id, 501)),
            ("""SELECT remote_artifact_id FROM tracking_artifacts WHERE local_run_id=?
                ORDER BY created_at DESC LIMIT ?""", (run.id, 101)),
            ("""SELECT DISTINCT metric_key FROM tracking_metrics WHERE local_run_id=? AND source='history'
                ORDER BY metric_key LIMIT ?""", (run.id, 101)),
        )
        for query, params in projection_queries:
            plan = " ".join(str(tuple(row)[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + query, params))
            assert "TEMP B-TREE" not in plan.upper(), plan


def test_tracking_reader_readiness_is_cached_local_and_nonsecret():
    from importlib.metadata import PackageNotFoundError

    process_calls = []
    def forbidden_process(*args, **kwargs):
        process_calls.append((args, kwargs))
        raise AssertionError("readiness must not start an SDK child")

    disabled = WandbSdkProcessReader(enabled=False, api_key_provider=lambda: "secret",
                                     process_factory=forbidden_process)
    assert disabled.readiness().status == "DISABLED"

    no_key = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "",
                                   package_version_provider=lambda _: pytest.fail("must check credentials first"),
                                   process_factory=forbidden_process)
    assert no_key.readiness().status == "CREDENTIALS_MISSING"

    def missing(_):
        raise PackageNotFoundError("wandb")
    no_sdk = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "synthetic-test-key",
                                   package_version_provider=missing, process_factory=forbidden_process)
    assert no_sdk.readiness().status == "SDK_MISSING"

    mismatch = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "synthetic-test-key",
                                     package_version_provider=lambda _: "0.31.0",
                                     process_factory=forbidden_process)
    assert mismatch.readiness().status == "SDK_VERSION_MISMATCH"

    configured = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "synthetic-test-key",
                                       package_version_provider=lambda _: "0.30.0",
                                       process_factory=forbidden_process)
    assert configured.readiness().status == "READY"
    assert process_calls == []

def test_wandb_reader_disabled_and_missing_key_never_spawn_child(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled or unconfigured read spawned a process")
    disabled = WandbSdkProcessReader(enabled=False, process_factory=forbidden)
    binding = type("Binding", (), {"entity":"team", "project":"project", "remote_run_id":"r1"})()
    cursor = type("Cursor", (), {"history_traversed_end":0,"artifact_cursor":None,"artifact_has_more":False})()
    with pytest.raises(TrackingReadError, match="CONFIGURED_UNAVAILABLE"):
        disabled.read(binding, cursor)
    enabled = WandbSdkProcessReader(enabled=True, api_key_provider=lambda: "", process_factory=forbidden)
    with pytest.raises(TrackingReadError, match="CONFIGURED_UNAVAILABLE"):
        enabled.read(binding, cursor)

    with pytest.raises(TrackingReadError, match="INVALID_RESPONSE"):
        from agent_platform.application.tracking_service import TrackingService
        TrackingService._validate_batch(_batch(summary=(("api_key", 1.0),)))


def test_pinned_wandb_0300_private_scan_and_artifact_page_contract_without_network():
    wandb = pytest.importorskip("wandb", reason="Optional exact-pinned W&B SDK contract test")
    assert wandb.__version__ == "0.30.0"
    from types import SimpleNamespace
    from wandb.apis.public.history import HistoryScan
    from wandb.proto import wandb_api_pb2 as pb
    from agent_platform.infrastructure.wandb_sdk_worker import _artifacts

    class FakeHistoryService:
        def __init__(self): self.requests = []
        def finalize(self, owner, request): pass
        def send_api_request(self, request):
            self.requests.append(request)
            response = pb.ApiResponse()
            history_request = request.read_run_history_request
            operation = history_request.WhichOneof("request")
            if operation == "scan_run_history_init":
                response.read_run_history_response.scan_run_history_init.request_id = 9
            elif operation == "scan_run_history":
                page = response.read_run_history_response.run_history.history_rows.add()
                page.history_items.add(key="_step", value_json=str(history_request.scan_run_history.min_step))
                page.history_items.add(key="loss", value_json="0.25")
            return response

    history_service = FakeHistoryService()
    run = SimpleNamespace(entity="team", project="project", id="remote123")
    scan = HistoryScan(run, service_api=history_service, min_step=7, max_step=1000,
                       keys=None, page_size=250, use_cache=False)
    scan._load_next()
    scan._load_next()
    assert scan.page_offset == 507
    assert len(history_service.requests) == 3  # one init plus exactly two explicit pages
    pages = [item.read_run_history_request.scan_run_history for item in history_service.requests[1:]]
    assert [(page.min_step, page.max_step) for page in pages] == [(7, 257), (257, 507)]
    assert scan.rows == [{"_step": 257, "loss": 0.25}]

    artifact_response = {"project": {"run": {"artifacts": {
        "edges": [{"node": {
            "__typename": "Artifact", "id": "artifact-1",
            "artifactSequence": {"__typename": "ArtifactSequence", "name": "model",
                "project": {"id": "p", "internalId": "pi", "name": "project", "entity": {"name": "team"}}},
            "versionIndex": 2, "artifactType": {"name": "model"}, "description": None,
            "metadata": None, "ttlDurationSeconds": 0, "ttlIsInherited": False, "tags": [],
            "historyStep": 7, "state": "COMMITTED", "size": 123, "digest": "abc123",
            "digestAlgorithm": "MANIFEST_MD5", "commitHash": None, "fileCount": 1,
            "createdAt": "2026-01-01T00:00:00Z", "updatedAt": None,
        }}], "pageInfo": {"endCursor": "next-page-cursor", "hasNextPage": True}, "totalCount": 2,
    }}}}

    class FakeArtifactService:
        def __init__(self): self.calls = []
        def feature_enabled(self, feature): return True
        def execute_graphql(self, query, variables, **kwargs):
            self.calls.append((query, variables, kwargs))
            return artifact_response

    artifact_service = FakeArtifactService()
    artifact_run = SimpleNamespace(entity="team", project="project", id="remote123", _service_api=artifact_service)
    artifacts, cursor, more = _artifacts(artifact_run, "saved-cursor")
    assert len(artifact_service.calls) == 1
    assert artifact_service.calls[0][1]["cursor"] == "saved-cursor"
    assert artifact_service.calls[0][1]["perPage"] == 25
    assert artifacts[0]["remote_artifact_id"] == "artifact-1"
    assert artifacts[0]["name"] == "model" and artifacts[0]["version"] == "v2"
    assert cursor == "next-page-cursor" and more is True
