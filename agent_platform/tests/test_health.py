from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event, Lock
import time

from fastapi.testclient import TestClient

from agent_platform.application.account_service import AccountService, _SAFE_REFRESH_ERROR
from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
from agent_platform.apps.api.auth import SESSION_COOKIE
from agent_platform.apps.api.main import create_app
from agent_platform.domain.entities import utcnow
from agent_platform.infrastructure.memory import InMemoryJobQueue


def _client(platform, *, base_url="http://127.0.0.1"):
    return TestClient(create_app(platform=platform), base_url=base_url, client=("127.0.0.1", 50000))


def _wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "condition did not become true before timeout"


def test_scheduler_health_distinguishes_unknown_failure_recovery_stale_and_stopped():
    class Clock:
        value = datetime(2026, 10, 2, tzinfo=timezone.utc)

        def __call__(self):
            return self.value

    clock = Clock()
    unknown_scheduler = CoordinatorScheduler(lambda: None, lambda: None, interval_seconds=60, clock=clock)
    assert unknown_scheduler.health_snapshot()["status"] == "unavailable"
    unknown_scheduler.start()
    unknown = unknown_scheduler.health_snapshot()
    assert unknown["status"] == "unknown" and unknown["running"] is True
    assert unknown["last_successful_tick_at"] is None
    unknown_scheduler.stop()
    assert unknown_scheduler.health_snapshot()["status"] == "unavailable"

    failed = Event()
    recovered = Event()
    hold_for_stop = Event()
    calls = 0
    calls_lock = Lock()

    def process_jobs():
        nonlocal calls
        with calls_lock:
            calls += 1
            call = calls
        if call == 1:
            failed.set()
            raise RuntimeError("KGAT_do_not_expose_or_store")
        if call == 2:
            recovered.set()
            return
        hold_for_stop.wait(3)

    scheduler = CoordinatorScheduler(lambda: None, lambda: None, process_jobs,
                                     interval_seconds=0.01, reconcile_interval_seconds=1, clock=clock)
    scheduler.start()
    assert failed.wait(2)
    _wait_for(lambda: scheduler.health_snapshot()["status"] == "degraded")
    degraded = scheduler.health_snapshot()
    assert degraded["consecutive_failures"] == 1
    assert degraded["last_failure_category"] == "COORDINATOR_TICK_FAILED"
    assert degraded["last_failure_at"] == clock.value.isoformat()
    assert degraded["last_successful_tick_at"] is None
    assert "KGAT_do_not_expose" not in str(degraded)

    clock.value += timedelta(seconds=2)
    assert recovered.wait(2)
    _wait_for(lambda: scheduler.health_snapshot()["last_successful_tick_at"] is not None)
    _wait_for(lambda: calls >= 3)
    healthy = scheduler.health_snapshot()
    assert healthy["status"] == "healthy"
    assert healthy["consecutive_failures"] == 0
    assert healthy["last_successful_tick_at"] == clock.value.isoformat()
    assert healthy["last_failure_category"] == "COORDINATOR_TICK_FAILED"

    clock.value += timedelta(seconds=31)
    stale = scheduler.health_snapshot()
    assert stale["status"] == "stale" and stale["running"] is True
    hold_for_stop.set()
    scheduler.stop()
    stopped = scheduler.health_snapshot()
    assert stopped["status"] == "unavailable" and stopped["running"] is False


