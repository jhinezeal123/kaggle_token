"""Durable, redacted run-log deltas appended under one collapsed Notion toggle.

Local `run_logs` rows stay the raw, authoritative source and are never rewritten
or cleared. This service reads only the delta after the acknowledged local
sequence, redacts the whole selected batch before anything is hashed or sent,
pins that redacted batch durably, and only then speaks to Notion. Every external
write is preceded by a persisted intent and followed by a readback of the exact
direct block IDs; an ambiguous outcome is never retried blindly, because absence
from a bounded read is not proof that a write did not happen.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from agent_platform.application.notion_mirror import JobDisposition
# The credential gate already used by the Markdown report is reused unchanged:
# the same fail-closed detector decides whether a value may leave this machine.
from agent_platform.application.research_service import (
    _CREDENTIAL_URL, _SECRET_TEXT, _SENSITIVE_URL_PARAMETER, _has_sensitive_field,
)
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.notion import NotionTransportError
from agent_platform.ports.notion_logs import (
    MAX_DELTA_CANDIDATES, PENDING_PHASES, DeltaQueueResult, NotionLogStore, NotionLogTransport,
    RemoteLogPart, RunLogReader, log_part_caption, log_toggle_marker, notion_len, notion_slices,
)


MAX_BATCH_RECORDS = 50
MAX_BATCH_CHARS = 16_000
MAX_PARTS = 8
PART_CHAR_LIMIT = 2_000
MAX_LOG_CALLS = 16
LOG_LANGUAGE = "plain text"
_REDACTED = "[redacted]"
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----.*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----|\Z)", re.S,
)
_COOKIE_HEADER = re.compile(r"(?i)\b(?:set-)?cookie\s*:\s*[^\r\n]+")
# An auth scheme with a plausible credential after it. The credential class stays
# inside token characters so a scheme keyword at the end of a line can never
# "redact" the next line's row prefix instead of the value it was hiding.
_AUTH_SCHEME = re.compile(r"(?i)\b(?:bearer|basic|api[-_]?key|apikey|token)\s+[A-Za-z0-9._~+/=-]{8,}")
# A credential whose scheme keyword ends one stored record and whose value starts
# the next one. The batch keeps a `[sequence] LEVEL` prefix on every record, which
# the rule above deliberately cannot cross, so this rule crosses it explicitly:
# this is the split-boundary case that redacting the whole batch (rather than one
# row or one part at a time) exists to catch.
_SPLIT_AUTH = re.compile(
    r"(?i)\b(?:authorization|bearer|basic|api[-_]?key|apikey|token|password|secret)\b\s*:?[ \t]*\n"
    r"(?:\[\d+\] [A-Z]+ )?[A-Za-z0-9._~+/=-]{16,}"
)
# Quoted or bare `key = value` / `"key": "value"` pairs, JSON included. The whole
# pair is replaced, so the residual gate finds no key name left to match.
_SECRET_PAIR = re.compile(
    r"(?i)(?:\"|')?(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|"
    r"credential|credentials|authorization|auth[_-]?header|auth[_-]?cookie|cookie|cookies|client[_-]?secret)"
    r"(?:\"|')?\s*[:=]\s*(?:\"|')?[^\s,;&\"'}]+"
)
_GAP_WARNING = ("GAP: local log sequences {first}..{last} are no longer retained. "
                "Earlier output is not claimed complete.")
_GAP_RESERVE = len(_GAP_WARNING.format(first=10 ** 12, last=10 ** 12)) + 8

# ---- batch-boundary redaction safety ----------------------------------------
# Redaction runs over one selected batch. A credential whose introducer is inside
# this batch and whose value continues in the *next* one would leave an unlabelled
# remainder behind, and no later batch can recognize a label it never saw. These
# rules therefore run before any redaction, hash, pin or request: the batch parks
# instead of exporting a fragment, and no acknowledged position moves. They are
# deliberately narrow (a labelled header, a dangling introducer, or a value that
# continues into the bounded lookahead) rather than a universal secret detector.
_BOUNDARY_LOOKAHEAD = 3
_PEM_LABEL = re.compile(r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----")
_PEM_END = re.compile(r"(?i)-----END [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----")
# A private-key header whose label itself may be cut at the end of the last record.
_PEM_LABEL_TAIL = re.compile(r"(?is)-{5}([A-Z0-9 ]{4,40})$")
_PEM_LABELS = ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "BEGIN DSA PRIVATE KEY",
               "BEGIN EC PRIVATE KEY", "BEGIN OPENSSH PRIVATE KEY", "BEGIN ENCRYPTED PRIVATE KEY",
               "BEGIN PGP PRIVATE KEY BLOCK", "BEGIN SSH2 ENCRYPTED PRIVATE KEY")
# An assignment introducer with no value after it at the end of the last record.
_DANGLING_ASSIGNMENT = re.compile(
    r"(?i)(?:^|[\s\[(\"'-])(?:authorization|proxy[-_]?authorization|auth[-_]?header|(?:set-)?cookie|"
    r"api[-_]?key|apikey|access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|"
    r"credential|credentials|private[-_]?key)[\"']?\s*[:=][\s\"']*$"
)
# An auth scheme with no value after it at the end of the last record.
_DANGLING_SCHEME = re.compile(r"(?i)(?:^|[\s\[(\"'-])(?:bearer|basic)[\s\"']*$")
# A quoted key with no separator yet: the `:`/`=` and the value are in the next batch.
_DANGLING_QUOTED_KEY = re.compile(
    r"(?i)[\"'](?:authorization|proxy[-_]?authorization|auth[-_]?header|(?:set-)?cookie|api[-_]?key|apikey|"
    r"access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|credential|"
    r"credentials|private[-_]?key)[\"']\s*$"
)
# An introducer that does carry a value inside this batch, but whose value may still
# continue in the next stored record (`api_key=AKIA...` then `7EXAMPLE`).
_TAIL_INTRODUCER = re.compile(
    r"(?i)\b(?:authorization|proxy[-_]?authorization|auth[-_]?header|(?:set-)?cookie|api[-_]?key|apikey|"
    r"access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|credential|"
    r"credentials|private[-_]?key)[\"']?\s*[:=]|\b(?:bearer|basic)\s+\S"
)
# A bare, unlabelled credential body: what an unredacted continuation looks like.
_OPAQUE_VALUE = re.compile(r"^[\s\"']*(?:\[\d+\] [A-Z]+ )?[A-Za-z0-9+/=_.~-]{8,}[\s\"',;)]*$")

ACTION_MARKER_CHANGED = ("This run's stored logs marker no longer matches the current binding revision. "
                         "Re-map the run, then sync logs again.")
ACTION_PAGE_MISMATCH = ("The mapped page is not this run's page in the current binding. Re-map the run, "
                        "then sync logs again.")
ACTION_FORBIDDEN = ("The Notion connection cannot insert content on this page, or the workspace plan refuses it. "
                    "Grant insert-content capability, then sync logs again.")
ACTION_NOT_FOUND = ("The mapped run page or logs toggle is missing or no longer shared with this connection. "
                    "Inspect the collection and re-map the run, then sync logs again.")
ACTION_DUPLICATE_TOGGLE = ("More than one block on the run page carries this run's logs marker. Remove or archive "
                           "the duplicates, then sync logs again.")
ACTION_TOGGLE_TYPE = ("A block carrying this run's logs marker is not a usable toggle, or it was moved. Inspect the "
                      "run page, restore one toggle with that marker, then sync logs again.")
ACTION_SCAN_INCOMPLETE = ("The run page has more child blocks than this bounded read can verify, so nothing was "
                          "written. Archive old log blocks or start a new binding revision, then sync logs again.")
ACTION_TOGGLE_UNRESOLVED = ("A previous logs toggle create may or may not have reached Notion. Inspect the run page "
                            "for the recorded marker; if it is absent, run the explicit confirm-absent recovery.")
ACTION_TOGGLE_UNVERIFIED = ("Notion did not return the created logs toggle in a readable shape. Inspect the run page "
                            "for the marker before retrying.")
ACTION_APPEND_UNRESOLVED = ("A previous log append may or may not have reached Notion. Inspect the logs toggle for the "
                            "recorded batch marker; if it is absent, run the explicit confirm-absent recovery.")
ACTION_PARTIAL_BATCH = ("The logs toggle holds an incomplete or altered batch with this marker. Complete or remove "
                        "those blocks in Notion, then sync logs again.")
ACTION_REDACTION = ("The selected log records could not be proven free of credential material, so nothing was sent. "
                    "Remove the credential-shaped content from the run output, then sync logs again.")
ACTION_REDACTION_BOUNDARY = (
    "A credential-shaped fragment is split across the bounded batch boundary, so nothing was sent and no log "
    "position was acknowledged. Redaction covers one batch, so a value whose label is in one batch and whose "
    "remainder would open the next one cannot be recognized there. Remove or trim that content in the run output, "
    "then sync logs again.")
ACTION_RECORD_TOO_LARGE = ("A retained log record exceeds the bounded batch size, so nothing was sent. Inspect the "
                           "stored log rows for this run, then sync logs again.")
ACTION_PAYLOAD_REJECTED = ("Notion refused the log batch payload or block shape. Check the connection capabilities and "
                           "workspace block limits, then sync logs again.")
ACTION_BATCH_UNPINNED = ("The stored state for this run's log batch is missing or unreadable, so nothing was sent and "
                         "the acknowledged position was kept. Inspect the run's log-sync row before syncing again.")
ACTION_ACK_REFUSED = ("The log batch was verified in Notion but the local acknowledgement was refused, so the "
                      "acknowledged position did not move. Sync logs again to reconcile it.")
ACTION_SETTLE_REFUSED = ("The log attempt could not be settled while a batch is still unresolved. Sync logs again or "
                         "run the explicit confirm-absent recovery.")
ACTION_SCAN_INCOMPLETE_RECONCILE = ("The logs toggle holds more blocks than this bounded read can cover, so a stored "
                                    "batch could not be reconciled. Archive old log blocks or start a new binding "
                                    "revision, then run the explicit confirm-absent recovery.")
ACTION_INTERNAL = "Inspect coordinator health, then sync logs again."


class LogRedactionError(RuntimeError):
    """The selected batch could not be proven free of credential material."""


class LogBoundaryUnsafe(LogRedactionError):
    """A credential may continue past the end of the selected batch."""


class LogBatchError(RuntimeError):
    """The selected batch cannot be represented inside the documented API bounds."""


class LogCallBudgetExceeded(RuntimeError):
    """This attempt reached its bounded number of provider calls."""


def _credential_url(raw):
    """Keep an ordinary URL readable; replace one that carries credentials."""
    parsed = urlsplit(raw)
    if parsed.username or parsed.password:
        return _REDACTED
    if any(re.sub(r"[^a-z0-9]", "", name.casefold()) in _SENSITIVE_URL_PARAMETER
           for name, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        return _REDACTED
    return raw


def redact_log_text(text):
    """Redact credential material from one selected batch; fail closed on residue.

    The caller passes the *whole* selected batch, so a secret that straddles two
    stored rows or two code blocks is still matched and removed before any
    partition, hash or request. Nothing about the input is returned on failure.
    """
    if not isinstance(text, str) or not text:
        raise LogRedactionError("empty log batch")
    safe = _PEM_BLOCK.sub(_REDACTED, text)
    safe = _COOKIE_HEADER.sub(_REDACTED, safe)
    safe = _AUTH_SCHEME.sub(_REDACTED, safe)
    safe = _SPLIT_AUTH.sub(_REDACTED, safe)
    safe = _SECRET_PAIR.sub(_REDACTED, safe)
    safe = _SECRET_TEXT.sub(_REDACTED, safe)
    safe = _CREDENTIAL_URL.sub(lambda match: _credential_url(match.group(0)), safe)
    if _has_sensitive_field(safe):
        raise LogRedactionError("residual credential pattern")
    return safe


def _notion_len(text):
    """Characters as Notion counts them: a non-BMP code point is not one unit."""
    return notion_len(text)


def _hard_chunks(text, limit):
    """Split one long line on the code-unit limit; the same rule the transport uses."""
    return notion_slices(text, limit)


def _partition(stream):
    """Split a bounded stream into at most MAX_PARTS code blocks of PART_CHAR_LIMIT."""
    parts, current, size = [], [], 0

    def flush():
        nonlocal current, size
        if current:
            parts.append("\n".join(current))
            current, size = [], 0

    for line in stream.split("\n"):
        for chunk in _hard_chunks(line, PART_CHAR_LIMIT):
            piece = _notion_len(chunk)
            if current and size + 1 + piece > PART_CHAR_LIMIT:
                flush()
            current.append(chunk)
            size += piece + (1 if len(current) > 1 else 0)
    flush()
    if len(parts) > MAX_PARTS:
        # Line-preferred packing can waste space on long lines; the hard split
        # always yields ceil(total / PART_CHAR_LIMIT) parts inside the batch bound.
        parts = _hard_chunks(stream, PART_CHAR_LIMIT)
    if not parts or len(parts) > MAX_PARTS:
        raise LogBatchError("batch exceeds the bounded part count")
    return parts


def _digest(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class LogFenceLost(RuntimeError):
    """The binding, the claim or the page mapping changed while this attempt ran."""


@dataclass
class _Attempt:
    """Per-attempt call counter and the fence every external call must still pass."""

    job: Any
    store: Any
    run_id: str
    calls: int = 0

    def call(self, transport, method, *args):
        """Fence immediately before one provider call; a stale attempt stops calling."""
        self.ensure_room()
        if not self.store.attempt_fence(self.job.payload.get("binding_version"), self.run_id,
                                        self.job.id, self.job.lease_token):
            raise LogFenceLost()
        self.calls += 1
        transport.assert_job_active()
        return method(*args)

    def ensure_room(self):
        """Refuse *before* a durable intent is written when this attempt is out of budget.

        A refusal here must not leave behind a persisted send intent for a request
        that was never issued, so the check is separate from `call`.
        """
        if self.calls >= MAX_LOG_CALLS:
            raise LogCallBudgetExceeded()


class NotionLogService:
    """Owner-scoped log mirror for one workspace; nothing runs without a durable job."""

    def __init__(self, workspace_id: str, store: NotionLogStore, transport: NotionLogTransport,
                 logs: RunLogReader):
        self.workspace_id, self.store, self.transport, self.logs = workspace_id, store, transport, logs

    def status(self, run_id):
        """Project cached log-mirror state from SQLite only: no call, no write."""
        binding = self.store.binding()
        record = self.store.get(run_id)
        same = record is not None and record.binding_version == binding.version
        retained_from, retained_to = self.store.local_log_bounds(run_id)
        acknowledged = record.acknowledged_through if same else 0
        return {
            "run_id": run_id,
            "state": record.state if same and binding.enabled else "OFF",
            "enabled": binding.enabled,
            "binding_version": binding.version,
            "log_binding_version": record.binding_version if record else None,
            "page_id": record.remote_page_id if same else None,
            "toggle_marker": record.toggle_marker if same else None,
            "toggle_block_id": record.toggle_block_id if same else None,
            "toggle_phase": record.toggle_phase if same else None,
            "acknowledged_through": acknowledged,
            "pending": bool(same and record.pending_marker),
            "pending_first_sequence": record.pending_first_sequence if same else None,
            "pending_last_sequence": record.pending_last_sequence if same else None,
            "pending_phase": record.pending_phase if same else None,
            "retained_from": retained_from,
            "retained_to": retained_to,
            "local_newer": retained_to > acknowledged,
            "recovery_reason": record.recovery_reason if same else None,
            "error_category": record.error_category if same else None,
            "required_action": record.required_action if same else None,
            "updated_at": record.updated_at if same else None,
        }

    def request_sync(self, *, run_id):
        """Queue one durable log-sync job for a run that is already page-mapped."""
        _, job_id = self.store.queue_sync(run_id=run_id)
        return {**self.status(run_id), "job_id": job_id}

    def queue_changed_logs(self, *, limit=MAX_DELTA_CANDIDATES) -> DeltaQueueResult:
        """Queue the delta of every bounded run whose logs moved and are not acknowledged.

        This is the automatic producer a lane tick calls later. It only reads and
        queues: it never opens a job scope, never touches the transport, and never
        raises for a workspace whose Notion binding is missing, disabled, not
        READY or not page-mapped. Callers must therefore invoke it only for a
        workspace with a configured transport, and must rate-gate the tick.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_DELTA_CANDIDATES:
            raise ValueError(f"Delta queue limit must be an integer between 1 and {MAX_DELTA_CANDIDATES}")
        return self.store.queue_changed_logs(limit=limit)

    def confirm_absent(self, run_id, *, reason):
        """Explicit owner recovery for one ambiguous phase; never a blind retry.

        The caller must supply a bounded, single-line, non-sensitive reason that is
        recorded with the reset. This performs no provider call by itself, and a
        write that may still be in flight is refused rather than reset.
        """
        if self._invalid_reason(reason):
            raise ValueError("A bounded, single-line, non-sensitive recovery reason is required")
        _, job_id = self.store.confirm_absent(run_id, reason.strip())
        return {**self.status(run_id), "job_id": job_id}

    _REASON_PATTERNS = (_SECRET_TEXT, _CREDENTIAL_URL, _AUTH_SCHEME, _SPLIT_AUTH, _SECRET_PAIR,
                        _PEM_BLOCK, _COOKIE_HEADER)

    @classmethod
    def _invalid_reason(cls, reason):
        """Reject a raw reason that is unbounded, blank, multi-line or credential-shaped."""
        if not isinstance(reason, str) or not 0 < len(reason) <= 200 or not reason.strip():
            return True
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in reason):
            return True
        if _has_sensitive_field(reason):
            return True
        return any(pattern.search(reason) for pattern in cls._REASON_PATTERNS)

    def process_job(self, job):
        if job.kind != "notion.logs.sync":
            return JobDisposition(category="NOTION_UNKNOWN_JOB")
        run_id = job.payload.get("run_id")
        attempt = _Attempt(job, self.store, run_id if isinstance(run_id, str) else "")
        try:
            return self._sync(attempt)
        except LogFenceLost:
            # The binding, claim or page mapping moved under this attempt: nothing
            # further was called and no durable record was touched.
            return JobDisposition(category="NOTION_LOG_FENCE_LOST")
        except LogRedactionError:
            return self._park(attempt, "NOTION_LOGS_REDACTION_UNSAFE", ACTION_REDACTION)
        except LogBatchError:
            return self._park(attempt, "NOTION_LOGS_BATCH_TOO_LARGE", ACTION_RECORD_TOO_LARGE)
        except LogCallBudgetExceeded:
            return self._defer(attempt, "NOTION_LOG_CALL_BUDGET")
        except NotionTransportError as exc:
            return self._read_failure(attempt, exc)
        except Exception:
            return self._park(attempt, "NOTION_LOGS_INTERNAL", ACTION_INTERNAL)

    # ---- one bounded attempt -------------------------------------------------

    def _sync(self, attempt):
        job = attempt.job
        binding_version, run_id = job.payload.get("binding_version"), job.payload.get("run_id")
        if type(binding_version) is not int or binding_version < 1 or not isinstance(run_id, str) or not run_id:
            return JobDisposition(category="NOTION_LOG_JOB_INVALID")
        begun = self.store.begin(job.id, binding_version, job.lease_token, run_id)
        if begun is None:
            # Disabled binding, superseded revision, missing page mapping or a
            # claim this worker no longer owns: no call, no write, no ack.
            return JobDisposition()
        binding, sync = begun
        if sync.toggle_marker != log_toggle_marker(self.workspace_id, run_id, binding_version):
            return self._park(attempt, "NOTION_LOG_MARKER_CHANGED", ACTION_MARKER_CHANGED, sync=sync)
        pinned, parked = self._authoritative_batch(attempt, sync)
        if parked is not None:
            return parked
        sync = self.store.get(run_id)
        if sync is None:
            return JobDisposition()

        page = attempt.call(self.transport, self.transport.get_page_ref, sync.remote_page_id)
        if page.page_id != sync.remote_page_id or page.data_source_id != binding.data_source_id:
            return self._park(attempt, "NOTION_LOG_PAGE_MISMATCH", ACTION_PAGE_MISMATCH, sync=sync)
        values = page.platform_values if isinstance(page.platform_values, dict) else {}
        if (values.get("AI Lab Run ID") != run_id or sync.run_page_marker is None
                or values.get("AI Lab Create Marker") != sync.run_page_marker):
            return self._park(attempt, "NOTION_LOG_PAGE_IDENTITY_MISMATCH", ACTION_PAGE_MISMATCH, sync=sync)

        toggle_block_id, parked = self._ensure_toggle(attempt, sync)
        if toggle_block_id is None:
            return parked
        sync = self.store.get(run_id)

        if sync.pending_phase == "PREPARED":
            outcome, parked = self._append(attempt, sync, toggle_block_id)
        else:
            # A pending phase that is not PREPARED may already be applied, so this
            # attempt only reads: a complete verified set is the sole proof.
            outcome, _ = self._reconcile(attempt, sync)
            parked = None
        if parked is not None:
            return parked
        if outcome == "COMPLETE":
            return self._settle(attempt, sync)
        return self._park_outcome(attempt, self.store.get(run_id), outcome)

    def _authoritative_batch(self, attempt, sync):
        """Return `(pinned payload, parked disposition)`.

        A durable pending batch is authoritative: it is used exactly as pinned and
        is never rebuilt from the retained rows, so new output, a retention prune
        or a changed log generation can neither alter what is sent nor empty it.
        A new batch is only ever built when this run has no pending intent at all.
        """
        if sync.pending_phase is not None:
            pinned = self._pinned_batch(sync)
            if pinned is not None:
                return pinned, None
            return None, self._park(attempt, "NOTION_LOG_BATCH_UNPINNED", ACTION_BATCH_UNPINNED, sync=sync)
        job, run_id = attempt.job, sync.run_id
        delta = self.logs.logs(run_id, after=sync.acknowledged_through, limit=MAX_BATCH_RECORDS)
        generation = getattr(self.logs.log_cursor(run_id), "generation", None) or ""
        try:
            batch = self._build_batch(sync, delta, generation) if isinstance(delta, dict) else None
        except LogBoundaryUnsafe:
            # No redaction, hash, pin, cursor or request happened for this batch.
            return None, self._park(
                attempt, "NOTION_LOGS_REDACTION_UNSAFE", ACTION_REDACTION_BOUNDARY, sync=sync)
        if batch is None:
            # Nothing new to send: this attempt settles instead of pinning an empty batch.
            if self.store.finish(job.id, sync.binding_version, job.lease_token, run_id, has_more=False) is False:
                return None, self._park(attempt, "NOTION_LOG_SETTLE_REFUSED", ACTION_SETTLE_REFUSED, sync=sync)
            return None, JobDisposition()
        payload, marker, digest, first, last = batch
        try:
            pinned_ok = self.store.pin_batch(
                job.id, sync.binding_version, job.lease_token, run_id, first_sequence=first, last_sequence=last,
                digest=digest, marker=marker, payload=payload,
            )
        except ConflictError:
            pinned_ok = False
        refreshed = self.store.get(run_id)
        pinned = self._pinned_batch(refreshed) if pinned_ok and refreshed is not None else None
        if pinned is None:
            return None, self._park(attempt, "NOTION_LOG_BATCH_UNPINNED", ACTION_BATCH_UNPINNED, sync=refreshed)
        return pinned, None

    @staticmethod
    def _pinned_batch(sync):
        """Re-validate the pinned batch; None when it is missing, altered or unusable."""
        if sync is None:
            return None
        payload = sync.pending_payload
        if (sync.pending_phase not in PENDING_PHASES or not isinstance(payload, dict)
                or not isinstance(sync.pending_marker, str) or not isinstance(sync.pending_sha256, str)
                or payload.get("marker") != sync.pending_marker
                or payload.get("first_sequence") != sync.pending_first_sequence
                or payload.get("last_sequence") != sync.pending_last_sequence
                or _digest(payload) != sync.pending_sha256):
            return None
        parts = payload.get("parts")
        if not isinstance(parts, list) or not 0 < len(parts) <= MAX_PARTS:
            return None
        for index, part in enumerate(parts):
            if (not isinstance(part, dict) or part.get("part_index") != index
                    or part.get("part_count") != len(parts) or part.get("language") != LOG_LANGUAGE
                    or not isinstance(part.get("text"), str) or not part["text"]
                    or _notion_len(part["text"]) > PART_CHAR_LIMIT):
                return None
        return payload

    def _settle(self, attempt, sync):
        """Acknowledge one verified batch, then decide the continuation on fresh local state.

        The acknowledgement is read back before anything is finished; a refused
        acknowledgement can neither settle the row nor queue a continuation.
        """
        job = attempt.job
        if not self.store.acknowledge(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                      sync.pending_sha256):
            return self._park(attempt, "NOTION_LOG_ACK_REFUSED", ACTION_ACK_REFUSED,
                              sync=self.store.get(sync.run_id), pending_phase="UNCERTAIN")
        probe = self.logs.logs(sync.run_id, after=sync.pending_last_sequence or 0, limit=1)
        more = bool(isinstance(probe, dict) and probe.get("items"))
        if self.store.finish(job.id, sync.binding_version, job.lease_token, sync.run_id, has_more=more) is False:
            return JobDisposition(category="NOTION_LOG_SETTLE_REFUSED")
        return JobDisposition()

    def _append(self, attempt, sync, toggle_block_id):
        """Persist intent, append one batch, then verify the exact direct IDs.

        Returns `(outcome, parked)`; a non-None `parked` disposition is already
        recorded and must be returned unchanged.
        """
        job = attempt.job
        attempt.ensure_room()
        if not self._renew(attempt, sync):
            return "STOP", JobDisposition()
        if not self.store.mark_send_intent(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                           sync.pending_sha256):
            return "STOP", JobDisposition()
        parts = [RemoteLogPart(part["part_index"], part["part_count"], part["language"], part["text"])
                 for part in sync.pending_payload["parts"]]
        try:
            created = attempt.call(self.transport, self.transport.append_log_parts,
                                   toggle_block_id, sync.pending_marker, parts)
        except NotionTransportError as exc:
            if not exc.outcome_unknown:
                self.store.reset_send_intent(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                             sync.pending_sha256)
                return "STOP", self._reject(attempt, sync, exc)
            # The append may have been applied; only a positive readback can Ack.
            self.store.mark_uncertain(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                      phase="batch", category=exc.category)
            refreshed = self.store.get(sync.run_id)
            if refreshed is not None:
                outcome, _ = self._reconcile(attempt, refreshed)
                if outcome == "COMPLETE":
                    return "STOP", self._settle(attempt, refreshed)
                return "STOP", self._park_outcome(attempt, refreshed, outcome)
            return "STOP", self._park_outcome(attempt, self.store.get(sync.run_id), "ABSENT")
        observed = self._readback(attempt, sync, created)
        if observed is None:
            return "UNREADABLE", None
        return self._verify_parts(sync, observed), None

    def _readback(self, attempt, sync, created):
        """Re-read each created block by its own ID; None when the set is unusable."""
        pinned = sync.pending_payload.get("parts") if isinstance(sync.pending_payload, dict) else None
        if not isinstance(pinned, list) or not pinned or not created or len(created) != len(pinned):
            return None
        observed = []
        for block in created:
            if not isinstance(block.block_id, str) or not block.block_id:
                return None
            observed.append(attempt.call(self.transport, self.transport.get_block, block.block_id))
        return observed

    def _reconcile(self, attempt, sync):
        """Look for the pinned batch by marker; only a complete verified set is proof.

        The child read is bounded, so a scan that stops early can prove neither
        presence, absence nor uniqueness: it fails closed instead of inferring
        anything from the part of the toggle it happened to see.
        """
        if sync.pending_marker is None or sync.toggle_block_id is None:
            return "ABSENT", []
        page = attempt.call(self.transport, self.transport.list_child_blocks, sync.toggle_block_id)
        prefix = f"{sync.pending_marker} | part "
        found = [block for block in page.items if block.caption.startswith(prefix)]
        if page.has_more:
            return "INCOMPLETE", found
        if not found:
            return "ABSENT", []
        outcome = self._verify_parts(sync, found)
        if outcome == "COMPLETE":
            return "COMPLETE", found
        return ("PARTIAL" if outcome == "MISSING" else "MISMATCH"), found

    def _verify_parts(self, sync, observed):
        """Match blocks to the pinned parts and re-derive the full payload hash."""
        pinned = sync.pending_payload if isinstance(sync.pending_payload, dict) else {}
        parts = pinned.get("parts")
        if (not isinstance(parts, list) or not parts or sync.pending_marker is None
                or not isinstance(sync.pending_sha256, str)):
            return "UNREADABLE"
        expected = {}
        for part in parts:
            if not isinstance(part, dict):
                return "UNREADABLE"
            expected[log_part_caption(sync.pending_marker, part["part_index"], part["part_count"])] = part
        if len(expected) != len(parts):
            return "UNREADABLE"
        rebuilt, seen = [], set()
        for block in observed:
            part = expected.get(block.caption)
            if part is None or block.caption in seen:
                return "MISMATCH"
            if (block.block_type != "code" or block.in_trash or block.language != part.get("language")
                    or block.text != part.get("text") or block.parent_id != sync.toggle_block_id):
                return "MISMATCH"
            seen.add(block.caption)
            rebuilt.append({
                "part_index": part["part_index"], "part_count": part["part_count"],
                "language": block.language, "text": block.text,
            })
        if len(seen) != len(parts):
            return "MISSING"
        rebuilt.sort(key=lambda item: item["part_index"])
        candidate = {**{key: value for key, value in pinned.items() if key != "parts"}, "parts": rebuilt}
        return "COMPLETE" if _digest(candidate) == sync.pending_sha256 else "MISMATCH"

    def _ensure_toggle(self, attempt, sync):
        """Return (toggle_block_id, None) or (None, parked disposition)."""
        if sync.toggle_phase == "READY" and sync.toggle_block_id:
            block = attempt.call(self.transport, self.transport.get_block, sync.toggle_block_id)
            if self._valid_toggle(block, sync):
                return sync.toggle_block_id, None
            category = ("NOTION_LOG_TOGGLE_MOVED" if block.parent_id != sync.remote_page_id
                        else "NOTION_LOG_TOGGLE_MISMATCH")
            return None, self._park(attempt, category, ACTION_TOGGLE_TYPE, sync=sync, toggle_phase="WAITING_USER")
        return self._resolve_toggle(attempt, sync)

    @staticmethod
    def _valid_toggle(block, sync):
        return (block.block_type == "toggle" and not block.in_trash
                and sync.toggle_marker in block.text and block.parent_id == sync.remote_page_id)

    def _resolve_toggle(self, attempt, sync):
        """Adopt or create the one toggle that carries this run's marker."""
        job = attempt.job
        page = attempt.call(self.transport, self.transport.list_child_blocks, sync.remote_page_id)
        marked = [block for block in page.items if sync.toggle_marker in block.text]
        toggles = [block for block in marked if block.block_type == "toggle" and not block.in_trash]
        if len(toggles) > 1:
            return None, self._park(attempt, "NOTION_LOG_DUPLICATE_TOGGLE", ACTION_DUPLICATE_TOGGLE, sync=sync,
                                    toggle_phase="WAITING_USER")
        if len(marked) != len(toggles) or any(block.parent_id != sync.remote_page_id for block in toggles):
            return None, self._park(attempt, "NOTION_LOG_TOGGLE_TYPE_MISMATCH", ACTION_TOGGLE_TYPE, sync=sync,
                                    toggle_phase="WAITING_USER")
        if page.has_more:
            # Uniqueness cannot be proven inside the bounded read, so nothing is written.
            return None, self._park(attempt, "NOTION_LOG_SCAN_INCOMPLETE", ACTION_SCAN_INCOMPLETE, sync=sync)
        if len(toggles) == 1:
            self.store.save_toggle(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                   toggles[0].block_id)
            return toggles[0].block_id, None
        if sync.toggle_phase == "UNCERTAIN":
            # A bounded read found no toggle; that is not proof the create failed.
            return None, self._park(attempt, "NOTION_LOG_TOGGLE_UNRESOLVED", ACTION_TOGGLE_UNRESOLVED, sync=sync)
        if not self.store.mark_toggle_intent(job.id, sync.binding_version, job.lease_token, sync.run_id):
            return None, JobDisposition()
        attempt.ensure_room()
        if not self._renew(attempt, sync):
            return None, JobDisposition()
        try:
            created = attempt.call(self.transport, self.transport.create_logs_toggle,
                                   sync.remote_page_id, sync.toggle_marker)
        except NotionTransportError as exc:
            if not exc.outcome_unknown:
                self.store.reset_toggle_intent(job.id, sync.binding_version, job.lease_token, sync.run_id)
                return None, self._reject(attempt, sync, exc)
            self.store.mark_uncertain(job.id, sync.binding_version, job.lease_token, sync.run_id,
                                      phase="toggle", category=exc.category)
            adopted = self._adopt_toggle(attempt, self.store.get(sync.run_id))
            if adopted is not None:
                return adopted, None
            # The create may have landed; only the explicit owner recovery may
            # reset this phase, and no second create is issued meanwhile.
            return None, self._park(attempt, "NOTION_LOG_TOGGLE_UNRESOLVED", ACTION_TOGGLE_UNRESOLVED,
                                    sync=self.store.get(sync.run_id), toggle_phase="UNCERTAIN")
        block = attempt.call(self.transport, self.transport.get_block, created.block_id)
        if not self._valid_toggle(block, sync):
            return None, self._park(attempt, "NOTION_LOG_TOGGLE_UNVERIFIED", ACTION_TOGGLE_UNVERIFIED, sync=sync,
                                    toggle_phase="UNCERTAIN")
        self.store.save_toggle(job.id, sync.binding_version, job.lease_token, sync.run_id, block.block_id)
        return block.block_id, None

    def _adopt_toggle(self, attempt, sync):
        """Positive proof for an ambiguous create: exactly one complete marker match."""
        if sync is None:
            return None
        try:
            page = attempt.call(self.transport, self.transport.list_child_blocks, sync.remote_page_id)
        except NotionTransportError:
            return None
        toggles = [block for block in page.items
                   if block.block_type == "toggle" and not block.in_trash
                   and sync.toggle_marker in block.text and block.parent_id == sync.remote_page_id]
        if page.has_more or len(toggles) != 1:
            return None
        self.store.save_toggle(attempt.job.id, sync.binding_version, attempt.job.lease_token, sync.run_id,
                              toggles[0].block_id)
        return toggles[0].block_id

    def _require_safe_batch_boundary(self, sync, stream, selected):
        """Fail closed when a credential may continue past the selected batch.

        Only the *end* of the selection can leak into unredacted territory: every
        earlier record is still followed by records this same redaction pass covers.
        The selection is always whole records, so the boundary is the last selected
        line against the first records after it.
        """
        for label in _PEM_LABEL.finditer(stream):
            if _PEM_END.search(stream, label.end()) is None:
                raise LogBoundaryUnsafe("an unpaired private-key header ends this batch")
        last_line = stream.rsplit("\n", 1)[-1]
        if (_DANGLING_ASSIGNMENT.search(last_line) or _DANGLING_SCHEME.search(last_line)
                or _DANGLING_QUOTED_KEY.search(last_line)):
            raise LogBoundaryUnsafe("a credential introducer ends this batch")
        cut = _PEM_LABEL_TAIL.search(last_line)
        if cut is not None:
            suffix = " ".join(cut.group(1).split()).upper()
            if len(suffix) >= 4 and any(label.startswith(suffix) for label in _PEM_LABELS):
                raise LogBoundaryUnsafe("a private-key header may be cut at this batch")
        if not _TAIL_INTRODUCER.search(last_line):
            return
        # One bounded local read: does the value continue in the next record?
        more = self.logs.logs(sync.run_id, after=selected[-1]["sequence"], limit=_BOUNDARY_LOOKAHEAD)
        for item in (more.get("items") or []) if isinstance(more, dict) else []:
            text = item.get("text") if isinstance(item, dict) else None
            if isinstance(text, str) and _OPAQUE_VALUE.match(text):
                raise LogBoundaryUnsafe("a credential value continues in the next batch")

    def _build_batch(self, sync, delta, generation):
        """Select, redact, partition and hash one bounded batch, or None when empty."""
        records = delta.get("items") if isinstance(delta, dict) else None
        if not isinstance(records, list) or not records:
            return None
        gap_from = gap_to = None
        if delta.get("gap"):
            gap_from = sync.acknowledged_through + 1
            gap_to = int(delta.get("retained_from") or 1) - 1
        budget = MAX_BATCH_CHARS - (_GAP_RESERVE if gap_from is not None else 0)
        selected, stream = [], ""
        for item in records[:MAX_BATCH_RECORDS]:
            text = item.get("text")
            if not isinstance(text, str):
                raise LogBatchError("log record text is missing")
            line = f"[{item['sequence']}] {item['level']} {text}"
            candidate = f"{stream}\n{line}" if stream else line
            if _notion_len(candidate) > budget:
                if not selected:
                    raise LogBatchError("single retained record exceeds the bounded batch size")
                break
            selected.append(item)
            stream = candidate
        # Before any redaction, hash, pin or request: a batch whose own tail may
        # continue in the next one is not provably safe to export.
        self._require_safe_batch_boundary(sync, stream, selected)
        safe = redact_log_text(stream)
        if gap_from is not None:
            safe = f"{_GAP_WARNING.format(first=gap_from, last=gap_to)}\n{safe}"
        parts = _partition(safe)
        first, last = selected[0]["sequence"], selected[-1]["sequence"]
        generation_digest = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:8]
        marker = f"{sync.toggle_marker}:{first}-{last}:{generation_digest}"
        payload = {
            "marker": marker,
            "first_sequence": first,
            "last_sequence": last,
            "generation": generation,
            "gap": {"from": gap_from, "to": gap_to} if gap_from is not None else None,
            "parts": [{"part_index": index, "part_count": len(parts), "language": LOG_LANGUAGE, "text": text}
                      for index, text in enumerate(parts)],
        }
        has_more = bool(delta.get("has_more")) or len(selected) < len(records)
        return payload, marker, _digest(payload), first, last

    # ---- bounded failure handling -------------------------------------------

    def _renew(self, attempt, sync):
        """Renew the live lease, then require that this worker still owns it."""
        if not self.store.renew_claim(attempt.job.id, attempt.job.lease_token, attempt.job.kind):
            return False
        return self.store.owns_active_claim(attempt.job.id, attempt.job.lease_token)

    def _record(self, attempt, sync):
        if sync is not None:
            return sync
        return self.store.get(attempt.job.payload.get("run_id") or "")

    def _park(self, attempt, category, action, *, sync=None, state="WAITING_USER", toggle_phase=None,
              pending_phase=None):
        record = self._record(attempt, sync)
        if record is not None:
            self.store.fail(attempt.job.id, record.binding_version, attempt.job.lease_token, record.run_id,
                            state=state, category=category, action=action, toggle_phase=toggle_phase,
                            pending_phase=pending_phase)
        return JobDisposition(category=category)

    _OUTCOME_PARKS = {
        "PARTIAL": ("NOTION_LOG_BATCH_PARTIAL", ACTION_PARTIAL_BATCH),
        "MISMATCH": ("NOTION_LOG_BATCH_MISMATCH", ACTION_PARTIAL_BATCH),
        "UNREADABLE": ("NOTION_LOG_BATCH_UNREADABLE", ACTION_TOGGLE_UNVERIFIED),
        "INCOMPLETE": ("NOTION_LOG_SCAN_INCOMPLETE", ACTION_SCAN_INCOMPLETE_RECONCILE),
    }

    def _park_outcome(self, attempt, sync, outcome):
        """Park one unresolved batch with the category that matches what was seen.

        Every one of these keeps the pending phase UNCERTAIN, so a later attempt
        may only read back and can never resend the batch blindly.
        """
        category, action = self._OUTCOME_PARKS.get(
            outcome, ("NOTION_LOG_BATCH_UNRESOLVED", ACTION_APPEND_UNRESOLVED))
        return self._park(attempt, category, action, sync=sync, pending_phase="UNCERTAIN")

    def _defer(self, attempt, category, *, retry_after_seconds=None, sync=None):
        record = self._record(attempt, sync)
        if record is not None:
            self.store.defer(attempt.job.id, record.binding_version, attempt.job.lease_token, record.run_id,
                             category=category)
        return JobDisposition(retry=True, retry_after_seconds=retry_after_seconds, category=category)

    def _reject(self, attempt, sync, exc):
        """Classify a definite provider rejection; the batch stays known-unsent."""
        if exc.category == "NOTION_FORBIDDEN":
            return self._park(attempt, exc.category, ACTION_FORBIDDEN, sync=sync)
        if exc.category == "NOTION_NOT_FOUND":
            return self._park(attempt, exc.category, ACTION_NOT_FOUND, sync=sync)
        if exc.category in {"NOTION_PAYLOAD_TOO_LARGE", "NOTION_BAD_REQUEST", "NOTION_BLOCKS_UNVERIFIED"}:
            return self._park(attempt, exc.category, ACTION_PAYLOAD_REJECTED, sync=sync)
        if exc.retryable:
            return self._defer(attempt, exc.category, retry_after_seconds=exc.retry_after_seconds, sync=sync)
        return self._park(attempt, exc.category, ACTION_INTERNAL, sync=sync, state="ERROR")

    def _read_failure(self, attempt, exc):
        """A read or verification failed; nothing is re-sent on an ambiguous write."""
        sync = self._record(attempt, None)
        if sync is not None and sync.pending_phase == "SEND_INTENT":
            # The append was dispatched and this readback failed, so the batch may
            # be applied: make the phase ambiguous and try one positive readback.
            self.store.mark_uncertain(attempt.job.id, sync.binding_version, attempt.job.lease_token, sync.run_id,
                                      phase="batch", category=exc.category)
            refreshed = self.store.get(sync.run_id)
            if refreshed is not None:
                try:
                    outcome, _ = self._reconcile(attempt, refreshed)
                except (NotionTransportError, LogCallBudgetExceeded):
                    outcome = "UNKNOWN"
                if outcome == "COMPLETE":
                    return self._settle(attempt, refreshed)
                return self._park(attempt, "NOTION_LOG_BATCH_UNRESOLVED", ACTION_APPEND_UNRESOLVED,
                                  sync=refreshed, pending_phase="UNCERTAIN")
        if exc.outcome_unknown:
            return self._park(attempt, exc.category, ACTION_APPEND_UNRESOLVED, sync=sync, pending_phase="UNCERTAIN")
        if exc.category in {"NOTION_FORBIDDEN", "NOTION_NOT_FOUND", "NOTION_PAYLOAD_TOO_LARGE",
                            "NOTION_BAD_REQUEST"}:
            return self._reject(attempt, sync, exc)
        if exc.retryable:
            return self._defer(attempt, exc.category, retry_after_seconds=exc.retry_after_seconds, sync=sync)
        return self._park(attempt, exc.category, ACTION_INTERNAL, sync=sync)
