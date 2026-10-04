"""Read-only import of the team-owned human notes of one mapped Notion page.

The provider `Notes` property belongs to the team, so this service only ever
reads it: it declares no write path to the provider at all. One bounded job read
is classified into either an observation the store may record or an explicit
refusal, and only a complete, safely redacted value of at most the platform's own
note bound may become the current accepted revision. A partial or truncated read
is recorded as a labelled bounded diagnostic revision and never replaces the last
complete revision, so a provider-side truncation can never look like a human
deletion.

Everything in this module is pure local logic: no filesystem, HTTP, SQL or vendor
import beyond the platform's own shared redaction helper.
"""

from datetime import datetime, timezone
import hashlib
import json

from agent_platform.application.notion_mirror import JobDisposition
from agent_platform.application.notion_logs import LogRedactionError, redact_log_text
from agent_platform.ports.notion import NotionTransportError
from agent_platform.ports.notion_notes import (
    HISTORY_DEFAULT_LIMIT, MAX_NOTES_CHARS, MENTION_LIMIT, NotesBinding, NotesObservation,
    RemoteComments, history_after, history_limit,
)


KIND = "notion.notes.sync"

# Static, sanitized actions. They carry no provider body, URL, token or trace and
# are the only recovery text a projection can show.
ACTION_PROPERTY_MISSING = "Add a rich-text Notes property to this run's Notion page, then refresh"
ACTION_PROPERTY_TYPE = "Set this run page's Notes property type to rich text in Notion, then refresh"
ACTION_PAGE_UNREADABLE = "This run's mapped Notion page is no longer readable; re-sync the run mirror first"
ACTION_IDENTITY = "The mapped page no longer carries this run's identity; re-sync the run mirror first"
ACTION_FORBIDDEN = "Grant the integration read access to this data source, then refresh"
ACTION_MENTION_LIMIT = ("This page response cannot return the Notes value in full; open the page in Notion "
                        "and shorten the value or remove inline mentions, then refresh")
ACTION_INCOMPLETE = "The provider reported an incomplete Notes read; refresh again later"
ACTION_MALFORMED = "The Notes property is not a readable rich-text value; fix it in Notion, then refresh"
ACTION_OVERSIZED = (f"The Notes value is longer than the platform's {MAX_NOTES_CHARS}-character bound, so it is kept "
                    "as a bounded excerpt; shorten it in Notion to import it as the accepted revision")
ACTION_UNSAFE = "The Notes value could not be safely redacted; edit it in Notion, then refresh"
ACTION_ACTOR_REVOKED = "The owner who requested this import no longer has permission; an owner can refresh again"
ACTION_ACTOR_MISSING = "This import carries no captured requester; an owner must refresh it again"
ACTION_RETRYABLE = "The provider read was interrupted; the coordinator retries this import automatically"
ACTION_INTERNAL = "Inspect coordinator health, then refresh this run's team notes"
ACTION_COMMENTS_FORBIDDEN = "Enable this connection's read comment capabilities in Notion, then refresh"
ACTION_COMMENTS_UNAVAILABLE = "The comments of this run's Notion page could not be read; refresh again later"
ACTION_COMMENTS_PARTIAL = ("The provider returned only part of this run page's discussion; open the page in "
                           "Notion to read the rest, then refresh")
ACTION_COMMENTS_OVERSIZED = (f"The imported notes and discussion together are longer than the platform's "
                             f"{MAX_NOTES_CHARS}-character snapshot bound, so the discussion is kept as a "
                             "bounded excerpt; shorten the notes or resolve some comments in Notion, then refresh")
COMMENTS_TITLE = "### Notion comments (unresolved, imported read-only"
COMMENTS_TRUNCATED = "NOTION_NOTES_COMMENTS_OVERSIZED"
# Reasons a discussion read is not a complete one, in the provider's own words: an
# unreadable discussion keeps the failure category, a partially returned one is the
# existing incomplete read.
COMMENTS_PARTIAL_REASON = "NOTION_NOTES_INCOMPLETE"
COMMENTS_PERMISSION = ("NOTION_FORBIDDEN", "NOTION_UNAUTHORIZED")
# Never dropped, even when the notes excerpt already fills the snapshot bound: the
# stored value always says that it holds only part of the discussion.
COMMENTS_MARKER = "\n[discussion truncated: the snapshot bound was reached]\n"

