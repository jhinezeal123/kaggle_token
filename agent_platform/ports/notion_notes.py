"""Narrow contracts for importing team-owned human notes from one mapped page.

This module is deliberately separate from the run-mirror and log-mirror ports: a
transport or store that only serves the bounded notes read must not have to grow
the mirror protocols, and existing fixtures must not be forced to implement a
notes method. The concrete HTTP adapter implements this read capability in
addition to its mirror duties; composition stays in the application bootstrap.

Nothing here performs I/O, imports a vendor SDK, or touches SQLite. The provider
`Notes` property is team-owned: the platform reads it and never writes it.
"""

from dataclasses import dataclass
import re
from typing import Any, Protocol
import uuid

NOTES_PROPERTY = "Notes"
# The same bound the platform's own note body uses, so an imported value is never
# presented as if it were unbounded local content.
MAX_NOTES_CHARS = 8_000
# Provider page and data-source handles are UUIDs. The released run mirror already
# gates every surfaced handle on this exact shape; the notes read reuses it so an
# arbitrary opaque or injected value can never reach a provider path or a cached
# projection.
UUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def canonical_uuid(value):
    """Canonical text of one well-formed UUID handle, or None when it is not one."""
    if not isinstance(value, str) or not UUID_PATTERN.fullmatch(value):
        return None
    return str(uuid.UUID(value))


# The provider documents that a page response can omit rich-text entries beyond
# 25 populated inline page/person mentions. That is a mention limit, not a length
# limit, and it is reached *at* 25, so 25 or more is never treated as complete.
MENTION_LIMIT = 25
HISTORY_DEFAULT_LIMIT = 20
HISTORY_MAX_LIMIT = 100
STORED_STATES = ("PENDING", "RUNNING", "IMPORTED", "STALE", "WAITING_USER", "ERROR")
REVISION_SOURCES = ("text", "empty", "diagnostic")


def history_limit(limit):
    """Accept only an integer history page bound inside the documented range."""
    if type(limit) is not int or not 1 <= limit <= HISTORY_MAX_LIMIT:
        raise ValueError(f"Notes history limit must be an integer between 1 and {HISTORY_MAX_LIMIT}")
    return limit


def history_after(after):
    if type(after) is not int or not 0 <= after <= 1_000_000_000:
        raise ValueError("Notes history cursor is invalid")
    return after


@dataclass(frozen=True, slots=True)
class NotesIdentity:
    """The pins the caller already validated locally for this exact run page.

    `data_source_id` is the collection membership, `run_id` and `marker` are the
    platform-owned page properties the outbound mirror wrote and acknowledged. A
    page that does not carry all three is not this run's page.
    """

    run_id: str
    marker: str
    data_source_id: str


@dataclass(frozen=True, slots=True)
class RemoteNotes:
    """One bounded read of a mapped page's team-owned notes property.

    `text` is the completely joined plain-text value as returned, before any
    redaction or platform cap; `provider_complete` is False when the provider
    itself says the value may be incomplete (mention limit reached, an explicit
    incomplete status, an unusable property shape). The service decides what may
    become an authoritative revision; this object never claims that by itself.
    """

    page_id: str
    parent_data_source_id: str
    present: bool
    property_type: str | None
    text: str
    mentions: int
    provider_complete: bool
    provider_incomplete_reason: str | None
    page_editor_id: str | None
    page_last_edited_time: str | None


# The provider serves comments one page at a time. The platform reads exactly one
# bounded page per refresh and never follows a cursor, so a partial view of a long
# discussion is always labelled as such instead of being fetched in full.
MAX_COMMENTS = 25
# One comment's joined rich text is bounded for the same reason the notes value is:
# an imported provider value is never presented as unbounded local content.
COMMENT_TEXT_CHARS = 2_000
COMMENTS_MALFORMED = "NOTION_NOTES_COMMENTS_MALFORMED"


@dataclass(frozen=True, slots=True)
class RemoteComment:
    """One provider comment projected onto the fields the platform surfaces.

    `created_by_id` is the provider's own opaque external user handle, recorded
    exactly as returned: the platform never maps it to, or guesses it as, a member
    identity or a display name, and the comment body is never platform-owned text.
    `truncated` is True when the provider body was longer than the per-comment bound,
    so a shortened body is never presented as the comment's whole text.
    """

    comment_id: str
    created_time: str
    last_edited_time: str | None
    created_by_id: str | None
    text: str
    edited: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class RemoteComments:
    """One bounded read of a mapped page's comments.

    `has_more` is True when the provider declared more comments than this single
    page returned, and `omitted` counts entries of that page the adapter could not
    read as a comment at all, so neither a longer discussion nor an unreadable entry
    can be presented as fully covered. `unavailable_reason` is set only when the
    comments could not be read at all: the page's notes import still proceeds, and
    the stored value says the discussion was unreadable rather than that it was empty.
    """

    comments: tuple[RemoteComment, ...] = ()
    has_more: bool = False
    unavailable_reason: str | None = None
    omitted: int = 0


