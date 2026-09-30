"""Single-app maintenance scheduler for SQLite recovery only during M1."""

import logging
from threading import Event, Thread
from typing import Callable


logger = logging.getLogger(__name__)


class CoordinatorScheduler:
    """Owns the app's durable-intent recovery loop; it never launches providers in M1."""

    def __init__(self, recover_on_start: Callable[[], None], reconcile_expired: Callable[[], None], *, interval_seconds: float = 5.0):
        self._recover_on_start = recover_on_start
        self._reconcile_expired = reconcile_expired
        self._interval = interval_seconds
        self._stop = Event()
        self._ready = Event()
        self._thread: Thread | None = None
        self._start_error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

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
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        while not self._stop.wait(self._interval):
            try:
                self._reconcile_expired()
            except Exception:
                logger.exception("Coordinator intent reconciliation failed; will retry inspection")

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=10)
        if thread.is_alive():
            self._thread = thread
            raise RuntimeError("Coordinator scheduler did not stop cleanly")
