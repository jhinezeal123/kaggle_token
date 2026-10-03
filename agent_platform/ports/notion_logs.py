"""Narrow contracts for durable, redacted run-log delta mirroring into Notion.

One durable row per `(binding_version, run_id)` owns the mapped run page, the
collapsed logs toggle, the acknowledged local sequence, and at most one pinned
redacted batch. The transport contract only exposes the block operations this
feature actually issues; it never returns a raw provider body.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from agent_platform.ports.workbench import LogCursor


PENDING_PHASES = ("PREPARED", "SEND_INTENT", "UNCERTAIN")

# One automatic delta-queue pass returns at most this many candidates and creates
# at most this many idempotent job intents. The bound is part of the contract; it
# is not a claim about rows examined, which is an indexed read over the current
# revision's mapped runs (see docs/NOTION_LOG_QUEUE.md). It is never a scan of a
# workspace's log history: each run's delta is one indexed MAX(sequence).
MAX_DELTA_CANDIDATES = 10


def notion_len(text: str) -> int:
    """Length in UTF-16 code units, which is what one Notion rich-text item counts."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def notion_slices(text: str, limit: int) -> list[str]:
    """Split text on the code-unit limit; a code point is never separated."""
    chunks, current, size = [], [], 0
    for char in text:
        weight = 2 if ord(char) > 0xFFFF else 1
        if current and size + weight > limit:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(char)
        size += weight
    if current:
        chunks.append("".join(current))
    return chunks


def log_toggle_marker(workspace_id: str, run_id: str, binding_version: int) -> str:
    """Stable marker that identifies this run's logs toggle for one binding revision."""
    return f"ailab:logs:{workspace_id}:{run_id}:v{binding_version}"


def log_part_caption(marker: str, part_index: int, part_count: int) -> str:
    """Batch marker plus this part's index and count; the only part identity used."""
    return f"{marker} | part {part_index + 1}/{part_count}"


@dataclass(frozen=True, slots=True)
class DeltaQueueResult:
    """Typed outcome of one bounded automatic delta-queue pass.

    `candidates` are the runs the bounded query selected, `queued` are the ones
    this pass created a durable job for, and `coalesced` are the ones whose
    pending or running job was reused instead of duplicated. Every tuple holds
    at most `MAX_DELTA_CANDIDATES` run ids in query order.
    """

    candidates: tuple[str, ...] = ()
    queued: tuple[str, ...] = ()
    coalesced: tuple[str, ...] = ()

    @property
    def queued_count(self) -> int:
        return len(self.queued)

    @property
    def coalesced_count(self) -> int:
        return len(self.coalesced)


@dataclass(frozen=True, slots=True)
class NotionLogBinding:
    """The subset of the workspace Notion binding the log sync must verify."""

    enabled: bool
    version: int
    collection_state: str
    data_source_id: str | None


@dataclass(frozen=True, slots=True)
class NotionLogSync:
    """Durable log-mirror state for one run under one binding revision."""

    run_id: str
    binding_version: int
    remote_page_id: str | None
    run_page_marker: str | None
    toggle_block_id: str | None
    toggle_marker: str
    toggle_phase: str
    acknowledged_through: int
    pending_first_sequence: int | None
    pending_last_sequence: int | None
    pending_sha256: str | None
    pending_marker: str | None
    pending_payload: dict[str, Any] | None
    pending_phase: str | None
    recovery_reason: str | None
    state: str
    error_category: str | None
    required_action: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class RemoteRunPageRef:
    """A mapped run page verified by identity, not by a cached handle."""

    page_id: str
    url: str
    data_source_id: str | None
    platform_values: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RemoteBlock:
    block_id: str
    block_type: str
    text: str
    caption: str
    language: str | None
    has_children: bool
    in_trash: bool
    parent_type: str | None
    parent_id: str | None


@dataclass(frozen=True, slots=True)
class RemoteBlockPage:
    items: tuple[RemoteBlock, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class RemoteLogPart:
    """One code block appended under the run's logs toggle."""

    part_index: int
    part_count: int
    language: str
    text: str


class RunLogReader(Protocol):
    """The bounded local log reads the log mirror needs; it never rewrites them."""

    def logs(self, run_id: str, after: int = 0, limit: int = 500) -> dict[str, Any]: ...
    def log_cursor(self, run_id: str) -> LogCursor: ...


class NotionLogStore(Protocol):
    """Persistence operations for one workspace's log mirror; no I/O of its own."""

    def binding(self) -> NotionLogBinding: ...
    def get(self, run_id: str) -> NotionLogSync | None: ...
    def local_log_bounds(self, run_id: str) -> tuple[int, int]: ...
    def ready_delta_run_ids(self, *, limit: int = MAX_DELTA_CANDIDATES) -> tuple[str, ...]: ...
    def queue_changed_logs(self, *, limit: int = MAX_DELTA_CANDIDATES) -> DeltaQueueResult: ...
    def queue_sync(self, *, run_id: str) -> tuple[NotionLogSync, str | None]: ...
    def owns_active_claim(self, job_id: str, lease_token: str) -> bool: ...
    def renew_claim(self, job_id: str, lease_token: str, kind: str) -> bool: ...
    def attempt_fence(self, binding_version: int, run_id: str, job_id: str, lease_token: str) -> bool: ...
    def begin(self, job_id: str, binding_version: int, lease_token: str,
              run_id: str) -> tuple[NotionLogBinding, NotionLogSync] | None: ...
    def mark_toggle_intent(self, job_id: str, binding_version: int, lease_token: str, run_id: str) -> bool: ...
    def reset_toggle_intent(self, job_id: str, binding_version: int, lease_token: str, run_id: str) -> bool: ...
    def save_toggle(self, job_id: str, binding_version: int, lease_token: str, run_id: str,
                    toggle_block_id: str) -> bool: ...
    def pin_batch(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *, first_sequence: int,
                  last_sequence: int, digest: str, marker: str, payload: dict[str, Any]) -> bool: ...
    def mark_send_intent(self, job_id: str, binding_version: int, lease_token: str, run_id: str, digest: str) -> bool: ...
    def reset_send_intent(self, job_id: str, binding_version: int, lease_token: str, run_id: str, digest: str) -> bool: ...
    def mark_uncertain(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *,
                       phase: str, category: str) -> bool: ...
    def acknowledge(self, job_id: str, binding_version: int, lease_token: str, run_id: str, digest: str) -> bool: ...
    def fail(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *, state: str, category: str,
             action: str | None = None, toggle_phase: str | None = None, pending_phase: str | None = None) -> bool: ...
    def defer(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *, category: str) -> bool: ...
    def finish(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *,
               has_more: bool) -> str | None | bool: ...
    def confirm_absent(self, run_id: str, reason: str) -> tuple[NotionLogSync, str | None]: ...


class NotionLogTransport(Protocol):
    """Provider operations used only from the explicit integration job lane."""

    def assert_job_active(self) -> None: ...
    def get_page_ref(self, page_id: str) -> RemoteRunPageRef: ...
    def get_block(self, block_id: str) -> RemoteBlock: ...
    def list_child_blocks(self, block_id: str) -> RemoteBlockPage: ...
    def create_logs_toggle(self, parent_block_id: str, marker: str) -> RemoteBlock: ...
    def append_log_parts(self, parent_block_id: str, marker: str,
                         parts: list[RemoteLogPart]) -> tuple[RemoteBlock, ...]: ...
