"""Narrow contracts for the optional run mirror."""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class NotionBinding:
    enabled: bool
    version: int
    parent_page_id: str | None
    collection_marker: str | None
    collection_state: str
    database_id: str | None
    data_source_id: str | None
    database_url: str | None
    collection_job_id: str | None
    collection_create_attempted: bool
    sync_state: str
    sync_requested_version: int
    sync_processing_version: int | None
    sync_acknowledged_version: int
    sync_job_id: str | None
    sync_cursor_created_at: str | None
    sync_cursor_run_id: str | None
    last_sync_at: str | None
    error_category: str | None
    required_action: str | None


@dataclass(frozen=True, slots=True)
class NotionRunMirror:
    run_id: str
    binding_version: int
    remote_page_id: str | None
    create_marker: str
    create_state: str
    desired_version: int
    desired_hash: str
    desired_snapshot: dict[str, Any]
    acknowledged_version: int | None
    acknowledged_hash: str | None
    state: str
    error_category: str | None


@dataclass(frozen=True, slots=True)
class RemoteCollection:
    database_id: str
    data_source_id: str
    url: str
    parent_page_id: str
    marker: str


@dataclass(frozen=True, slots=True)
class RemotePage:
    page_id: str
    url: str
    platform_values: dict[str, Any]


class NotionTransportError(RuntimeError):
    """Sanitized provider failure; never contains the request or response body."""

    def __init__(self, category: str, *, retryable=False, outcome_unknown=False, retry_after_seconds=None):
        super().__init__(category)
        self.category = category
        self.retryable = retryable
        self.outcome_unknown = outcome_unknown
        self.retry_after_seconds = retry_after_seconds


class NotionMirrorStore(Protocol):
    """Persistence operations for one workspace's Notion binding and run pages."""

    def status(self) -> NotionBinding: ...
    def get_run_mirror(self, run_id: str) -> NotionRunMirror | None: ...
    def configure(self, parent_page_id: str) -> NotionBinding: ...
    def queue_collection_init(self, *, confirm_absent: bool = False) -> tuple[NotionBinding, str | None]: ...
    def queue_sync(self, *, confirm_absent_run_id: str | None = None) -> tuple[NotionBinding, str | None]: ...
    def owns_active_claim(self, job_id: str, lease_token: str) -> bool: ...
    def begin_collection(self, job_id: str, binding_version: int, lease_token: str) -> NotionBinding | None: ...
    def mark_collection_create_intent(self, job_id: str, binding_version: int, lease_token: str) -> bool: ...
    def reset_collection_create_intent(self, job_id: str, binding_version: int, lease_token: str) -> bool: ...
    def save_collection(self, job_id: str, binding_version: int, lease_token: str, remote: RemoteCollection) -> bool: ...
    def fail_collection(self, job_id: str, binding_version: int, lease_token: str, *, state: str, category: str, action: str | None = None) -> None: ...
    def defer_job(self, job_id: str, binding_version: int, lease_token: str, kind: str, category: str, *,
                  run_id: str | None = None, create_state: str | None = None) -> None: ...
    def begin_sync(self, job_id: str, binding_version: int, lease_token: str) -> NotionBinding | None: ...
    def prepare_run(self, job_id: str, binding_version: int, lease_token: str, run_id: str, version: int,
                    marker: str, snapshot: dict[str, Any], digest: str) -> NotionRunMirror | None: ...
    def mark_run_create_intent(self, job_id: str, binding_version: int, lease_token: str, run_id: str,
                               version: int, digest: str) -> bool: ...
    def save_run_page(self, job_id: str, binding_version: int, lease_token: str, run_id: str, page: RemotePage) -> bool: ...
    def acknowledge_run(self, job_id: str, binding_version: int, lease_token: str, run_id: str, version: int,
                        digest: str, page: RemotePage, created_at: str) -> bool: ...
    def fail_run(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *, state: str, category: str,
                 create_state: str | None = None, action: str | None = None) -> None: ...
    def fail_sync(self, job_id: str, binding_version: int, lease_token: str, *, category: str, action: str | None = None) -> None: ...
    def finish_sync_batch(self, job_id: str, binding_version: int, lease_token: str, *, has_more: bool) -> str | None: ...


class NotionTransport(Protocol):
    """Provider operations used only from the explicit integration job lane."""

    def assert_job_active(self) -> None: ...
    def find_collections(self, parent_page_id: str, title: str, marker: str) -> list[RemoteCollection]: ...
    def create_collection(self, parent_page_id: str, title: str, marker: str) -> RemoteCollection: ...
    def find_run_pages(self, data_source_id: str, marker: str) -> list[RemotePage]: ...
    def create_run_page(self, data_source_id: str, values: dict[str, Any]) -> RemotePage: ...
    def get_run_page(self, page_id: str) -> RemotePage: ...
    def update_run_page(self, page_id: str, values: dict[str, Any]) -> RemotePage: ...
