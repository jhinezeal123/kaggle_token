from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Protocol

@dataclass(frozen=True)
class PreparedBundle:
    ref: str
    manifest_sha256: str
    artifacts: tuple[dict[str, Any], ...] = ()

@dataclass(frozen=True)
class ExecutionRecord:
    state: str
    handle: str
    manifest_sha256: str
    bundle_ref: str
    updated_at: str

@dataclass(frozen=True)
class LogCursor:
    generation: str | None
    cursor: str

class BundleStore(Protocol):
    def create(self, run_id: str, spec: dict[str, Any]) -> PreparedBundle: ...

class RunEvidenceStore(Protocol):
    def save_execution(self, run_id: str, state: str, handle: str, *, manifest_sha256: str, bundle_ref: str) -> ExecutionRecord: ...
    def execution(self, run_id: str) -> ExecutionRecord | None: ...
    def add_artifact(self, run_id: str, kind: str, path: str, sha256: str, size: int, metadata: dict[str, Any] | None = None) -> None: ...
    def artifacts(self, run_id: str) -> list[dict[str, Any]]: ...
    def append_log(self, run_id: str, text: str, level: str = "INFO") -> int: ...
    def logs(self, run_id: str, after: int = 0, limit: int = 500) -> dict[str, Any]: ...
    def log_cursor(self, run_id: str) -> LogCursor: ...
    def ingest_log_delta(self, run_id: str, expected: LogCursor, generation: str, next_cursor: str,
                         entries: list[dict[str, Any]], *, gap: bool = False) -> bool: ...
