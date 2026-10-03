from contextlib import closing
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import os
import signal
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time

import pytest

from agent_platform.domain.entities import utcnow
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import ConflictError, NotFoundError
from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.queue import JobQueue
from agent_platform.infrastructure.persistence.session import SQLiteSession, connect


def setup_experiment(platform):
    workspace = platform.workspaces.create(name="SQLite test", slug=f"test-{utcnow().timestamp()}", actor_id="local-user")
    runtime = platform.workspace(workspace.id)
    experiment = runtime.experiments.create(workspace_id=workspace.id, name="baseline", objective="score", actor_id="local-user")
    runtime.experiments.attach_code(experiment.id, code_ref="abc123", notebook_path="fixture.ipynb", actor_id="local-user")
    return workspace, runtime, runtime.experiments.require(experiment.id)


def test_sqlite_pragmas_and_schema_are_durable(platform):
    workspace, runtime, _ = setup_experiment(platform)
    for path in (platform.catalog.path, platform.catalog.workspace_path(workspace.id)):
        with closing(connect(path)) as connection:
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert connection.execute("PRAGMA user_version").fetchone()[0] > 0


def test_sqlite_write_lock_wait_is_bounded(platform):
    workspace, runtime, _ = setup_experiment(platform)
    waiting = SQLiteSession(runtime.session.path, workspace.id, busy_timeout_ms=150)
    with closing(connect(runtime.session.path)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            JobQueue(waiting).enqueue("run.inspect", {"id": "busy"})
        elapsed = time.monotonic() - start
        holder.rollback()
    assert 0.12 <= elapsed < 1.5


def test_workspace_routing_and_experiment_foreign_key(platform):
    ws, rt, exp = setup_experiment(platform)
    other = platform.workspaces.create(name="Other", slug="other", actor_id="local-user")
    assert platform.catalog.workspace_path(ws.id) != platform.catalog.workspace_path(other.id)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="stable")
    assert rt.runs.require(run.id).experiment_id == exp.id
    with closing(connect(platform.catalog.workspace_path(ws.id))) as connection:
        assert connection.execute("SELECT experiment_id FROM runs WHERE id=?", (run.id,)).fetchone()[0] == exp.id
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,payload) VALUES('bad',?,?,?, ?,1,'{}')",
                               (ws.id, "unknown-experiment", "QUEUED", utcnow().isoformat()))
    with pytest.raises(NotFoundError):
        platform.catalog.workspace_path("../outside")
    missing = "ws_" + "f" * 32
    with pytest.raises(NotFoundError):
        platform.workspace(missing)
    assert not platform.catalog.workspace_dir.joinpath(missing + ".sqlite3").exists()


def test_idempotent_launch_conflict_and_atomic_event_failure(platform, monkeypatch):
    _, rt, exp = setup_experiment(platform)
    first = rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="same")
    assert rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="same").id == first.id
    with pytest.raises(ConflictError):
        rt.runs.launch(exp.id, provider="other", actor_id="local-user", request_key="same")
    with closing(connect(rt.session.path)) as connection:
        initial = {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                   for name in ("runs", "jobs", "events")}
    original_publish = rt.events.publish
    def fail_publish(event):
        original_publish(event)
        raise RuntimeError("injected event failure")
    monkeypatch.setattr(rt.events, "publish", fail_publish)
    with pytest.raises(RuntimeError, match="injected"):
        rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="rollback")
    with closing(connect(rt.session.path)) as connection:
        after = {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                 for name in ("runs", "jobs", "events")}
    assert after == initial


def test_ambiguous_submit_cannot_be_retried_even_by_generic_failure(platform):
    _, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    job = rt.jobs.dequeue()
    assert job.kind == "run.submit"
    rt.jobs.fail(job, "worker lost after possible provider acceptance", retry=True)
    assert rt.jobs.dequeue() is None
    assert rt.runs.require(run.id).status == RunStatus.QUEUED


def test_concurrent_same_key_creates_one_run_job_and_event(platform):
    _, rt, exp = setup_experiment(platform)
    def launch(_):
        return rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="raced")
    with ThreadPoolExecutor(max_workers=8) as pool:
        runs = list(pool.map(launch, range(12)))
    assert len({run.id for run in runs}) == 1
    with closing(connect(rt.session.path)) as connection:
        assert connection.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM jobs WHERE kind='run.submit'").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM events WHERE event_type='run.queued'").fetchone()[0] == 1


