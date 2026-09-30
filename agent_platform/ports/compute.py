from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, Sequence


class ComputeState(str, Enum):
    QUEUED = "QUEUED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


@dataclass(slots=True)
class ComputeRequest:
    workspace_id: str
    experiment_id: str
    run_id: str
    account_ref: str | None
    accelerator: str | None
    notebook_path: str | None
    code_ref: str | None
    config: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ComputeHandle:
    provider: str
    account_ref: str | None
    remote_run_id: str | None = None
    remote_ref: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ComputeStatus:
    state: ComputeState
    progress: float | None = None
    eta_seconds: int | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    message: str | None = None


@dataclass(slots=True)
class ComputeAccount:
    provider: str
    account_ref: str
    display_name: str
    available: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


class ComputeSubmitter(Protocol):
    def submit(self, request: ComputeRequest) -> ComputeHandle: ...


class ComputeMonitor(Protocol):
    def status(self, handle: ComputeHandle) -> ComputeStatus: ...
    def logs(self, handle: ComputeHandle, *, tail: int = 400) -> str: ...


class ComputeController(Protocol):
    def cancel(self, handle: ComputeHandle) -> None: ...


class ComputeInventory(Protocol):
    def list_accounts(self) -> Sequence[ComputeAccount]: ...


class ComputeProvider(ComputeSubmitter, ComputeMonitor, ComputeController, ComputeInventory, Protocol):
    @property
    def name(self) -> str: ...
