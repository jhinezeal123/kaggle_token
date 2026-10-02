from dataclasses import dataclass
from typing import Any, Literal, Protocol


class ExperimentTracker(Protocol):
    """W&B is expected to implement this port; application code does not import wandb."""

    def start_run(self, *, run_id: str, experiment_name: str, config: dict[str, Any], tags: list[str]) -> str: ...
    def log_metrics(self, tracker_run_id: str, metrics: dict[str, float], *, step: int | None = None) -> None: ...
    def log_artifact(self, tracker_run_id: str, *, name: str, uri: str, metadata: dict[str, Any] | None = None) -> None: ...
    def finish_run(self, tracker_run_id: str, *, status: str) -> None: ...


@dataclass(frozen=True)
class TrackingBinding:
    local_run_id: str
    entity: str
    project: str
    remote_run_id: str
    bound_by: str


@dataclass(frozen=True)
class TrackingCursor:
    history_traversed_end: int
    history_complete: bool
    artifact_cursor: str | None
    artifact_has_more: bool


@dataclass(frozen=True)
class TrackingReadiness:
    """Locally probed, non-secret W&B reader capability snapshot."""

    status: Literal[
        "DISABLED", "CREDENTIALS_MISSING", "SDK_MISSING", "SDK_VERSION_MISMATCH", "READY"
    ]


@dataclass(frozen=True)
class TrackingHistoryPage:
    points: tuple[tuple[int, float], ...]
    has_more: bool
    next_before_step: int | None


@dataclass(frozen=True)
class TrackingBatch:
    summary: tuple[tuple[str, float], ...]
    history: tuple[tuple[str, int, float], ...]
    artifacts: tuple[dict[str, Any], ...]
    history_traversed_end: int
    history_complete: bool
    artifact_cursor: str | None
    artifact_has_more: bool


class TrackingCache(Protocol):
    def bind(self, local_run_id: str, entity: str, project: str, remote_run_id: str, actor_id: str) -> dict[str, Any]: ...
    def snapshot(self, local_run_id: str) -> dict[str, Any]: ...
    def history_page(self, local_run_id: str, metric_key: str, before_step: int | None,
                     limit: int) -> TrackingHistoryPage: ...
    def request_refresh(self, local_run_id: str) -> dict[str, Any]: ...
    def begin_refresh(self, local_run_id: str, job_id: str, lease_token: str) -> bool: ...
    def refresh_context(self, local_run_id: str) -> tuple[TrackingBinding, TrackingCursor]: ...
    def commit_batch(self, local_run_id: str, job_id: str, lease_token: str, batch: TrackingBatch) -> None: ...
    def fail_refresh(self, local_run_id: str, job_id: str, lease_token: str, category: str) -> bool: ...
    def recover_interrupted(self) -> int: ...


class TrackingReader(Protocol):
    def readiness(self) -> TrackingReadiness: ...
    def read(self, binding: TrackingBinding, cursor: TrackingCursor) -> TrackingBatch: ...