def test_job_claim_concurrency_and_expired_lease_fencing(platform):
    _, rt, exp = setup_experiment(platform)
    runs = [rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key=f"k{i}") for i in range(12)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: rt.jobs.dequeue(), range(12)))
    claims = [claim for claim in claims if claim]
    assert len(claims) == 12 and len({claim.id for claim in claims}) == 12
    with closing(connect(rt.session.path)) as connection:
        connection.execute("UPDATE jobs SET state='done' WHERE kind='run.submit'")
    inspect = rt.jobs.enqueue("run.inspect", {"ok": True})
    old_claim = rt.jobs.dequeue()
    assert old_claim.id == inspect.id
    with closing(connect(rt.session.path)) as connection:
        connection.execute("UPDATE jobs SET leased_until=? WHERE id=?", ((utcnow() - timedelta(seconds=1)).isoformat(), old_claim.id))
    replacement = rt.jobs.dequeue()
    assert replacement.id == old_claim.id and replacement.lease_token != old_claim.lease_token
    with pytest.raises(ConflictError, match="lease"):
        rt.jobs.ack(old_claim)
    rt.jobs.ack(replacement)
    assert len(runs) == 12


def test_bounded_busy_timeout_and_failed_workspace_isolation(platform, tmp_path):
    healthy, healthy_runtime, exp = setup_experiment(platform)
    failed = platform.workspaces.create(name="Broken", slug="broken", actor_id="local-user")
    broken_path = platform.catalog.workspace_path(failed.id)
    # Simulate media loss only after the coordinator has quiesced. Its bounded
    # dispatcher probes each ready workspace, which would otherwise race this
    # deliberate Windows unlink and hold a short-lived SQLite file handle.
    platform.close()
    Path(broken_path).unlink()
    Path(broken_path).mkdir()
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings
    restarted = Platform(Settings(catalog_path=platform.catalog.path, busy_timeout_ms=150))
    restarted.initialize()
    try:
        assert healthy.id in restarted.catalog.ready_workspace_ids()
        assert failed.id not in restarted.catalog.ready_workspace_ids()
        runtime = restarted.workspace(healthy.id)
        assert runtime.experiments.require(exp.id).id == exp.id
        assert restarted.settings.busy_timeout_ms == 150
    finally:
        restarted.close()


def test_cancel_acknowledgement_remains_nonterminal_and_uncertain_cancel_is_actionable(platform):
    _, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    rt.runs.mark_submission_uncertain(run.id, reason="ambiguous")
    with pytest.raises(ConflictError, match="reconcile"):
        rt.runs.request_cancel(run.id, actor_id="local-user")
    assert rt.runs.require(run.id).status == RunStatus.SUBMISSION_UNCERTAIN
    assert rt.runs.require(run.id).finished_at is None


def test_starting_run_is_reconciled_as_uncertain_on_application_restart(platform):
    ws, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    starting = rt.runs.require(run.id)
    starting.transition(RunStatus.STARTING)
    rt.run_repository.save(starting)
    platform.close()
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings
    restarted = Platform(Settings(catalog_path=platform.catalog.path))
    restarted.initialize()
    try:
        recovered = restarted.workspace(ws.id).runs.require(run.id)
        assert recovered.status == RunStatus.SUBMISSION_UNCERTAIN
        assert recovered.finished_at is None
        assert "reconcile" in recovered.error_message
        assert restarted.workspace(ws.id).jobs.dequeue() is None
    finally:
        restarted.close()


def test_stale_snapshot_and_frozen_experiment_are_rejected(platform):
    ws, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    stale = rt.runs.require(run.id)
    rt.runs.request_cancel(run.id, actor_id="local-user")
    stale.notes = "stale snapshot"
    with pytest.raises(ConflictError, match="changed concurrently"):
        rt.run_repository.save(stale)
    with pytest.raises(ConflictError, match="immutable"):
        rt.experiments.attach_code(exp.id, code_ref="changed", notebook_path="other", actor_id="local-user")
    frozen = rt.experiments.require(exp.id)
    frozen.config["seed"] = 999
    with pytest.raises(ConflictError, match="immutable"):
        rt.experiments._repo.save(frozen)
    assert rt.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED


def test_launch_rolls_back_if_snapshot_version_conflicts(platform, monkeypatch):
    ws, rt, exp = setup_experiment(platform)
    monkeypatch.setattr(rt.experiments, "mark_active", lambda *a, **kw: (_ for _ in ()).throw(
        ConflictError("Experiment changed while launching; reload the current specification.")))
    with pytest.raises(ConflictError, match="changed while launching"):
        rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    with closing(connect(rt.session.path)) as connection:
        assert connection.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    unchanged = rt.experiments.require(exp.id)
    assert unchanged.code_ref == "abc123" and not unchanged.frozen