def test_workspace_health_is_scoped_redacted_and_reads_only_cached_account_state(platform):
    # Seed deterministic account-job state before the live scheduler can claim it.
    platform.scheduler.stop()
    first = platform.workspaces.create(name="Health A", slug="health-a", actor_id="local-user")
    second = platform.workspaces.create(name="Health B", slug="health-b", actor_id="local-user")
    first_runtime = platform.workspace(first.id)
    second_runtime = platform.workspace(second.id)

    first_runtime.jobs.enqueue("health.pending", {"private_payload": "KGAT_payload_secret"})
    first_runtime.jobs.enqueue("health.running", {})
    first_runtime.jobs.dequeue(kind="health.running")
    first_runtime.jobs.enqueue("health.failed", {})
    failed_job = first_runtime.jobs.dequeue(kind="health.failed")
    first_runtime.jobs.fail(failed_job, "KGAT_private_failure_secret", retry=False)
    second_runtime.jobs.enqueue("health.pending", {})

    platform.catalog.save_local_account_snapshot({
        "account_ref": "private-account-ref", "provider": "kaggle", "state": "NEEDS_IDENTITY_VERIFICATION",
        "identity_verified": False, "credential_present": False, "observed_at": utcnow().isoformat(),
    })
    platform.catalog.enqueue_account_refresh("private-account-ref")
    refresh = platform.catalog.claim_account_refresh()
    assert refresh is not None
    assert platform.catalog.fail_account_refresh(refresh["id"], refresh["lease_token"], _SAFE_REFRESH_ERROR)

    class NoSourceInventory:
        discover_calls = 0
        refresh_calls = 0

        def discover(self):
            self.discover_calls += 1
            raise AssertionError("health reads must not rediscover account files")

        def refresh(self, account_ref):
            self.refresh_calls += 1
            raise AssertionError("health reads must not refresh accounts")

    inventory = NoSourceInventory()
    platform.accounts = AccountService(platform.catalog, inventory)

    with _client(platform) as client:
        first_response = client.get(f"/v1/workspaces/{first.id}/health")
        assert first_response.status_code == 200
        first_health = first_response.json()
        assert first_health["workspace_id"] == first.id
        assert first_health["jobs"] == {"pending": 1, "running": 1, "done": 0, "failed": 1}
        assert first_health["coordinator"]["status"] in {"unknown", "healthy", "degraded", "stale", "unavailable"}
        assert first_health["accounts"]["status"] == "degraded"
        assert first_health["accounts"]["account_count"] == 1
        assert first_health["accounts"]["quota_stale_count"] == 1
        assert first_health["accounts"]["refresh_jobs"]["counts_by_state"]["failed"] == 1
        assert first_health["accounts"]["refresh_jobs"]["recent_failures"][0]["reason"] == _SAFE_REFRESH_ERROR
        serialized = first_response.text
        assert "KGAT_private_failure_secret" not in serialized
        assert "KGAT_payload_secret" not in serialized
        assert "private-account-ref" not in serialized
        assert second.id not in serialized

        second_response = client.get(f"/v1/workspaces/{second.id}/health")
        assert second_response.status_code == 200
        assert second_response.json()["jobs"] == {"pending": 1, "running": 0, "done": 0, "failed": 0}
    assert inventory.discover_calls == inventory.refresh_calls == 0


def test_workspace_health_requires_workspace_owner_and_marks_missing_database_unavailable(platform):
    workspace = platform.workspaces.create(name="Private Health", slug="private-health", actor_id="local-user")
    platform.catalog.ensure_user("github:viewer", "viewer")
    platform.catalog.grant(workspace.id, "local-user", "github:viewer", "viewer")
    platform.settings = replace(
        platform.settings, auth_mode="github", github_client_id="fixture-id", github_client_secret="fixture-secret",
        github_allowed_logins=("owner", "viewer"), public_url="https://team.example",
    )
    owner_session = platform.catalog.create_session("local-user")
    viewer_session = platform.catalog.create_session("github:viewer")
    with _client(platform, base_url="https://team.example") as client:
        client.cookies.set(SESSION_COOKIE, owner_session, domain="team.example", path="/")
        owner_response = client.get(f"/v1/workspaces/{workspace.id}/health")
        assert owner_response.status_code == 200
        assert owner_response.json()["accounts"]["status"] == "unavailable"
        client.cookies.set(SESSION_COOKIE, viewer_session, domain="team.example", path="/")
        assert client.get(f"/v1/workspaces/{workspace.id}/health").status_code == 403

    missing_workspace = platform.workspaces.create(name="Missing Health DB", slug="missing-health-db", actor_id="local-user")
    database = platform.catalog.workspace_path(missing_workspace.id)
    # Keep the coordinator from opening the file during this deliberate missing-file probe.
    platform.scheduler.stop()
    database.unlink()
    with _client(platform, base_url="https://team.example") as client:
        client.cookies.set(SESSION_COOKIE, owner_session, domain="team.example", path="/")
        response = client.get(f"/v1/workspaces/{missing_workspace.id}/health")
    assert response.status_code == 409
    assert not database.exists()


def test_memory_queue_health_counts_only_current_states():
    queue = InMemoryJobQueue()
    assert queue.counts_by_state() == {"pending": 0, "running": 0, "done": 0, "failed": 0}
    queue.enqueue("health.done", {})
    queue.ack(queue.dequeue(kind="health.done"))
    queue.enqueue("health.failed", {})
    queue.fail(queue.dequeue(kind="health.failed"), "private error", retry=False)
    queue.enqueue("run.submit", {"run_id": "uncertain"})
    queue.quarantine_submission("uncertain", "ambiguous launch")
    assert queue.counts_by_state() == {"pending": 0, "running": 0, "done": 1, "failed": 2}
    assert queue.reconcile_submission("uncertain") is not None
    assert queue.counts_by_state() == {"pending": 0, "running": 1, "done": 1, "failed": 1}
    assert queue.settle_submission("uncertain") == 1
    assert queue.counts_by_state() == {"pending": 0, "running": 0, "done": 2, "failed": 1}
