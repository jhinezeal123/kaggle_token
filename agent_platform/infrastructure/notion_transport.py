"""Small, lazy HTTP adapter for the Notion data-source and page endpoints."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import math
import threading
import time
from typing import Any
from urllib.parse import urlencode

from agent_platform.ports.notion import NotionTransportError, RemoteCollection, RemotePage
from agent_platform.ports.notion_logs import (
    RemoteBlock, RemoteBlockPage, RemoteLogPart, RemoteRunPageRef, log_part_caption, notion_len,
    notion_slices,
)
from agent_platform.ports.notion_notes import (
    COMMENT_TEXT_CHARS, COMMENTS_MALFORMED, MAX_COMMENTS, MENTION_LIMIT, NOTES_PROPERTY,
    NotesIdentity, RemoteComment, RemoteComments, RemoteNotes, canonical_uuid,
)


NOTION_VERSION = "2026-03-11"
MAX_RESPONSE_BYTES = 1_048_576
PARENT_CHILD_PAGE_SIZE = 100
MAX_PARENT_CHILD_PAGES = 3
MAX_COLLECTION_DETAIL_READS = 10
# Documented bounds for appending block children: at most 100 children per
# request, 2 000 characters per rich-text content item, 100 rich-text items per
# array, and 500 KB / 1 000 elements per request payload.
MAX_BLOCK_CHILD_PAGES = 2
MAX_CHILDREN_PER_REQUEST = 100
MAX_RICH_TEXT_CHARS = 2_000
MAX_RICH_TEXT_ITEMS = 100
MAX_PAYLOAD_BYTES = 500_000
PLATFORM_PROPERTIES = (
    "Name", "AI Lab Run ID", "AI Lab Create Marker", "State", "Notebook Type",
    "Idea", "Launcher", "Pins", "Measurements", "Data Scope", "ETA seconds",
)


class _AggregateDeadlineExpired(Exception):
    """Marks cancellation by the enclosing durable-job timeout scope."""


def _rich_text(items):
    return "".join(item.get("plain_text", item.get("text", {}).get("content", ""))
                   for item in items if isinstance(item, dict))


def _title(items):
    return _rich_text(items)


def _parent_page_id(parent):
    if not isinstance(parent, dict):
        return None
    return parent.get("page_id") or (parent.get("page", {}) or {}).get("id")


def _parent_identifier(parent):
    """Return the declared parent type and its direct ID for a block or page.

    The declared type decides which ID is returned: a data-source parent also
    carries the database ID, and reporting that instead would make a mapped run
    page look like it belongs to a different collection.
    """
    if not isinstance(parent, dict):
        return None, None
    kind = parent.get("type") if isinstance(parent.get("type"), str) else None
    declared = parent.get(kind) if kind else None
    if isinstance(declared, str) and declared:
        return kind, declared
    for key in ("data_source_id", "block_id", "page_id", "database_id"):
        value = parent.get(key)
        if isinstance(value, str) and value:
            return kind, value
    for key in ("page", "database", "data_source"):
        nested = parent.get(key)
        if isinstance(nested, dict) and isinstance(nested.get("id"), str) and nested["id"]:
            return kind, nested["id"]
    return kind, None


def _block(raw):
    """Normalize one block object; a malformed block is never silently accepted."""
    if not isinstance(raw, dict):
        raise NotionTransportError("NOTION_INVALID_RESPONSE")
    block_id, block_type = raw.get("id"), raw.get("type")
    if not isinstance(block_id, str) or not block_id or not isinstance(block_type, str) or not block_type:
        raise NotionTransportError("NOTION_INVALID_RESPONSE")
    payload = raw.get(block_type) if isinstance(raw.get(block_type), dict) else {}
    rich_text, caption = payload.get("rich_text"), payload.get("caption")
    language = payload.get("language")
    parent_type, parent_id = _parent_identifier(raw.get("parent"))
    return RemoteBlock(
        block_id=block_id, block_type=block_type,
        text=_rich_text(rich_text if isinstance(rich_text, list) else []),
        caption=_rich_text(caption if isinstance(caption, list) else []),
        language=language if isinstance(language, str) and language else None,
        has_children=raw.get("has_children") is True, in_trash=raw.get("in_trash") is True,
        parent_type=parent_type, parent_id=parent_id,
    )


def _page_values(page):
    properties = page.get("properties", {}) if isinstance(page, dict) else {}
    values = {}
    for key in PLATFORM_PROPERTIES:
        prop = properties.get(key) if isinstance(properties, dict) else None
        if not isinstance(prop, dict):
            values[key] = None if key == "ETA seconds" else ""
        elif key == "Name":
            values[key] = _title(prop.get("title", []))
        elif key == "ETA seconds":
            values[key] = (prop.get("number") if prop.get("number") is not None else None)
        else:
            values[key] = _rich_text(prop.get("rich_text", []))
    return values


# Rich-text item shapes this reader accounts for. Anything else is unusable even
# when it happens to carry a `plain_text` string, because an unaccounted shape can
# hide entries the provider omitted.
_KNOWN_RICH_TEXT_TYPES = frozenset({"text", "mention", "equation"})


def _notes_value(page):
    """Read one page's team-owned notes value without trusting its shape.

    Returns `(present, property_type, text, mentions, reason)`. A rich text array
    is joined in order from `plain_text` (with `text.content` as the documented
    fallback) and every mention item is counted: the provider can omit rich-text
    entries at the documented inline-mention limit, and over-counting only makes
    the caller more conservative.

    An explicit partial declaration is honoured wherever the response can carry
    one — a page-level or property-level `request_status.type == "incomplete"`, or
    a `has_more` flag on the value — so a value the provider itself marks as
    partial can never be accepted as the complete human text. A structure this
    reader cannot account for, including an unknown rich-text item type, is
    reported as unusable rather than silently flattened.
    """
    properties = page.get("properties") if isinstance(page, dict) else None
    prop = properties.get(NOTES_PROPERTY) if isinstance(properties, dict) else None
    if prop is None:
        return False, None, "", 0, None
    if not isinstance(prop, dict):
        return True, None, "", 0, "NOTION_NOTES_MALFORMED"
    declared = prop.get("type") if isinstance(prop.get("type"), str) else None
    if declared != "rich_text":
        return True, declared, "", 0, None
    items = prop.get("rich_text")
    if not isinstance(items, list):
        return True, "rich_text", "", 0, "NOTION_NOTES_MALFORMED"
    texts, mentions = [], 0
    for item in items:
        if not isinstance(item, dict):
            return True, "rich_text", "", mentions, "NOTION_NOTES_MALFORMED"
        declared_type = item.get("type")
        if declared_type is not None and declared_type not in _KNOWN_RICH_TEXT_TYPES:
            return True, "rich_text", "", mentions, "NOTION_NOTES_MALFORMED"
        if declared_type == "mention":
            mentions += 1
        plain = item.get("plain_text")
        if isinstance(plain, str):
            texts.append(plain)
            continue
        content = item.get("text")
        if isinstance(content, dict) and isinstance(content.get("content"), str):
            texts.append(content["content"])
            continue
        return True, "rich_text", "", mentions, "NOTION_NOTES_MALFORMED"
    value = "".join(texts)
    if prop.get("has_more") is True or _marked_incomplete(prop):
        return True, "rich_text", value, mentions, "NOTION_NOTES_INCOMPLETE"
    return True, "rich_text", value, mentions, None


def _marked_incomplete(container):
    """True when this container itself declares an incomplete read."""
    status = container.get("request_status") if isinstance(container, dict) else None
    return isinstance(status, dict) and status.get("type") == "incomplete"


def _comment_value(item, page_uuid):
    """One comment projected onto the surfaced fields, or None when it is not one.

    A comment is only this run's when it declares exactly the requested page as its
    parent and carries the provider's own identity and creation time; anything else
    is dropped inside the adapter, so no foreign or malformed discussion can reach
    the cached projection. The body is the joined plain text of the rich-text
    entries, never HTML, and is bounded per comment.
    """
    if not isinstance(item, dict):
        return None
    comment_id, parent = item.get("id"), item.get("parent")
    created = item.get("created_time")
    if not isinstance(comment_id, str) or not comment_id.strip():
        return None
    if not isinstance(created, str) or not created:
        return None
    if not isinstance(parent, dict) or canonical_uuid(parent.get("page_id")) != page_uuid:
        return None
    rich = item.get("rich_text")
    if rich is None:
        rich = []
    if not isinstance(rich, list):
        # An entry whose body is not a rich-text list is not a comment this adapter
        # can read: it is reported as omitted, never raised as an internal error.
        return None
    parts = [entry.get("plain_text") for entry in rich
             if isinstance(entry, dict) and isinstance(entry.get("plain_text"), str)]
    body = "".join(parts)
    edited_at = item.get("last_edited_time")
    edited_at = str(edited_at) if isinstance(edited_at, str) and edited_at else None
    author = item.get("created_by")
    return RemoteComment(
        comment_id=comment_id,
        created_time=str(created),
        last_edited_time=edited_at,
        created_by_id=str(author.get("id")) if isinstance(author, dict) and author.get("id") else None,
        text=body[:COMMENT_TEXT_CHARS],
        edited=bool(edited_at and edited_at != created),
        truncated=len(body) > COMMENT_TEXT_CHARS,
    )



class NotionHttpTransport:
    """No client, TLS context, or request is created until a background job calls a method."""

    def __init__(self, token: str = "", *, timeout_seconds: float = 3.0,
                 job_budget_seconds: float = 50.0, transport=None):
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._job_budget_seconds = job_budget_seconds
        self._transport = transport
        self._scope = threading.local()

    @contextmanager
    def job_scope(self, budget_seconds: float | None = None):
        """Share one monotonic deadline across every request in a durable job."""
        previous = getattr(self._scope, "deadline", None)
        budget = self._job_budget_seconds if budget_seconds is None else float(budget_seconds)
        if not math.isfinite(budget) or budget < 0:
            raise ValueError("Notion job budget must be a finite non-negative number")
        deadline = time.monotonic() + budget
        self._scope.deadline = min(previous, deadline) if previous is not None else deadline
        try:
            yield
        finally:
            if previous is None:
                del self._scope.deadline
            else:
                self._scope.deadline = previous

    def assert_job_active(self):
        deadline = getattr(self._scope, "deadline", None)
        if deadline is None:
            raise NotionTransportError("NOTION_JOB_SCOPE_REQUIRED")
        if deadline <= time.monotonic():
            raise NotionTransportError("NOTION_JOB_DEADLINE", retryable=True)

    @staticmethod
    def _read_only(method: str, path: str) -> bool:
        return method == "GET" or path.endswith("/query") or path == "/search"

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None):
        if not self._token:
            raise NotionTransportError("NOTION_TOKEN_MISSING")
        if getattr(self._scope, "deadline", None) is None:
            with self.job_scope():
                return self._request(method, path, body)
        import httpx

        headers = {
            "Authorization": "Bearer " + self._token,
            "Notion-Version": NOTION_VERSION,
            "Accept": "application/json",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        is_read = self._read_only(method, path)
        deadline = self._scope.deadline
        if deadline <= time.monotonic():
            raise NotionTransportError("NOTION_JOB_DEADLINE", retryable=True)
        dispatched = False

        async def send():
            nonlocal dispatched
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            timeout_scope = asyncio.timeout(remaining)
            try:
                async with timeout_scope:
                    async with httpx.AsyncClient(
                        timeout=self._timeout_seconds, transport=self._transport, trust_env=False,
                    ) as client:
                        if deadline <= time.monotonic():
                            return None
                        dispatched = True
                        async with client.stream(
                            method, "https://api.notion.com/v1" + path, json=body, headers=headers,
                        ) as response:
                            response_headers = {key.lower(): value for key, value in response.headers.items()}
                            if not response.is_success:
                                return response.status_code, response_headers, b""
                            content_length = response.headers.get("Content-Length")
                            if content_length and content_length.isdigit() and int(content_length) > MAX_RESPONSE_BYTES:
                                raise NotionTransportError(
                                    "NOTION_RESPONSE_TOO_LARGE",
                                    outcome_unknown=not is_read and method in {"POST", "PATCH"},
                                )
                            chunks = []
                            size = 0
                            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                                size += len(chunk)
                                if size > MAX_RESPONSE_BYTES:
                                    raise NotionTransportError(
                                        "NOTION_RESPONSE_TOO_LARGE",
                                        outcome_unknown=not is_read and method in {"POST", "PATCH"},
                                    )
                                chunks.append(chunk)
                            return response.status_code, response_headers, b"".join(chunks)
            except Exception as exc:
                if timeout_scope.expired():
                    raise _AggregateDeadlineExpired from exc
                raise

        try:
            result = asyncio.run(send())
            if result is None or time.monotonic() >= deadline:
                raise NotionTransportError(
                    "NOTION_JOB_DEADLINE", retryable=is_read,
                    outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
                )
            status, response_headers, content = result
        except NotionTransportError:
            raise
        except _AggregateDeadlineExpired as exc:
            raise NotionTransportError(
                "NOTION_JOB_DEADLINE", retryable=is_read,
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            ) from exc
        except TimeoutError as exc:
            expired = time.monotonic() >= deadline
            raise NotionTransportError(
                "NOTION_JOB_DEADLINE" if expired else "NOTION_TIMEOUT",
                retryable=is_read,
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            ) from exc
        except httpx.TimeoutException as exc:
            expired = time.monotonic() >= deadline
            raise NotionTransportError(
                "NOTION_JOB_DEADLINE" if expired else "NOTION_TIMEOUT", retryable=is_read,
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            ) from exc
        except httpx.RequestError as exc:
            raise NotionTransportError(
                "NOTION_UNAVAILABLE", retryable=is_read,
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            ) from exc
        if status < 200 or status >= 300:
            category = {
                400: "NOTION_BAD_REQUEST", 401: "NOTION_UNAUTHORIZED", 403: "NOTION_FORBIDDEN",
                404: "NOTION_NOT_FOUND", 429: "NOTION_RATE_LIMITED", 500: "NOTION_SERVER_ERROR",
                503: "NOTION_UNAVAILABLE", 504: "NOTION_TIMEOUT", 529: "NOTION_OVERLOADED",
            }.get(status, "NOTION_HTTP_ERROR")
            retry_after = None
            if status in {429, 529}:
                try:
                    retry_after = min(3600, max(1, int(response_headers.get("retry-after", "1"))))
                except ValueError:
                    retry_after = 1
            raise NotionTransportError(
                category,
                retryable=status in {429, 500, 503, 504, 529},
                outcome_unknown=status in {500, 503, 504, 529} and dispatched and not is_read and method in {"POST", "PATCH"},
                retry_after_seconds=retry_after,
            )
        try:
            value = json.loads(content)
        except ValueError as exc:
            raise NotionTransportError(
                "NOTION_INVALID_RESPONSE",
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            ) from exc
        if not isinstance(value, dict):
            raise NotionTransportError(
                "NOTION_INVALID_RESPONSE",
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            )
        if deadline <= time.monotonic():
            raise NotionTransportError(
                "NOTION_JOB_DEADLINE", retryable=is_read,
                outcome_unknown=dispatched and not is_read and method in {"POST", "PATCH"},
            )
        return value

    def _retrieve_database(self, database_id):
        return self._request("GET", f"/databases/{database_id}")

    def _collection_from_database(self, database, *, parent_page_id, marker):
        if not isinstance(database.get("id"), str) or not database.get("id"):
            raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        parent = database.get("parent")
        description_items = database.get("description")
        sources = database.get("data_sources")
        if (not isinstance(parent, dict) or _parent_page_id(parent) != parent_page_id
                or not isinstance(description_items, list) or not all(isinstance(item, dict) for item in description_items)
                or not isinstance(sources, list)):
            raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        description = _rich_text(description_items)
        if marker not in description:
            return None
        if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item.get("id")
               for item in sources):
            raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        source_ids = [item["id"] for item in sources]
        if len(source_ids) != 1:
            raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        return RemoteCollection(
            database_id=str(database.get("id", "")), data_source_id=str(source_ids[0]),
            url=str(database.get("url", "")), parent_page_id=parent_page_id, marker=marker,
        )

    def find_collections(self, parent_page_id, title, marker):
        cursor = None
        candidates = []
        for _ in range(MAX_PARENT_CHILD_PAGES):
            query = {"page_size": PARENT_CHILD_PAGE_SIZE}
            if cursor:
                query["start_cursor"] = cursor
            path = f"/blocks/{parent_page_id}/children?" + urlencode(query)
            result = self._request("GET", path)
            blocks = result.get("results")
            has_more = result.get("has_more")
            if not isinstance(blocks, list) or type(has_more) is not bool:
                raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
            for block in blocks:
                if not isinstance(block, dict):
                    raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
                if block.get("type") != "child_database":
                    continue
                child = block.get("child_database")
                database_id = block.get("id")
                child_title = child.get("title") if isinstance(child, dict) else None
                if not isinstance(database_id, str) or not database_id or not isinstance(child_title, str):
                    raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
                if child_title != title:
                    continue
                candidates.append(database_id)
                if len(candidates) > MAX_COLLECTION_DETAIL_READS:
                    raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
            if has_more is False:
                break
            if has_more is not True:
                raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
            cursor = result.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        else:
            if result.get("has_more") is True:
                raise NotionTransportError("NOTION_COLLECTION_SEARCH_INCOMPLETE")
        matches = {}
        for database_id in candidates:
            database = self._retrieve_database(database_id)
            remote = self._collection_from_database(database, parent_page_id=parent_page_id, marker=marker)
            if remote:
                matches[(remote.database_id, remote.data_source_id)] = remote
        return list(matches.values())

    def create_collection(self, parent_page_id, title, marker):
        rich = lambda content: [{"type": "text", "text": {"content": content}}]
        properties = {
            "Name": {"title": {}},
            "AI Lab Run ID": {"rich_text": {}},
            "AI Lab Create Marker": {"rich_text": {}},
            "State": {"rich_text": {}},
            "Notebook Type": {"rich_text": {}},
            "Idea": {"rich_text": {}},
            "Launcher": {"rich_text": {}},
            "Pins": {"rich_text": {}},
            "Measurements": {"rich_text": {}},
            "Data Scope": {"rich_text": {}},
            "ETA seconds": {"number": {}},
            "Notes": {"rich_text": {}},
        }
        created = self._request("POST", "/databases", {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "title": rich(title),
            "description": rich("AI Lab collection marker: " + marker),
            "is_inline": False,
            "initial_data_source": {"properties": properties},
        })
        database_id = created.get("id")
        if not database_id:
            raise NotionTransportError("NOTION_COLLECTION_UNVERIFIED", outcome_unknown=True)
        try:
            database = self._retrieve_database(database_id)
        except NotionTransportError as exc:
            raise NotionTransportError(
                exc.category, retryable=exc.retryable, outcome_unknown=True,
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc
        remote = self._collection_from_database(database, parent_page_id=parent_page_id, marker=marker)
        if remote is None:
            raise NotionTransportError("NOTION_COLLECTION_UNVERIFIED", outcome_unknown=True)
        return remote

    def find_run_pages(self, data_source_id, marker):
        result = self._request("POST", f"/data_sources/{data_source_id}/query", {
            "filter": {
                "property": "AI Lab Create Marker",
                "rich_text": {"equals": marker},
            },
            "page_size": 10,
        })
        rows = result.get("results")
        has_more = result.get("has_more")
        if not isinstance(rows, list) or type(has_more) is not bool:
            raise NotionTransportError("NOTION_RUN_SEARCH_INCOMPLETE")
        if has_more is True:
            raise NotionTransportError("NOTION_RUN_SEARCH_INCOMPLETE")
        pages = []
        for item in rows:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item.get("id"):
                raise NotionTransportError("NOTION_RUN_SEARCH_INCOMPLETE")
            pages.append(RemotePage(item["id"], str(item.get("url", "")), _page_values(item)))
        return pages

    @staticmethod
    def _rich_property(value):
        text = "" if value is None else str(value)
        if len(text) > 100_000:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        chunks = [text[index:index + 2000] for index in range(0, len(text), 2000)]
        return {"rich_text": [{"type": "text", "text": {"content": chunk}} for chunk in chunks]}

    def _encode_values(self, values):
        result = {}
        for name, value in values.items():
            if name == "Name":
                text = "" if value is None else str(value)
                if len(text) > 100_000:
                    raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
                chunks = [text[index:index + 2000] for index in range(0, len(text), 2000)]
                result[name] = {"title": [{"type": "text", "text": {"content": chunk}} for chunk in chunks]}
            elif name == "ETA seconds":
                result[name] = {"number": value}
            else:
                result[name] = self._rich_property(value)
        return result

    def create_run_page(self, data_source_id, values):
        page = self._request("POST", "/pages", {
            "parent": {"type": "data_source_id", "data_source_id": data_source_id},
            "properties": self._encode_values(values),
        })
        if not page.get("id"):
            raise NotionTransportError("NOTION_PAGE_UNVERIFIED", outcome_unknown=True)
        return RemotePage(str(page["id"]), str(page.get("url", "")), _page_values(page))

    def get_run_page(self, page_id):
        page = self._request("GET", f"/pages/{page_id}")
        if not page.get("id"):
            raise NotionTransportError("NOTION_PAGE_UNVERIFIED")
        return RemotePage(str(page["id"]), str(page.get("url", "")), _page_values(page))

    def update_run_page(self, page_id, values):
        page = self._request("PATCH", f"/pages/{page_id}", {"properties": self._encode_values(values)})
        if not page.get("id"):
            raise NotionTransportError("NOTION_PAGE_UNVERIFIED", outcome_unknown=True)
        return RemotePage(str(page["id"]), str(page.get("url", "")), _page_values(page))

    def get_page_ref(self, page_id):
        """Read a page together with the parent data source it was created under."""
        page = self._request("GET", f"/pages/{page_id}")
        if not page.get("id"):
            raise NotionTransportError("NOTION_PAGE_UNVERIFIED")
        parent_type, parent_id = _parent_identifier(page.get("parent"))
        return RemoteRunPageRef(
            str(page["id"]), str(page.get("url", "")),
            parent_id if parent_type == "data_source_id" else None, _page_values(page),
        )

    def get_run_notes(self, page_id, *, expected):
        """Read only the team-owned notes of one already-mapped run page.

        This is the single read behind the imported human-notes history, and it is
        deliberately strict about identity: the requested handle and the expected
        data source must both be well-formed provider UUIDs before any request is
        built, and the page must be the requested page, must still sit under the
        bound data source, and must still carry this run's own ID and create
        marker. A detached, archived, trashed, re-parented or re-marked page is
        refused instead of being read, and the machine fields the outbound mirror
        owns are never required to match a local hash here — an outbound sync that
        is still pending must not block a human read.
        """
        page_uuid = canonical_uuid(page_id)
        source_uuid = canonical_uuid(getattr(expected, "data_source_id", None))
        if page_uuid is None or source_uuid is None:
            # An unvalidated handle never becomes a provider path.
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        page = self._request("GET", f"/pages/{page_uuid}")
        if not isinstance(page, dict) or not page.get("id"):
            raise NotionTransportError("NOTION_NOTES_PAGE_UNVERIFIED")
        if str(page["id"]).replace("-", "").lower() != page_uuid.replace("-", "").lower():
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        if page.get("object") not in (None, "page"):
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        if page.get("in_trash") or page.get("is_archived") or page.get("archived"):
            raise NotionTransportError("NOTION_NOTES_PAGE_UNREADABLE")
        parent_type, parent_id = _parent_identifier(page.get("parent"))
        if not parent_id:
            # A response that does not even declare a parent cannot be verified.
            raise NotionTransportError("NOTION_NOTES_PAGE_UNVERIFIED")
        if parent_type != "data_source_id":
            raise NotionTransportError("NOTION_NOTES_PAGE_UNREADABLE")
        if canonical_uuid(parent_id) != source_uuid:
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        values = _page_values(page)
        if values.get("AI Lab Run ID") != expected.run_id or \
                values.get("AI Lab Create Marker") != expected.marker:
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        present, declared, text, mentions, reason = _notes_value(page)
        if reason is None and _marked_incomplete(page):
            reason = "NOTION_NOTES_INCOMPLETE"
        if reason is None and mentions >= MENTION_LIMIT:
            reason = "NOTION_NOTES_MENTION_LIMIT"
        editor = page.get("last_edited_by")
        edited_at = page.get("last_edited_time")
        return RemoteNotes(
            page_id=str(page["id"]),
            parent_data_source_id=str(parent_id),
            present=present,
            property_type=declared,
            text=text,
            mentions=mentions,
            provider_complete=reason is None,
            provider_incomplete_reason=reason,
            # The page editor is not the notes author: it is cached with that
            # explicit label and is never presented as who wrote the value.
            page_editor_id=str(editor.get("id")) if isinstance(editor, dict) and editor.get("id") else None,
            page_last_edited_time=str(edited_at) if isinstance(edited_at, str) and edited_at else None,
        )

    def get_run_comments(self, page_id, *, expected):
        """Read at most one bounded page of one mapped run page's comments.

        The page's identity is proven by the notes read of the same attempt, so this
        read only re-validates the handle shape before it builds a provider path and
        then drops every comment that does not declare exactly this page as its
        parent: another page's discussion can never be cached as this run's. No
        cursor is followed, so `has_more` is reported instead of fetched.
        """
        page_uuid = canonical_uuid(page_id)
        if page_uuid is None:
            # An unvalidated handle never becomes a provider path.
            raise NotionTransportError("NOTION_NOTES_PAGE_IDENTITY")
        result = self._request("GET", f"/comments?block_id={page_uuid}&page_size={MAX_COMMENTS}")
        items = result.get("results")
        if not isinstance(items, list):
            raise NotionTransportError(COMMENTS_MALFORMED)
        values = [_comment_value(item, page_uuid) for item in items]
        comments = [value for value in values if value is not None][:MAX_COMMENTS]
        has_more = result.get("has_more") is True or _marked_incomplete(result) \
            or len(values) > MAX_COMMENTS
        return RemoteComments(comments=tuple(comments), has_more=has_more,
                              omitted=sum(1 for value in values if value is None))

    def get_block(self, block_id):
        return _block(self._request("GET", f"/blocks/{block_id}"))

    def list_child_blocks(self, block_id):
        """Read at most MAX_BLOCK_CHILD_PAGES pages; a remaining page is reported, not walked."""
        items, cursor = [], None
        for _ in range(MAX_BLOCK_CHILD_PAGES):
            query = {"page_size": PARENT_CHILD_PAGE_SIZE}
            if cursor:
                query["start_cursor"] = cursor
            result = self._request("GET", f"/blocks/{block_id}/children?" + urlencode(query))
            blocks, has_more = result.get("results"), result.get("has_more")
            if not isinstance(blocks, list) or type(has_more) is not bool:
                raise NotionTransportError("NOTION_INVALID_RESPONSE")
            items.extend(_block(item) for item in blocks)
            if has_more is False:
                return RemoteBlockPage(tuple(items), False)
            cursor = result.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                return RemoteBlockPage(tuple(items), True)
        return RemoteBlockPage(tuple(items), True)

    @staticmethod
    def _single_rich_item(text):
        if not isinstance(text, str) or not text or notion_len(text) > MAX_RICH_TEXT_CHARS:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        return [{"type": "text", "text": {"content": text}}]

    @staticmethod
    def _rich_items(text):
        if not isinstance(text, str) or not text or notion_len(text) > MAX_RICH_TEXT_CHARS * MAX_RICH_TEXT_ITEMS:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        chunks = notion_slices(text, MAX_RICH_TEXT_CHARS)
        if len(chunks) > MAX_RICH_TEXT_ITEMS:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]

    def _append_children(self, parent_block_id, body, *, expected):
        result = self._request("PATCH", f"/blocks/{parent_block_id}/children", body)
        blocks = result.get("results")
        if not isinstance(blocks, list) or len(blocks) != expected:
            # The request was dispatched and answered; a body this application
            # cannot read is not proof that nothing was created.
            raise NotionTransportError("NOTION_BLOCKS_UNVERIFIED", outcome_unknown=True)
        try:
            return tuple(_block(item) for item in blocks)
        except NotionTransportError as exc:
            raise NotionTransportError("NOTION_BLOCKS_UNVERIFIED", outcome_unknown=True) from exc

    def create_logs_toggle(self, parent_block_id, marker):
        body = {"children": [{
            "object": "block", "type": "toggle",
            "toggle": {"rich_text": self._single_rich_item(marker)},
        }]}
        return self._append_children(parent_block_id, body, expected=1)[0]

    def append_log_parts(self, parent_block_id, marker, parts):
        if not isinstance(parts, list) or not parts or len(parts) > MAX_CHILDREN_PER_REQUEST:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        children = []
        for part in parts:
            if (not isinstance(part, RemoteLogPart) or type(part.part_index) is not int
                    or type(part.part_count) is not int or part.part_count != len(parts)
                    or not 0 <= part.part_index < part.part_count
                    or not isinstance(part.language, str) or not 0 < len(part.language) <= 40):
                raise ValueError("Invalid Notion log part")
            children.append({
                "object": "block", "type": "code",
                "code": {
                    "rich_text": self._rich_items(part.text), "language": part.language,
                    "caption": self._single_rich_item(log_part_caption(marker, part.part_index, part.part_count)),
                },
            })
        body = {"children": children}
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_PAYLOAD_BYTES:
            raise NotionTransportError("NOTION_PAYLOAD_TOO_LARGE")
        return self._append_children(parent_block_id, body, expected=len(children))