def test_queue_deduplication_backoff_retry_limit_and_cancel_priority(platform):
    _, rt, _ = setup_experiment(platform)
    submit = rt.jobs.enqueue("run.submit", {"run_id": "same"}, dedup_key="submit:same")
    assert rt.jobs.enqueue("run.submit", {"run_id": "same"}, dedup_key="submit:same").id == submit.id
    with pytest.raises(ConflictError):
        rt.jobs.enqueue("run.submit", {"run_id": "other"}, dedup_key="submit:same")
    rt.jobs.enqueue("run.inspect", {"id": "inspect"})
    rt.jobs.enqueue("run.cancel", {"id": "cancel"})
    first = rt.jobs.dequeue()
    assert first.kind == "run.cancel"
    rt.jobs.ack(first)
    # Ambiguous submissions are failed, never generically retried.
    second = rt.jobs.dequeue()
    assert second.kind == "run.submit"
    rt.jobs.fail(second, "ambiguous", retry=True)
    third = rt.jobs.dequeue()
    assert third.kind == "run.inspect"
    rt.jobs.fail(third, "transient", retry=True)
    assert rt.jobs.dequeue() is None  # retry backoff


def test_workspace_provisioning_failure_can_be_recovered(platform, monkeypatch):
    import agent_platform.infrastructure.persistence.catalog as catalog_module
    original = catalog_module.migrate_workspace
    monkeypatch.setattr(catalog_module, "migrate_workspace", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("injected migration failure")))
    with pytest.raises(RuntimeError, match="injected"):
        platform.workspaces.create(name="retry", slug="retry", actor_id="local-user")
    failed = next(workspace for workspace in platform.catalog.list() if workspace.slug == "retry")
    with pytest.raises(ConflictError):
        platform.workspace(failed.id)
    monkeypatch.setattr(catalog_module, "migrate_workspace", original)
    platform.catalog.provision(failed.id)
    assert failed.id in platform.catalog.ready_workspace_ids()


def test_second_coordinator_is_blocked_until_owned_shutdown(platform):
    from agent_platform.apps.bootstrap import Platform
    contender = Platform(platform.settings)
    with pytest.raises(RuntimeError, match="Another coordinator"):
        contender.initialize()
    platform.close()
    contender.initialize()
    assert contender.scheduler.running
    contender.close()


