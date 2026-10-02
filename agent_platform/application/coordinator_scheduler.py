"""Single-app maintenance scheduler for SQLite recovery only during M1."""

import logging
from datetime import datetime, timezone
from threading import Event, Lock, Thread
from typing import Callable


logger = logging.getLogger(__name__)


class CoordinatorScheduler:
    """Owns bounded local job dispatch and exact-attempt recovery inside one app."""

    def __init__(self, recover_on_start: Callable[[], None], reconcile_expired: Callable[[], None],
                 process_jobs: Callable[[], None] | None = None, *, interval_seconds: float = 0.5,
                 reconcile_interval_seconds: float = 5.0, clock: Callable[[], datetime] | None = None):
        self._recover_on_start = recover_on_start
        self._reconcile_expired = reconcile_expired
        self._process_jobs = process_jobs or (lambda: None)
        self._interval = interval_seconds
        self._reconcile_interval = reconcile_interval_seconds
        self._stop = Event()
        self._ready = Event()
        self._thread: Thread | None = None
        self._start_error: BaseException | None = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._health_lock = Lock()
        self._last_successful_tick_at: datetime | None = None
        self._last_failure_at: datetime | None = None
        self._last_failure_category: str | None = None
        self._consecutive_failures = 0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def health_snapshot(self) -> dict[str, object]:
        """Return bounded scheduler health without exposing exception text or tracebacks."""
        running = self.running
        now = self._clock()
        with self._health_lock:
            last_success = self._last_successful_tick_at
            last_failure = self._last_failure_at
            failure_category = self._last_failure_category
            consecutive_failures = self._consecutive_failures
        stale_after = max(30.0, self._interval * 5.0, self._reconcile_interval * 2.0)
        if not running:
            status = "unavailable"
        elif consecutive_failures:
            status = "degraded"
        elif last_success is None:
            status = "unknown"
        elif (now - last_success).total_seconds() > stale_after:
            status = "stale"
        else:
            status = "healthy"
        return {
            "status": status,
            "running": running,
            "last_successful_tick_at": last_success.isoformat() if last_success else None,
            "last_failure_at": last_failure.isoformat() if last_failure else None,
            "last_failure_category": failure_category,
            "consecutive_failures": consecutive_failures,
            "stale_after_seconds": int(stale_after),
        }

    def _record_tick_success(self) -> None:
        with self._health_lock:
            self._last_successful_tick_at = self._clock()
            self._consecutive_failures = 0

    def _record_failure(self, category: str) -> None:
        with self._health_lock:
            self._last_failure_at = self._clock()
            self._last_failure_category = category
            self._consecutive_failures += 1

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._ready.clear()
        self._start_error = None
        self._thread = Thread(target=self._run, name="ailab-coordinator", daemon=False)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            self.stop()
            raise RuntimeError("Coordinator recovery did not finish startup in time")
        if self._start_error:
            self.stop()
            raise RuntimeError("Coordinator recovery failed during startup") from self._start_error

    def _run(self) -> None:
        try:
            self._recover_on_start()
        except BaseException as exc:
            self._record_failure("COORDINATOR_RECOVERY_FAILED")
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        last_reconcile = __import__("time").monotonic()
        while not self._stop.wait(self._interval):
            try:
                self._process_jobs()
                now = __import__("time").monotonic()
                if now - last_reconcile >= self._reconcile_interval:
                    self._reconcile_expired()
                    last_reconcile = now
                self._record_tick_success()
            except Exception:
                self._record_failure("COORDINATOR_TICK_FAILED")
                logger.exception("Coordinator worker/reconciliation tick failed; will retry")

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=10)
        if thread.is_alive():
            self._thread = thread
            raise RuntimeError("Coordinator scheduler did not stop cleanly")
