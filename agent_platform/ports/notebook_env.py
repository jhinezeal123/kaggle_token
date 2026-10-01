from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

@dataclass(frozen=True)
class LaunchReceipt:
    run_id: str
    handle: str
    acknowledged_at: datetime

@dataclass(frozen=True)
class RunObservation:
    state: str
    observed_at: datetime
    progress: float | None = None
    metrics: dict[str, float] | None = None
    measurement_at: datetime | None = None
    detail: str | None = None

@dataclass(frozen=True)
class LogDelta:
    generation: str
    next_cursor: str
    entries: tuple[dict[str, Any], ...]
    has_more: bool
    observed_at: datetime
    gap: bool = False

@dataclass(frozen=True)
class CancellationReceipt:
    acknowledged: bool
    terminal_confirmed: bool

@dataclass(frozen=True)
class OutputManifest:
    run_id: str
    result: dict[str, Any]
    artifacts: tuple[dict[str, Any], ...]

class NotebookEnv(Protocol):
    """Narrow replaceable execution boundary; no local PID/path leaks into callers."""
    def prepare(self, bundle_ref: str, run_id: str, manifest_sha256: str) -> str: ...
    def submit(self, handle: str) -> LaunchReceipt: ...
    def inspect(self, handle: str) -> RunObservation: ...
    def pull_logs(self, handle: str, cursor: str, limit: int, *, final: bool = False) -> LogDelta: ...
    def request_cancel(self, handle: str) -> CancellationReceipt: ...
    def collect(self, handle: str) -> OutputManifest: ...
    def collect_checkpoint(self, handle: str) -> dict[str, Any] | None:
        """Collect a hash-checked resumable checkpoint after confirmed termination."""
        ...
