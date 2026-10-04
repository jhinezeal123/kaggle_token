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
    # Opaque provider identity, both optional and provider-neutral. An adapter
    # may set them only once it has proven the exact remote attempt; they are
    # never a local path, PID, token or a value reconstructed from a handle.
    remote_ref: str | None = None
    remote_run_id: str | None = None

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
    not_sent: bool = False

@dataclass(frozen=True)
class MonitorPolicy:
    detached: bool = False
    initial_poll_seconds: float = 0.2
    maximum_poll_seconds: float = 0.2

@dataclass(frozen=True)
class OutputManifest:
    run_id: str
    result: dict[str, Any]
    artifacts: tuple[dict[str, Any], ...]

class NotebookEnv(Protocol):
    """Narrow replaceable execution boundary; no local PID/path leaks into callers."""
    def prepare(self, bundle_ref: str, run_id: str, manifest_sha256: str,
                context: dict[str, Any] | None = None) -> str: ...
    def submit(self, handle: str, *, before_submit: Any | None = None) -> LaunchReceipt:
        """Run the final durable cancellation/claim check immediately before launch."""
        ...
    def inspect(self, handle: str) -> RunObservation: ...
    def pull_logs(self, handle: str, cursor: str, limit: int, *, final: bool = False) -> LogDelta: ...
    def request_cancel(self, handle: str) -> CancellationReceipt: ...
    def collect(self, handle: str) -> OutputManifest: ...
    def collect_checkpoint(self, handle: str) -> dict[str, Any] | None:
        """Collect a hash-checked resumable checkpoint after confirmed termination."""
        ...
    def monitor_policy(self, handle: str) -> MonitorPolicy: ...