def test_ready_workspace_migrates_at_startup_and_api_get_does_not(platform):
    ws, _, exp = setup_experiment(platform)
    path = platform.catalog.workspace_path(ws.id)
    Path(path).unlink()
    with closing(sqlite3.connect(path)) as connection:
        schema.migrate_workspace(connection, target_version=1)
        from agent_platform.infrastructure.persistence.serialization import encode
        import json
        legacy_payload = encode(exp)
        legacy_payload["version"] = 1
        connection.execute(
            "INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
            (exp.id, ws.id, exp.status.value, exp.created_at.isoformat(), 1,
             json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"))),
        )
        connection.execute(
            "INSERT INTO jobs(id,kind,payload,state,attempts,available_at,last_error) VALUES('old-job','inspect','{}','pending',0,?,'kept')",
            (utcnow().isoformat(),),
        )
        connection.commit()
    # Startup migrates catalog-known READY workspaces before serving requests.
    platform.close()
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings
    restarted = Platform(Settings(catalog_path=platform.catalog.path))
    restarted.initialize()
    try:
        with closing(connect(path)) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == schema.WORKSPACE_VERSION
            assert connection.execute("SELECT id FROM experiments WHERE id=?", (exp.id,)).fetchone()[0] == exp.id
            assert connection.execute("SELECT last_error FROM jobs WHERE id='old-job'").fetchone()[0] == "kept"
        from fastapi.testclient import TestClient
        from agent_platform.apps.api.main import create_app
        with TestClient(create_app(platform=restarted), base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            assert client.get("/v1/workspaces").status_code == 200
            with closing(connect(path)) as connection:
                connection.execute("PRAGMA user_version=1")
            assert client.get("/v1/workspaces").status_code == 200
            with closing(connect(path)) as connection:
                assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        restarted.close()


def test_workspace_v6_database_migrates_request_idempotency_on_temporary_file(tmp_path):
    import json
    path=tmp_path/"workspace-v6.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        schema.migrate_workspace(connection,target_version=6)
        assert connection.execute("PRAGMA user_version").fetchone()[0]==6
        old_payload={"id":"req_preserved","workspace_id":"ws_migration","created_by":"local-user",
                     "text":"preserve this request","task_kind":"Processing","agent_profile":"",
                     "status":"WAITING_USER","created_at":"2026-10-01T00:00:00+00:00",
                     "updated_at":"2026-10-01T00:00:00+00:00","baseline_id":"base-v1"}
        connection.execute("INSERT INTO requests(id,workspace_id,created_at,updated_at,payload) VALUES(?,?,?,?,?)",
                           (old_payload["id"],old_payload["workspace_id"],old_payload["created_at"],old_payload["updated_at"],json.dumps(old_payload,sort_keys=True)))
        connection.commit()
        schema.migrate_workspace(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0]==schema.WORKSPACE_VERSION
        columns={row[1] for row in connection.execute("PRAGMA table_info(requests)")}
        assert "idempotency_key" in columns
        indexes={row[1] for row in connection.execute("PRAGMA index_list(requests)")}
        assert "requests_idempotency" in indexes
        preserved=json.loads(connection.execute("SELECT payload FROM requests WHERE id=?",(old_payload["id"],)).fetchone()[0])
        assert preserved==old_payload
        connection.execute("UPDATE requests SET idempotency_key=? WHERE id=?",("same-key",old_payload["id"]))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO requests(id,workspace_id,created_at,updated_at,payload,idempotency_key) VALUES(?,?,?,?,?,?)",
                               ("req_duplicate","ws_migration","2026-10-02T00:00:00+00:00","2026-10-02T00:00:00+00:00",json.dumps({"id":"req_duplicate"}),"same-key"))


def test_workspace_v8_database_migrates_notion_mirror_without_losing_runs_jobs_or_events(tmp_path):
    import json
    path = tmp_path / "workspace-v8.sqlite3"
    run_payload = {"id": "run_before_v9", "status": "SUCCEEDED", "version": 4}
    event_payload = {"event": "run.completed", "run_id": "run_before_v9"}
    job_payload = {"run_id": "run_before_v9", "kind": "inspect"}
    created_at = "2026-10-01T00:00:00+00:00"
    with closing(sqlite3.connect(path)) as connection:
        schema.migrate_workspace(connection, target_version=8)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 8
        connection.execute(
            "INSERT INTO experiments(id,workspace_id,status,created_at,version,payload) VALUES(?,?,?,?,?,?)",
            ("exp_before_v9", "ws_migration", "READY", created_at, 1, json.dumps({"id": "exp_before_v9"})),
        )
        connection.execute(
            "INSERT INTO runs(id,workspace_id,experiment_id,status,created_at,version,request_key,payload) VALUES(?,?,?,?,?,?,?,?)",
            ("run_before_v9", "ws_migration", "exp_before_v9", "SUCCEEDED", created_at, 4, None, json.dumps(run_payload)),
        )
        connection.execute(
            "INSERT INTO events(id,workspace_id,event_type,aggregate_type,aggregate_id,actor_id,created_at,payload) VALUES(?,?,?,?,?,?,?,?)",
            ("evt_before_v9", "ws_migration", "run.completed", "run", "run_before_v9", "owner", created_at, json.dumps(event_payload)),
        )
        connection.execute(
            "INSERT INTO jobs(id,kind,payload,state,attempts,available_at,last_error) VALUES(?,?,?,?,?,?,?)",
            ("job_before_v9", "inspect", json.dumps(job_payload), "pending", 1, created_at, "preserve"),
        )
        connection.commit()
        schema.migrate_workspace(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == schema.WORKSPACE_VERSION
        assert json.loads(connection.execute("SELECT payload FROM runs WHERE id='run_before_v9'").fetchone()[0]) == run_payload
        assert json.loads(connection.execute("SELECT payload FROM events WHERE id='evt_before_v9'").fetchone()[0]) == event_payload
        job = connection.execute("SELECT kind,payload,state,attempts,last_error FROM jobs WHERE id='job_before_v9'").fetchone()
        assert tuple(job) == ("inspect", json.dumps(job_payload), "pending", 1, "preserve")
        notion_tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"notion_mirror", "notion_run_mirrors"} <= notion_tables


def test_missing_ready_workspace_is_not_recreated_empty(platform, tmp_path):
    ws, _, _ = setup_experiment(platform)
    healthy, _, _ = setup_experiment(platform)
    path = platform.catalog.workspace_path(ws.id)
    Path(path).unlink()
    platform.close()
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings
    restarted = Platform(Settings(catalog_path=platform.catalog.path))
    restarted.initialize()
    try:
        assert not Path(path).exists()
        with closing(connect(platform.catalog.path)) as connection:
            state = connection.execute("SELECT provisioning_state FROM workspaces WHERE id=?", (ws.id,)).fetchone()[0]
        assert state == "FAILED"
        assert healthy.id in restarted.catalog.ready_workspace_ids()
    finally:
        restarted.close()
    second_restart = Platform(Settings(catalog_path=platform.catalog.path))
    second_restart.initialize()
    try:
        assert not Path(path).exists()
        assert healthy.id in second_restart.catalog.ready_workspace_ids()
        with pytest.raises(ConflictError, match="missing"):
            second_restart.catalog.provision(ws.id)
        restored = tmp_path / "restored.sqlite3"
        with closing(sqlite3.connect(restored)) as connection:
            schema.migrate_workspace(connection)
        Path(restored).replace(path)
        second_restart.catalog.initialize()
        assert ws.id in second_restart.catalog.ready_workspace_ids()
    finally:
        second_restart.close()


def test_real_api_process_restart_preserves_workspace_run_and_comments(tmp_path):
    import httpx
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = {**os.environ, "AGENT_CATALOG_PATH": str(tmp_path / "catalog.sqlite3"),
           "AGENT_AUTH_MODE": "local", "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin}
    def request_stop(process):
        if process.poll() is None:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    def start():
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                                    "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("API process exited during startup")
            try:
                if httpx.get(origin + "/health", timeout=0.5).status_code == 200:
                    return process
            except httpx.HTTPError:
                time.sleep(0.05)
        request_stop(process)
        raise TimeoutError("API process did not become healthy")
    def stop(process):
        request_stop(process)
        exit_code = process.returncode
        output = process.stdout.read()
        assert "Application shutdown complete" in output, output
        expected_codes = {0, 3} if os.name == "nt" else {0, -signal.SIGTERM}
        assert exit_code in expected_codes, output
    process = start()
    try:
        with httpx.Client(base_url=origin, timeout=5) as client:
            index = Path(__file__).parents[1] / "frontend" / "dist" / "index.html"
            if index.is_file():
                page = client.get("/")
                assert page.status_code == 200 and "<div id=\"root\"></div>" in page.text
                asset = next(line.split('src="')[1].split('"')[0] for line in page.text.splitlines() if "<script" in line)
                assert client.get(asset).status_code == 200
            ws = client.post("/v1/workspaces", json={"name": "Durable", "slug": "durable"}).json()
            prefix = f"/v1/workspaces/{ws['id']}"
            exp = client.post(prefix + "/experiments", json={
                "name": "Persisted", "objective": "restart a real local job", "code_ref": "local:training.linear_synthetic",
                "config": {"recipe":"training.linear_synthetic","run_config":{"steps":25,"seed":0,"step_delay_seconds":0.02}},
            }).json()
            launched=client.post(prefix + f"/experiments/{exp['id']}/runs", json={"provider": "local"})
            assert launched.status_code==202,launched.text
            run=launched.json();deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                observed=client.get(prefix+f"/runs/{run['id']}").json()
                if observed["status"] in {"SUCCEEDED","FAILED","SUBMISSION_UNCERTAIN"}:break
                time.sleep(.1)
            assert observed["status"]=="SUCCEEDED",observed
            assert client.post(prefix + f"/runs/{run['id']}/comments", json={"body": "survives restart"}).status_code == 201
            artifact_rows=client.get(prefix+f"/runs/{run['id']}/artifacts").json()
            report=next(item for item in artifact_rows if item["kind"]=="report")
            report_path=prefix+f"/runs/{run['id']}/artifacts/{report['id']}/content"
            report_bytes=client.get(report_path).content
            assert b"Outcome: SUCCEEDED" in report_bytes and run["id"].encode() in report_bytes
            persisted_artifacts={(item["id"],item["kind"],item["relative_path"],item["sha256"],item["size_bytes"]) for item in artifact_rows}
            assert client.get("/health").json()["execution_enabled"] is True
        stop(process)
        process = start()
        with httpx.Client(base_url=origin, timeout=5) as client:
            assert client.get(prefix + f"/runs/{run['id']}").json()["status"] == "SUCCEEDED"
            assert client.get(prefix + f"/runs/{run['id']}/comments").json()[0]["body"] == "survives restart"
            restored=client.get(prefix+f"/runs/{run['id']}/artifacts").json()
            assert {(item["id"],item["kind"],item["relative_path"],item["sha256"],item["size_bytes"]) for item in restored}==persisted_artifacts
            restored_report=client.get(prefix+f"/runs/{run['id']}/artifacts/{report['id']}/content").content
            assert restored_report==report_bytes
            assert client.get("/health").json()["coordinator_lock"] == "held"
    finally:
        if process.poll() is None:
            stop(process)