@dataclass(frozen=True, slots=True)
class NotesObservation:
    """What the service asks the store to record, already safe to persist.

    The store computes the platform-side revision itself, inside the same
    transaction that compares it with the stored baseline, so the comparison can
    never be made against a value read outside the fence.
    """

    source: str
    digest: str
    text: str
    text_chars: int
    complete: bool
    truncated: bool
    mentions: int
    observed_at: str
    page_last_edited_time: str | None
    page_editor_id: str | None
    partial_reason: str | None = None
    required_action: str | None = None


@dataclass(frozen=True, slots=True)
class NotesState:
    binding_version: int
    run_id: str
    remote_page_id: str | None
    state: str
    current_revision: int | None
    current_digest: str | None
    current_complete: bool | None
    current_truncated: bool
    partial_revision: int | None
    baseline_revision: int | None
    baseline_platform_revision: str | None
    conflict: bool
    conflict_refs: dict[str, Any] | None
    observed_at: str | None
    page_last_edited_time: str | None
    page_editor_id: str | None
    job_id: str | None
    error_category: str | None
    required_action: str | None
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class NotesRevision:
    revision: int
    digest: str
    source: str
    complete: bool
    truncated: bool
    text: str
    text_chars: int
    mentions: int
    partial_reason: str | None
    observed_at: str
    page_last_edited_time: str | None
    page_editor_id: str | None
    platform_revision: str
    created_at: str


@dataclass(frozen=True, slots=True)
class NotesBinding:
    enabled: bool
    version: int
    collection_state: str
    data_source_id: str | None


@dataclass(frozen=True, slots=True)
class NotesAttempt:
    """The identity and cached state one fenced attempt is allowed to act on."""

    binding_version: int
    run_id: str
    remote_page_id: str
    identity: NotesIdentity
    state: NotesState


@dataclass(frozen=True, slots=True)
class SavedObservation:
    """The outcome of one fenced observation write."""

    outcome: str  # 'revision' | 'diagnostic' | 'unchanged'
    state: NotesState


class NotionNotesTransport(Protocol):
    """The provider reads this slice needs; no write capability is declared."""

    def assert_job_active(self) -> None: ...

    def get_run_notes(self, page_id: str, *, expected: NotesIdentity) -> RemoteNotes: ...


class NotionCommentsTransport(Protocol):
    """The one bounded comments read, declared apart from the notes port.

    A transport or fixture that only serves the notes read is never forced to grow
    a comments method, and a transport that does serve comments is read through this
    separate capability, so a comments failure is classified on its own instead of
    being folded into the notes read.
    """

    def get_run_comments(self, page_id: str, *, expected: NotesIdentity) -> RemoteComments: ...


class NotionNotesStore(Protocol):
    """Persistence operations for one workspace's imported human-notes state.

    Every transition that takes a `(job_id, binding_version, lease_token, run_id)`
    tuple is fenced on the same proof: the live lease belongs to a job of this
    durable kind whose own stored payload names exactly this binding revision and
    run, and the run's state row is unassigned or assigned to that same job. A
    caller cannot substitute arguments for the intent that was actually queued, and
    a claim of another job can neither begin nor advance this run's state.
    """

    def binding(self) -> NotesBinding: ...
    def state(self, run_id: str) -> NotesState | None: ...
    def revision(self, run_id: str, revision: int) -> NotesRevision | None: ...
    def history(self, run_id: str, *, after_revision: int = 0, limit: int = HISTORY_DEFAULT_LIMIT) -> list[NotesRevision]: ...
    def queue_refresh(self, run_id: str, *, actor_id: str | None = None) -> tuple[NotesState | None, str | None]: ...
    def owns_active_claim(self, job_id: str, lease_token: str) -> bool: ...
    def platform_revision(self, run_id: str) -> str:
        """Digest of the run's own bounded note text plus a cheap comment watermark.

        Comment *bodies* are deliberately out of scope so a polled cached read
        stays cheap: the marker uses the append-only comment count, insertion order
        and latest timestamp, which the released `comments(run_id, created_at)`
        index already serves. Comments have no edit or delete route; if one is ever
        added, this marker must be revisited in the same change.
        """
        ...
    def run_identity(self, run_id: str, binding_version: int) -> tuple[str, str] | None: ...
    def begin(self, job_id: str, binding_version: int, lease_token: str, run_id: str) -> NotesAttempt | None: ...
    def save_observation(self, job_id: str, binding_version: int, lease_token: str, run_id: str,
                         observation: NotesObservation) -> SavedObservation | None: ...
    def refuse(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *,
               category: str, action: str) -> bool: ...
    def fail(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *,
             category: str, action: str) -> bool: ...
    def defer(self, job_id: str, binding_version: int, lease_token: str, run_id: str, *,
              category: str) -> bool: ...
