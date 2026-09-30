"""Real PostgreSQL acceptance tests. AGENT_TEST_DATABASE_URL must name a dedicated local catalog."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.entities import utcnow
from agent_platform.ports.errors import ConflictError, NotFoundError, PermissionDeniedError
from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.session import engine_for


@pytest.fixture
def platform():
    url = os.environ.get("AGENT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Dedicated local PostgreSQL URL required; these tests do not use memory/SQLite")
    parsed = make_url(url)
    if parsed.host not in {"127.0.0.1", "localhost"} or not (parsed.database or "").startswith("ailab_test_"):
        pytest.fail("Integration tests require a local catalog with the ailab_test_ prefix")
    # The named catalog is unique to this test session; preserve any pre-existing DB on collision.
    admin = engine_for(parsed.set(database="postgres"))
    database = "ailab_test_" + uuid4().hex
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
    app = Platform(Settings(catalog_url=parsed.set(database=database).render_as_string(hide_password=False)))
    app.initialize()
    try:
        yield app
    finally:
        with app.catalog.engine.connect() as conn:
            names = conn.execute(select(schema.workspaces.c.database_name)).scalars().all()
        app.close()
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            # Only drop DBs created by this fixture; validated UUID identifiers, never user data.
            for name in [*names, database]:
                import re
                assert re.fullmatch(r"ailab_(?:ws|test)_[0-9a-f]{32}", name)
                conn.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        admin.dispose()


def setup_experiment(platform, slug="competition"):
    ws = platform.workspaces.create(name=slug, slug=slug, actor_id="local-user")
    rt = platform.workspace(ws.id)
    exp = rt.experiments.create(workspace_id=ws.id, name="baseline", objective="test", actor_id="local-user",
                                dataset_version="fixture-v1", validation_scope="subset", config={"seed": 7})
    rt.experiments.attach_code(exp.id, code_ref="fixture-commit", notebook_path="fixture.ipynb", actor_id="local-user")
    return ws, rt, exp


def row_count(rt, table):
    with rt.session.connection() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar_one()


def test_migrations_and_physical_workspace_isolation(platform):
    ws1, rt1, exp1 = setup_experiment(platform, "one")
    ws2, rt2, exp2 = setup_experiment(platform, "two")
    assert rt1.session.engine.url.database != rt2.session.engine.url.database
    assert rt1.experiments.list(ws2.id) == []
    with pytest.raises(NotFoundError):
        rt2.experiments.require(exp1.id)
    exp2.workspace_id = ws1.id
    with pytest.raises(PermissionDeniedError):
        rt2.experiments._repo.save(exp2)
    with rt1.session.connection() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0001_workspace"
    platform.catalog.initialize()  # repeat migration is a no-op
    assert len(platform.workspaces.list()) == 2


def test_atomic_run_job_event_rollback(platform, monkeypatch):
    ws, rt, exp = setup_experiment(platform)
    count = row_count(rt, schema.events)
    publish = rt.events.publish
    def fail_after_write(event):
        publish(event)
        if event.event_type == "run.queued":
            raise RuntimeError("injected failure after enqueue and event write")
    monkeypatch.setattr(rt.events, "publish", fail_after_write)
    with pytest.raises(RuntimeError):
        rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    assert rt.runs.list() == []
    assert row_count(rt, schema.jobs) == 0
    assert row_count(rt, schema.events) == count
    assert not rt.experiments.require(exp.id).frozen


def test_restart_history_comments_and_idempotency(platform):
    ws, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="request-1")
    rt.collaboration.comment_on_run(run.id, author_id="local-user", body="subset validation")
    restarted = Platform(platform.settings)
    restarted.initialize()
    try:
        rt2 = restarted.workspace(ws.id)
        assert rt2.runs.require(run.id).spec_snapshot["config"] == {"seed": 7}
        assert rt2.collaboration.list_run_comments(run.id)[0].body == "subset validation"
        duplicate = rt2.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="request-1")
        assert duplicate.id == run.id
        assert row_count(rt2, schema.jobs) == 1
        with pytest.raises(ConflictError):
            rt2.runs.launch(exp.id, provider="kaggle", actor_id="local-user", request_key="request-1")
        assert rt2.jobs.dequeue().payload["run_id"] == run.id
        rerun = rt2.runs.launch(exp.id, provider="local", actor_id="local-user", request_key="request-2")
        assert rerun.id != run.id and rerun.spec_snapshot == run.spec_snapshot
    finally:
        restarted.close()


def test_concurrent_idempotent_launch_creates_one_intent(platform):
    ws, _, exp = setup_experiment(platform)
    def launch(_):
        return platform.workspace(ws.id).runs.launch(exp.id, provider="local", actor_id="local-user", request_key="racing-key")
    with ThreadPoolExecutor(max_workers=2) as workers:
        result = list(workers.map(launch, range(2)))
    assert result[0].id == result[1].id
    rt = platform.workspace(ws.id)
    assert len(rt.runs.list()) == 1 and row_count(rt, schema.jobs) == 1
    assert sum(event.event_type == "run.queued" for event in rt.events.list(ws.id)) == 1


def test_launch_rolls_back_when_spec_changes_before_freeze(platform, monkeypatch):
    ws, rt, exp = setup_experiment(platform)
    save = rt.run_repository.save
    def change_spec_after_intent(run):
        save(run)
        # A separate UOW commits a code edit between snapshot and freeze.
        platform.workspace(ws.id).experiments.attach_code(
            exp.id, code_ref="concurrent-code", notebook_path="changed.ipynb", actor_id="local-user",
        )
    monkeypatch.setattr(rt.run_repository, "save", change_spec_after_intent)
    with pytest.raises(ConflictError, match="changed while launching"):
        rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    assert rt.runs.list() == [] and row_count(rt, schema.jobs) == 0
    current = rt.experiments.require(exp.id)
    assert current.code_ref == "concurrent-code" and not current.frozen


def test_stale_writer_rejected_and_spec_frozen(platform):
    ws, rt, exp = setup_experiment(platform)
    run = rt.runs.launch(exp.id, provider="local", actor_id="local-user")
    stale = rt.runs.require(run.id)
    rt.runs.request_cancel(run.id, actor_id="local-user")
    stale.notes = "would overwrite cancellation"
    with pytest.raises(ConflictError):
        rt.run_repository.save(stale)
    with pytest.raises(ConflictError):
        rt.experiments.attach_code(exp.id, code_ref="changed", notebook_path="other", actor_id="local-user")
    frozen = rt.experiments.require(exp.id)
    frozen.config["seed"] = 99
    with pytest.raises(ConflictError):
        rt.experiments._repo.save(frozen)


def test_job_lease_fencing_retry_and_cancel_priority(platform):
    _, rt, _ = setup_experiment(platform)
    rt.jobs.enqueue("run.submit", {"run_id": "1"}, dedup_key="submit:1")
    same = rt.jobs.enqueue("run.submit", {"run_id": "1"}, dedup_key="submit:1")
    rt.jobs.enqueue("run.cancel", {"run_id": "2"})
    first = rt.jobs.dequeue()
    assert first.kind == "run.cancel"
    rt.jobs.ack(first)
    old = rt.jobs.dequeue()
    assert old.id == same.id
    with rt.session.engine.begin() as conn:
        conn.execute(update(schema.jobs).where(schema.jobs.c.id == old.id).values(leased_until=utcnow() - timedelta(seconds=1)))
    current = rt.jobs.dequeue()
    assert current.id == old.id and current.attempts == 2 and current.lease_token != old.lease_token
    with pytest.raises(ConflictError):
        rt.jobs.ack(old)
    rt.jobs.renew(current)
    rt.jobs.fail(current, "transient")
    assert rt.jobs.dequeue() is None  # backoff is honored
    with rt.session.engine.begin() as conn:
        conn.execute(update(schema.jobs).where(schema.jobs.c.id == old.id).values(available_at=utcnow() - timedelta(seconds=1)))
    final = rt.jobs.dequeue()
    rt.jobs.fail(final, "retry limit", retry=True)
    with rt.session.connection() as conn:
        assert conn.execute(select(schema.jobs.c.state).where(schema.jobs.c.id == final.id)).scalar() == "failed"


def test_concurrent_workers_do_not_claim_the_same_job(platform):
    ws, rt, _ = setup_experiment(platform)
    for i in range(8):
        rt.jobs.enqueue("test", {"index": i})
    def claim(_):
        worker = platform.workspace(ws.id)
        job = worker.jobs.dequeue()
        worker.jobs.ack(job)
        return job.id
    with ThreadPoolExecutor(max_workers=4) as executor:
        ids = list(executor.map(claim, range(8)))
    assert len(set(ids)) == 8


def test_catalog_permissions_and_sessions(platform):
    ws, _, _ = setup_experiment(platform)
    platform.catalog.ensure_user("viewer", "Viewer")
    platform.catalog.grant(ws.id, "local-user", "viewer", "viewer")
    assert platform.catalog.authorize(ws.id, "viewer") == "viewer"
    with pytest.raises(PermissionDeniedError):
        platform.catalog.authorize(ws.id, "viewer", write=True)
    with pytest.raises(NotFoundError):
        platform.catalog.authorize(ws.id, "stranger")
    with pytest.raises(PermissionDeniedError):
        platform.catalog.grant(ws.id, "viewer", "local-user", "member")
    token = platform.catalog.create_session("viewer")
    assert platform.catalog.session(token)["user_id"] == "viewer"
    platform.catalog.revoke_session(token)
    assert platform.catalog.session(token) is None


def test_provisioning_failure_can_resume(platform, monkeypatch):
    from agent_platform.infrastructure.persistence import catalog as catalog_module
    migrate = catalog_module.migrate
    monkeypatch.setattr(catalog_module, "migrate", lambda *args: (_ for _ in ()).throw(RuntimeError("migration failure")))
    with pytest.raises(RuntimeError):
        platform.workspaces.create(name="retry", slug="retry", actor_id="local-user")
    workspace = platform.workspaces.list()[0]
    with pytest.raises(ConflictError):
        platform.workspace(workspace.id)
    monkeypatch.setattr(catalog_module, "migrate", migrate)
    platform.catalog.provision(workspace.id)
    assert platform.workspace(workspace.id).experiments.list(workspace.id) == []
