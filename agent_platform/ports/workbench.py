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

@dataclass(frozen=True)
class ParentHistory:
    """Verified frozen parent used to resume a proposal-sourced attempt.

    ``checkpoints`` carries only the durable promoted records the caller declared,
    each re-read from the immutable bundle, checked against its stored hash/size
    and structurally validated. ``result_envelope_present`` reports whether the
    frozen bundle holds an output/result.json file: that file is never success
    evidence on its own, but its presence next to a claimed failure is refused.
    """
    manifest: dict[str, Any]
    checkpoints: tuple[dict[str, Any], ...]
    result_envelope_present: bool

class BundleStore(Protocol):
    def create(self, run_id: str, spec: dict[str, Any]) -> PreparedBundle: ...
    def load_parent(self, bundle_ref: str, manifest_sha256: str,
                    declared: list[dict[str, Any]]) -> ParentHistory: ...

class RunEvidenceStore(Protocol):
    def save_execution(self, run_id: str, state: str, handle: str, *, manifest_sha256: str, bundle_ref: str) -> ExecutionRecord: ...
    def execution(self, run_id: str) -> ExecutionRecord | None: ...
    def add_artifact(self, run_id: str, kind: str, path: str, sha256: str, size: int, metadata: dict[str, Any] | None = None) -> None: ...
    def artifacts(self, run_id: str, after: int = 0, limit: int = 100) -> list[dict[str, Any]]: ...
    def artifact(self, run_id: str, artifact_id: str) -> dict[str, Any] | None: ...
    def append_log(self, run_id: str, text: str, level: str = "INFO") -> int: ...
    def logs(self, run_id: str, after: int = 0, limit: int = 500) -> dict[str, Any]: ...
    def log_cursor(self, run_id: str) -> LogCursor: ...
    def ingest_log_delta(self, run_id: str, expected: LogCursor, generation: str, next_cursor: str,
                         entries: list[dict[str, Any]], *, gap: bool = False) -> bool: ...
    def cancel_operation_state(self, run_id: str) -> str | None: ...
    def ensure_cancel_not_sent(self, run_id: str, detail: str = "") -> bool: ...
    def begin_cancel_operation(self, run_id: str) -> tuple[str, bool]: ...
    def finish_cancel_operation(self, run_id: str, state: str, detail: str = "") -> bool: ...
    def rearm_cancel_operation(self, run_id: str) -> int | None: ...
