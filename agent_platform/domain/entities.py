from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
import math
from uuid import uuid4

from .enums import AgentTaskStatus, ArtifactKind, ExperimentStatus, RunStatus


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


@dataclass(slots=True)
class Workspace:
    name: str
    slug: str
    created_by: str
    description: str = ""
    id: str = field(default_factory=lambda: new_id("ws"))
    created_at: datetime = field(default_factory=utcnow)
    archived: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Idea:
    workspace_id: str
    title: str
    description: str
    hypothesis: str
    created_by: str
    id: str = field(default_factory=lambda: new_id("idea"))
    tags: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=utcnow)


@dataclass(slots=True)
class Experiment:
    workspace_id: str
    name: str
    objective: str
    created_by: str
    id: str = field(default_factory=lambda: new_id("exp"))
    idea_id: str | None = None
    base_experiment_id: str | None = None
    status: ExperimentStatus = ExperimentStatus.DRAFT
    change_summary: str = ""
    code_ref: str | None = None
    notebook_path: str | None = None
    dataset_version: str | None = None
    validation_scope: str = "unspecified"
    config: dict[str, Any] = field(default_factory=dict)
    target_metrics: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    version: int = 0
    frozen: bool = False

    def mark_ready(self) -> None:
        if not self.code_ref and not self.notebook_path:
            raise ValueError("experiment needs code_ref or notebook_path before READY")
        self.status = ExperimentStatus.READY
        self.updated_at = utcnow()


_ALLOWED_RUN_TRANSITIONS: dict[RunStatus, set[RunStatus]] = {
    RunStatus.PENDING: {RunStatus.QUEUED, RunStatus.CANCELLED, RunStatus.FAILED},
    RunStatus.QUEUED: {
        RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED,
        RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.SUBMISSION_UNCERTAIN,
    },
    RunStatus.STARTING: {
        RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED,
        RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.SUBMISSION_UNCERTAIN,
    },
    RunStatus.SUBMISSION_UNCERTAIN: {
        RunStatus.RUNNING, RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED,
    },
    RunStatus.RUNNING: {
        RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCEL_REQUESTED, RunStatus.SUBMISSION_UNCERTAIN,
        RunStatus.CANCELLED,
    },
    RunStatus.CANCEL_REQUESTED: {
        RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.SUCCEEDED, RunStatus.SUBMISSION_UNCERTAIN,
    },
    RunStatus.SUCCEEDED: set(),
    RunStatus.FAILED: set(),
    RunStatus.CANCELLED: set(),
}


@dataclass(slots=True)
class Run:
    workspace_id: str
    experiment_id: str
    provider: str
    requested_by: str
    id: str = field(default_factory=lambda: new_id("run"))
    account_ref: str | None = None
    accelerator: str | None = None
    status: RunStatus = RunStatus.PENDING
    progress: float | None = None
    eta_seconds: int | None = None
    primary_metric_name: str | None = None
    primary_metric_value: float | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    remote_run_id: str | None = None
    remote_ref: str | None = None
    notes: str = ""
    error_message: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime = field(default_factory=utcnow)
    version: int = 0
    request_key: str | None = None
    intent_hash: str | None = None
    spec_snapshot: dict[str, Any] = field(default_factory=dict)

    def transition(self, target: RunStatus, *, error: str | None = None) -> None:
        if target == self.status:
            return
        if target not in _ALLOWED_RUN_TRANSITIONS[self.status]:
            raise ValueError(f"invalid run transition: {self.status.value} -> {target.value}")
        self.status = target
        now = utcnow()
        self.updated_at = now
        if target in {RunStatus.STARTING, RunStatus.RUNNING} and self.started_at is None:
            self.started_at = now
        if target.terminal:
            self.finished_at = now
            self.eta_seconds = 0
        if error:
            self.error_message = error

    def update_progress(self, progress: float | None, eta_seconds: int | None = None) -> None:
        if progress is not None and not 0.0 <= progress <= 1.0:
            raise ValueError("progress must be between 0 and 1")
        if eta_seconds is not None and eta_seconds < 0:
            raise ValueError("eta_seconds must be non-negative")
        if progress is not None:
            self.progress = progress
        if eta_seconds is not None:
            self.eta_seconds = eta_seconds
        self.updated_at = utcnow()

    def record_metric(self, name: str, value: float, *, primary: bool = False) -> None:
        if not name.strip() or not math.isfinite(value):
            raise ValueError("metrics require a name and a finite value")
        self.metrics[name] = float(value)
        if primary:
            self.primary_metric_name = name
            self.primary_metric_value = float(value)
        self.updated_at = utcnow()


@dataclass(slots=True)
class Artifact:
    workspace_id: str
    run_id: str | None
    experiment_id: str | None
    kind: ArtifactKind
    uri: str
    created_by: str
    id: str = field(default_factory=lambda: new_id("art"))
    name: str = ""
    content_hash: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utcnow)


@dataclass(slots=True)
class Comment:
    workspace_id: str
    author_id: str
    body: str
    run_id: str | None = None
    experiment_id: str | None = None
    id: str = field(default_factory=lambda: new_id("cmt"))
    created_at: datetime = field(default_factory=utcnow)


@dataclass(slots=True)
class AgentTask:
    workspace_id: str
    role: str
    instruction: str
    created_by: str
    id: str = field(default_factory=lambda: new_id("task"))
    experiment_id: str | None = None
    run_id: str | None = None
    status: AgentTaskStatus = AgentTaskStatus.PENDING
    input_data: dict[str, Any] = field(default_factory=dict)
    output_data: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
