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


NOTION_VERSION = "2026-03-11"
MAX_RESPONSE_BYTES = 1_048_576
PARENT_CHILD_PAGE_SIZE = 100
MAX_PARENT_CHILD_PAGES = 3
MAX_COLLECTION_DETAIL_READS = 10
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