_REFUSALS = {
    "NOTION_NOTES_PROPERTY_MISSING": ACTION_PROPERTY_MISSING,
    "NOTION_NOTES_PROPERTY_TYPE": ACTION_PROPERTY_TYPE,
    "NOTION_NOTES_PAGE_UNREADABLE": ACTION_PAGE_UNREADABLE,
    "NOTION_NOTES_PAGE_IDENTITY": ACTION_IDENTITY,
    "NOTION_NOTES_MENTION_LIMIT": ACTION_MENTION_LIMIT,
    "NOTION_NOTES_INCOMPLETE": ACTION_INCOMPLETE,
    "NOTION_NOTES_MALFORMED": ACTION_MALFORMED,
    "NOTION_NOTES_UNSAFE": ACTION_UNSAFE,
    "NOTION_NOTES_ACTOR_REVOKED": ACTION_ACTOR_REVOKED,
    "NOTION_NOTES_ACTOR_MISSING": ACTION_ACTOR_MISSING,
}
_PARKED = ("NOTION_FORBIDDEN", "NOTION_UNAUTHORIZED", "NOTION_NOT_FOUND", "NOTION_NOTES_PAGE_UNREADABLE",
           "NOTION_NOTES_PAGE_IDENTITY")
# Failures of the attempt itself, not of one provider read: they keep the released
# classification instead of being reported as a comments problem.
_JOB_LEVEL = ("NOTION_JOB_SCOPE_REQUIRED", "NOTION_JOB_DEADLINE")
# Status fields any projection may carry. The stored digest is safe hash metadata;
# no token, raw provider body or foreign URL is reachable from this allowlist.
STATUS_FIELDS = (
    "run_id", "state", "enabled", "binding_version", "remote_page_id", "current_revision",
    "current_source", "current_complete", "current_truncated", "current_text", "current_chars",
    "partial_revision", "partial_reason", "partial_text", "observed_at", "page_last_edited_time",
    "page_editor_id", "notes_author", "platform_changed_since_observation", "conflict",
    "error_category", "required_action", "updated_at",
)
REVISION_FIELDS = (
    "run_id", "revision", "source", "complete", "truncated", "text", "text_chars", "mentions",
    "partial_reason", "observed_at", "page_last_edited_time", "page_editor_id", "platform_revision",
)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalize_notes(text):
    """Canonicalize line endings only; every other byte of the value is content."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def observation_digest(text, *, complete, truncated, mentions, source):
    """Stable digest of the *whole* normalized value plus its completeness.

    The digest covers the full value, not the stored excerpt, so a change that
    happens after the platform's display bound still produces a new digest instead
    of looking identical; completeness and truncation are part of it so a partial
    read of the same text is never mistaken for the complete accepted value.
    """
    return hashlib.sha256(_canonical({
        "text": text, "complete": bool(complete), "truncated": bool(truncated),
        "mentions": int(mentions), "source": source,
    }).encode("utf-8")).hexdigest()


def _comments_header(comments, shown, *, cut):
    """Header of the imported section, always stating its real coverage.

    `shown` is what the stored snapshot actually holds, never what the page returned:
    a bounded excerpt, an entry the adapter could not read and a longer discussion are
    each named here, so the section can never read as a complete discussion.
    """
    bits = [f"{shown} of {len(comments.comments)} shown"] if cut or shown != len(comments.comments) \
        else [f"first {shown}"]
    if comments.omitted:
        bits.append(f"{comments.omitted} entries omitted")
    if comments.has_more:
        bits.append("more available in Notion")
    return f"\n\n---\n{COMMENTS_TITLE}, {', '.join(bits)})\n"


def _comment_line(comment):
    """One attributed comment line; a body is redacted like any other provider text."""
    try:
        body = redact_log_text(comment.text)
    except LogRedactionError:
        body = "[withheld: this comment could not be safely redacted]"
    marks = []
    if comment.edited:
        marks.append(f"edited {comment.last_edited_time}")
    if comment.truncated:
        marks.append("body truncated")
    suffix = f" ({'; '.join(marks)})" if marks else ""
    return (f"- {comment.created_time} · user {comment.created_by_id or 'unknown'} · "
            f"{comment.comment_id}{suffix}: {body}\n")


def comments_section(comments, room):
    """One bounded section, the fact that it is bounded, and the unbound rendering.

    Returns `(text, cut, whole)`. The whole discussion is stored when it fits inside
    `room`; when it does not, the section keeps the notes bound, reports how many
    comments it really holds, keeps a truncation marker that is never dropped and
    returns `cut=True`, so a snapshot that lost content it had read can never pass as
    the accepted revision. `whole` is the same section without the bound, so the stored
    digest still covers content this snapshot could not hold. Only these are left out
    silently: nothing. A longer provider discussion, an unreadable entry and a body
    longer than the per-comment bound are each named in the section itself.
    """
    if comments is None:
        return "", False, ""
    if comments.unavailable_reason:
        text = (f"\n\n---\n{COMMENTS_TITLE}, unreadable)\n"
                f"Notion comments could not be read ({comments.unavailable_reason}); this is not a "
                "statement that there are none.\n")
        return text, False, text
    if not comments.comments and not comments.has_more and not comments.omitted:
        text = f"\n\n---\n{COMMENTS_TITLE})\nNo comments returned by Notion for this page.\n"
        return text, False, text
    lines = [_comment_line(comment) for comment in comments.comments]
    whole = _comments_header(comments, len(lines), cut=False) + "".join(lines)
    if len(whole) <= room and not any(comment.truncated for comment in comments.comments):
        return whole, False, whole
    kept, size = [], len(COMMENTS_MARKER)
    for line in lines:
        header = _comments_header(comments, len(kept) + 1, cut=True)
        if len(header) + size + len(line) > room:
            break
        kept.append(line)
        size += len(line)
    return _comments_header(comments, len(kept), cut=True) + "".join(kept) + COMMENTS_MARKER, True, whole


def plan(remote, *, comments=None, observed_at=None):
    """Classify one provider read into an observation or an explicit refusal.

    Returns `(observation, category, action)`: exactly one of the observation or
    the refusal pair is set. Nothing here writes or reads anything.

    A missing property, a non-rich-text property, an unreadable structure and a
    value that cannot be safely redacted are refusals: they record no revision at
    all, so a provider failure can never look like a human deletion. A value the
    provider itself may have truncated, or one longer than the platform's bound,
    is an observation that is explicitly *not* complete: it stays visible as a
    labelled bounded diagnostic and never becomes the accepted revision.

    `comments` is the same attempt's single bounded comments read, or None when the
    transport serves no comments at all. It shares the notes bound and the notes
    completeness flags: the discussion is appended to the same immutable snapshot, and
    any part of it that had to be left out makes the whole observation not complete,
    so a bounded excerpt is never mistaken for the accepted team value.
    """
    observed_at = observed_at or _now()
    if not remote.present:
        return None, "NOTION_NOTES_PROPERTY_MISSING", ACTION_PROPERTY_MISSING
    if remote.property_type != "rich_text":
        return None, "NOTION_NOTES_PROPERTY_TYPE", ACTION_PROPERTY_TYPE
    text = normalize_notes(remote.text)
    mentions = max(0, int(remote.mentions))
    reason = remote.provider_incomplete_reason
    if reason == "NOTION_NOTES_MALFORMED" or (not remote.provider_complete and not text and reason is None):
        return None, "NOTION_NOTES_MALFORMED", ACTION_MALFORMED
    if mentions >= MENTION_LIMIT:
        # The provider can omit rich-text entries at exactly the mention limit, so
        # the limit itself is never treated as a complete read.
        reason = reason or "NOTION_NOTES_MENTION_LIMIT"
    elif not remote.provider_complete:
        reason = reason or "NOTION_NOTES_INCOMPLETE"
    if text:
        try:
            safe = redact_log_text(text)
        except LogRedactionError:
            return None, "NOTION_NOTES_UNSAFE", ACTION_UNSAFE
    else:
        safe = ""
    notes_overflow = len(safe) > MAX_NOTES_CHARS
    truncated = notes_overflow
    stored = safe[:MAX_NOTES_CHARS]
    section, comments_cut, whole_section = comments_section(comments, MAX_NOTES_CHARS - len(stored))
    cut_by_section = False
    if len(stored) + len(section) > MAX_NOTES_CHARS:
        # The section's own coverage statement and truncation marker are never
        # dropped, not even when the notes excerpt already fills the bound: the notes
        # excerpt gives up exactly the space they need, and a notes value shortened
        # that way is itself reported instead of silently trimmed.
        cut_by_section = len(section) > MAX_NOTES_CHARS - len(stored)
        stored = stored[:max(0, MAX_NOTES_CHARS - len(section))]
        truncated = truncated or cut_by_section
    stored += section
    # A complete imported value needs both sides complete: the notes read itself, the
    # discussion read as the provider returned it (nothing longer held back, nothing
    # unreadable, no entry dropped) and every value this platform chose to cut. Only a
    # cut of the platform's own bounds is reported as an oversized value; a discussion
    # the provider only returned in part is the existing incomplete read.
    unreadable = comments is not None and comments.unavailable_reason is not None
    provider_partial = comments is not None and not unreadable and (
        comments.has_more or bool(comments.omitted))
    own_cut = cut_by_section or comments_cut
    truncated = notes_overflow or own_cut
    complete = reason is None and not truncated and not provider_partial and not unreadable
    if complete:
        source, partial_reason, required_action = ("text" if stored else "empty"), None, None
    else:
        source = "diagnostic"
        if unreadable:
            partial_reason = comments.unavailable_reason
            required_action = ACTION_COMMENTS_FORBIDDEN \
                if partial_reason in COMMENTS_PERMISSION else ACTION_COMMENTS_UNAVAILABLE
        elif notes_overflow:
            partial_reason, required_action = "NOTION_NOTES_OVERSIZED", ACTION_OVERSIZED
        elif own_cut:
            partial_reason, required_action = COMMENTS_TRUNCATED, ACTION_COMMENTS_OVERSIZED
        elif provider_partial:
            partial_reason, required_action = COMMENTS_PARTIAL_REASON, ACTION_COMMENTS_PARTIAL
        else:
            partial_reason = reason
            required_action = ACTION_MENTION_LIMIT if partial_reason == "NOTION_NOTES_MENTION_LIMIT" \
                else ACTION_INCOMPLETE
    return NotesObservation(
        source=source,
        digest=observation_digest(safe + whole_section, complete=complete, truncated=truncated,
                                  mentions=mentions, source=source),
        text=stored, text_chars=len(stored), complete=complete, truncated=truncated, mentions=mentions,
        observed_at=observed_at, page_last_edited_time=remote.page_last_edited_time,
        page_editor_id=remote.page_editor_id, partial_reason=partial_reason,
        required_action=required_action,
    ), None, None


class NotionNotesService:
    def __init__(self, workspace_id, store, transport, owner_probe=None):
        self.workspace_id, self.store, self.transport = workspace_id, store, transport
        # Optional read-only permission probe: `owner_probe(actor_id) -> bool`. When
        # it is present, the lane re-checks the captured requesting owner before any
        # provider I/O, so a role revoked while the import waited in the queue can
        # never spend the shared credential.
        self.owner_probe = owner_probe

    @staticmethod
    def _project(fields, value):
        return {field: value.get(field) if isinstance(value, dict) else getattr(value, field, None)
                for field in fields}

    def _state_fields(self, run_id):
        """The cached state of one run, with provider calls and writes excluded."""
        binding = self.store.binding()
        state = self.store.state(run_id)
        fields = {field: None for field in STATUS_FIELDS}
        # The page editor is not the notes author: the platform records no author
        # for a property value and never maps a provider user to a team identity.
        fields.update(run_id=run_id, enabled=binding.enabled, state="OFF", binding_version=binding.version,
                      notes_author="unknown")
        if state is None:
            return fields, None
        fields.update(
            binding_version=state.binding_version, remote_page_id=state.remote_page_id,
            current_revision=state.current_revision, current_complete=state.current_complete,
            current_truncated=state.current_truncated, partial_revision=state.partial_revision,
            observed_at=state.observed_at, page_last_edited_time=state.page_last_edited_time,
            page_editor_id=state.page_editor_id,
            error_category=state.error_category, required_action=state.required_action,
            updated_at=state.updated_at, conflict=state.conflict_refs if state.conflict else None,
        )
        if not binding.enabled or state.binding_version != binding.version:
            # An older binding revision is reported as OFF without exposing its handles.
            fields.update(state="OFF", remote_page_id=None, error_category=None, required_action=None)
            return fields, state
        fields["state"] = state.state
        current = self.store.revision(run_id, state.current_revision) if state.current_revision else None
        if current is not None:
            fields.update(current_source=current.source, current_text=current.text,
                          current_chars=current.text_chars, current_complete=current.complete,
                          current_truncated=current.truncated)
        partial = self.store.revision(run_id, state.partial_revision) if state.partial_revision else None
        if partial is not None and partial.revision != state.current_revision:
            fields.update(partial_text=partial.text, partial_reason=partial.partial_reason)
        baseline = state.baseline_platform_revision
        current_platform = self.store.platform_revision(run_id)
        fields["platform_changed_since_observation"] = bool(
            state.current_revision is not None and baseline is not None and current_platform != baseline)
        return fields, state

    def status(self, run_id):
        """Cached projection for one run: no provider call, no job, no write."""
        fields, _ = self._state_fields(run_id)
        return {field: fields.get(field) for field in STATUS_FIELDS}

    def history(self, run_id, *, after_revision=0, limit=HISTORY_DEFAULT_LIMIT):
        """Bounded cached revision history for one run, oldest revision first."""
        after = history_after(after_revision)
        bound = history_limit(limit)
        revisions = self.store.history(run_id, after_revision=after, limit=bound)
        return {
            "run_id": run_id,
            "after_revision": after,
            "limit": bound,
            "revisions": [{**self._project(REVISION_FIELDS, item), "run_id": run_id} for item in revisions],
        }

    def refresh(self, run_id, *, actor_id=None):
        """Owner-queued bounded import for exactly this run; a second click coalesces."""
        state, job_id = self.store.queue_refresh(run_id, actor_id=actor_id)
        return {**self.status(run_id), "job_id": job_id}

    def process_job(self, job):
        """One bounded, fenced read of one mapped page. Never an upstream write."""
        payload = job.payload if isinstance(job.payload, dict) else {}
        run_id, binding_version = payload.get("run_id"), payload.get("binding_version")
        if not isinstance(run_id, str) or not run_id or type(binding_version) is not int or binding_version < 1:
            return JobDisposition(category="NOTION_NOTES_PAYLOAD_INVALID")
        lease_token = job.lease_token
        attempt = self.store.begin(job.id, binding_version, lease_token, run_id)
        if attempt is None:
            # The claim, binding revision or page mapping already moved: no call, no write.
            return JobDisposition()
        actor_id = payload.get("actor_id")
        if self.owner_probe is not None:
            # A configured probe makes the captured requester mandatory: an import
            # whose job carries no usable actor is refused exactly like a revoked
            # one, before any transport call, so no uncaptured job can ever spend
            # the shared credential. `owner_probe=None` remains an explicit
            # pure-fixture contract with no production caller.
            if not isinstance(actor_id, str) or not actor_id:
                self.store.refuse(job.id, binding_version, lease_token, run_id,
                                  category="NOTION_NOTES_ACTOR_MISSING", action=ACTION_ACTOR_MISSING)
                return JobDisposition()
            if not self.owner_probe(actor_id):
                self.store.refuse(job.id, binding_version, lease_token, run_id,
                                  category="NOTION_NOTES_ACTOR_REVOKED", action=ACTION_ACTOR_REVOKED)
                return JobDisposition()
        try:
            self.transport.assert_job_active()
            remote = self.transport.get_run_notes(attempt.remote_page_id, expected=attempt.identity)
            self.transport.assert_job_active()
        except NotionTransportError as error:
            return self._failure(job, attempt, error)
        comments = None
        read_comments = getattr(self.transport, "get_run_comments", None)
        if callable(read_comments):
            # One bounded comments read per refresh, through the same lease and the
            # same deadline as the notes read it belongs to.
            try:
                comments = read_comments(attempt.remote_page_id, expected=attempt.identity)
            except NotionTransportError as error:
                if error.category in _JOB_LEVEL:
                    return self._failure(job, attempt, error)
                state = self.store.state(run_id)
                if state is not None and state.current_revision is not None:
                    # A last good snapshot exists: it is never replaced because the
                    # discussion alone could not be read.
                    return self._comments_failure(job, attempt, error)
                comments = RemoteComments(unavailable_reason=error.category or "NOTION_INTERNAL")
        if not self.store.owns_active_claim(job.id, lease_token):
            return JobDisposition()
        observation, category, action = plan(remote, comments=comments)
        if observation is None:
            self.store.refuse(job.id, binding_version, lease_token, run_id, category=category, action=action)
            return JobDisposition()
        self.store.save_observation(job.id, binding_version, lease_token, run_id, observation)
        return JobDisposition()

    def _failure(self, job, attempt, error):
        """Map one provider failure to a bounded state, never to a fake revision.

        Every transition goes through the store's own fence, so an expired or
        replaced lease, a changed binding revision or a moved page mapping leaves
        the durable state untouched even when the failure arrives late.
        """
        category = error.category or "NOTION_INTERNAL"
        fencing = (job.id, attempt.binding_version, job.lease_token, attempt.run_id)
        if category in _PARKED or category in _REFUSALS:
            action = _REFUSALS.get(category)
            if action is None:
                action = ACTION_FORBIDDEN if category in ("NOTION_FORBIDDEN", "NOTION_UNAUTHORIZED") \
                    else ACTION_PAGE_UNREADABLE
            self.store.refuse(*fencing, category=category, action=action)
            return JobDisposition()
        if error.retryable:
            self.store.defer(*fencing, category=category)
            return JobDisposition(retry=True, retry_after_seconds=error.retry_after_seconds,
                                  category=category)
        self.store.fail(*fencing, category=category, action=ACTION_INTERNAL)
        return JobDisposition(category=category)

    def _comments_failure(self, job, attempt, error):
        """Record an unreadable discussion without touching the last good snapshot.

        Only reached when a current revision already exists, so the stored notes stay
        exactly as accepted and the run's state carries the explicit reason instead.
        A retryable provider failure is deferred, everything else is parked with a
        bounded action: an unreadable discussion is never reported as an empty one and
        never costs the notes value that was already imported.
        """
        category = error.category or "NOTION_INTERNAL"
        fencing = (job.id, attempt.binding_version, job.lease_token, attempt.run_id)
        if error.retryable:
            self.store.defer(*fencing, category=category)
            return JobDisposition(retry=True, retry_after_seconds=error.retry_after_seconds,
                                  category=category)
        action = ACTION_COMMENTS_FORBIDDEN if category in ("NOTION_FORBIDDEN", "NOTION_UNAUTHORIZED") \
            else ACTION_COMMENTS_UNAVAILABLE
        self.store.refuse(*fencing, category=category, action=action)
        return JobDisposition()
