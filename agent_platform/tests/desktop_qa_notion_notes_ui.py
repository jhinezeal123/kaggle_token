"""Desktop browser QA for the imported Notion team-notes panel: real bundle, real API, real SQLite.

What this proves
----------------
The page under test is the **real** ``NotionNotesPanel`` source inside the **real** ``App`` bundle,
served by the **real** FastAPI app on loopback over a temporary catalog plus real per-workspace
SQLite files, and driven by the installed Playwright in headless Chromium on a fresh temporary
profile. Every byte the browser renders came from the real routes reading those files.

What is fixture, and what is real
---------------------------------
Fixture (test-only): the provider adapter (``FakeNotesTransport``, offline, journals every call), the
seeded ``notion_mirror`` binding / ``notion_run_mirrors`` page maps, and the harness-driven lane
(``jobs.dequeue`` -> ``NotionNotesService.process_job`` -> ``jobs.ack``) that performs the imports.
Real: the shipped ``NotionNotesService``/``SQLiteNotionNotesStore`` semantics, the real
``/v1/workspaces/{ws}/runs/{run}/notion/notes`` routes with real catalog authorization, real
per-workspace SQLite, the built frontend bundle and a real Chromium DOM.

Safety
------
``notion_api_token`` is a clearly fake fixture string and ``NotionHttpTransport._request`` is
replaced with a refusal **before** the platform is built, so a real vendor call is impossible and any
attempt is recorded and fails the run. The coordinator scheduler is replaced with a no-op before the
platform exists, so no tick can dispatch in the background. The browser is closed through the exact
handle Playwright returned, its unique profile directory is removed and asserted removed, the
in-process uvicorn server is stopped and joined, and the owned temp directory is removed only after
the platform's SQLite handles are closed. No process is killed by image name (checked by
``_assert_no_process_kill_code``).

Reused, unmodified, from the proven full-app QA harnesses: the identity shim, the owned-profile
browser wrapper, the receipt/JSON helpers and the timing/fault shim (``desktop_qa_workspace_accounts``),
the installed-Chromium launcher (``desktop_qa_notion_logs``) and the offline notes transport plus its
provider-shaped read fixture (``test_notion_notes``).
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from agent_platform.tests.desktop_qa_workspace_accounts import (
    ACCESS_LOG_CONFIG,
    Browser,
    QAError,
    Receipt,
    _EmptyInventory,
    _HeaderShim,
    _QaAsgi,
    _assert_no_process_kill_code,
    access_entries,
    bad_statuses,
    free_port,
    git_head,
    horizontal_overflow,
    http_json,
    no_nan_or_undefined,
    png_size,
    port_closed,
    server_log_problems,
    sha256_file,
    wait_ready,
)

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "agent_platform" / "frontend" / "dist"
DEFAULT_SHOTS = Path(os.environ.get("NOTION_NOTES_SHOTS", Path(tempfile.gettempdir()) / "notion-notes-ui-shots"))

PUBLIC_URL = "https://qa-coordinator.example.ts.net"    # the configured shared-mode origin
COORDINATOR = "qa-coordinator@example.com"              # fixture identities, never real users
MEMBER = "qa-member@example.com"
MEMBER_TWO = "qa-member-two@example.com"   # same workspace role and the same capabilities as MEMBER
VIEWER = "qa-viewer@example.com"
WS_OWNER = "qa-wsowner@example.com"

SHARED = ("QA Notes", "qa-notes")
OTHER = ("QA Notes Other", "qa-notes-other")
OFF = ("QA Notes Off", "qa-notes-off")
OWNER_ONLY = ("QA Notes WsOwner", "qa-notes-ws-owner")

PARENT = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
DATA_SOURCE = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
PAGES = {"text": "11d281b5-5ea0-8196-b28e-f480fc93c926",
         "empty": "12d281b5-5ea0-8196-b28e-f480fc93c926",
         "paging": "13d281b5-5ea0-8196-b28e-f480fc93c926",
         "partial": "14d281b5-5ea0-8196-b28e-f480fc93c926",
         "missing": "15d281b5-5ea0-8196-b28e-f480fc93c926",
         "never": "16d281b5-5ea0-8196-b28e-f480fc93c926",
         "outage": "17d281b5-5ea0-8196-b28e-f480fc93c926",
         "pending": "18d281b5-5ea0-8196-b28e-f480fc93c926",
         "other": "19d281b5-5ea0-8196-b28e-f480fc93c926",
         "off": "1ad281b5-5ea0-8196-b28e-f480fc93c926",
         "wsowner": "1bd281b5-5ea0-8196-b28e-f480fc93c926",
         "actor": "1cd281b5-5ea0-8196-b28e-f480fc93c926",
         "paging61": "1dd281b5-5ea0-8196-b28e-f480fc93c926",
         "paging100": "21d281b5-5ea0-8196-b28e-f480fc93c926",
         "paging101": "1ed281b5-5ea0-8196-b28e-f480fc93c926",
         "budget": "1fd281b5-5ea0-8196-b28e-f480fc93c926"}
NOW = "2026-10-05T00:00:00.000000+00:00"
NOTES_KIND = "notion.notes.sync"
PAGE_EDITOR = "qa-page-editor-9f2c"
TOKEN = "fixture-notion-token-not-real-000000"
MAX_NOTES_CHARS = 8000
# Explicit milliseconds for waiting on a state the panel only reaches at its own 60 s budget edge.
# Nine of the ten seconds between the held read (issued ~55 s) and the deadline are slack.
NOTICE_WAIT_MS = 15_000
XSS_PREFIX = "<img src=x onerror=alert('qa')><script>alert(2)</script> & <b>not bold</b> "
LONG_TEXT = XSS_PREFIX + "\n" + ("L" * (MAX_NOTES_CHARS - len(XSS_PREFIX) - 1))
REVERT_TEXT = "first human note"
EXECUTION = {
    "notebook_type": "Processing", "source_sha256": "a" * 64, "data_path_sha256": "b" * 64,
    "evaluation": {"metric": "processed_value", "synthetic_data_policy": "fixture-generated"},
}
HASHED_SOURCES = (
    "agent_platform/frontend/src/App.tsx",
    "agent_platform/frontend/src/NotionNotesPanel.tsx",
    "agent_platform/frontend/src/api.ts",
    "agent_platform/frontend/src/styles.css",
    "agent_platform/tests/desktop_qa_notion_notes_ui.py",
)
# The one process-wide guard: any attempt to reach the real provider transport is recorded here.
REAL_TRANSPORT_ATTEMPTS: list[str] = []
# The receipt of the scenario currently running, so a hard error still reports every check that
# already ran instead of only the failure that aborted the run.
ACTIVE_RECEIPTS: list[Receipt] = []
# Provenance overrides set by the CLI: which built bundle is served, and where the real SQLite
# backups of the fixtures are written before the owned temp directory is removed.
BUNDLE: Path | None = None
BACKUPS: Path | None = None


def served_bundle() -> Path:
    """The bundle under test: the frozen repo build, or an explicit directory for a probe run."""
    return BUNDLE or DIST


VERBOSE = False


def step(message: str) -> None:
    """Progress marker: a long run must be diagnosable from its own log, not only from its end."""
    if VERBOSE:
        print(f"[step] {message}", flush=True)


def notes_page(browser, width: int, height: int):
    """A page whose every action is bounded, so a busy renderer cannot hang the whole run."""
    page = browser.page(width=width, height=height)
    page.set_default_timeout(15000)
    page.set_default_navigation_timeout(30000)
    return page


# `page.evaluate` has no timeout of its own: a renderer kept busy by a page under load can leave an
# acceptance run waiting forever. Every JS helper used by the new scenarios therefore runs inside a
# predicate that Playwright itself time-limits, so a blocked renderer is a *named failure* with the
# partial receipt kept -- never an unbounded gate, and never silently treated as a pass.
HELPER_TIMEOUT_S = 15.0
_BOUNDED_RUN = [0]

DISPATCH_JS = """([token, source, argument]) => {
  if (window[token] && window[token].done) return true;
  const slot = window[token] = {done: false, value: null, error: null};
  try { slot.value = (0, eval)('(' + source + ')')(argument); }
  catch (error) { slot.error = String((error && error.message) || error); }
  slot.done = true;
  return true;
}"""

READ_BACK_JS = "([token]) => JSON.stringify(window[token] || {done: true, value: null, error: null})"


def bounded_js(page, expression: str, arg=None, timeout: float = HELPER_TIMEOUT_S,
               label: str = "js"):
    """Run page JavaScript under a driver-enforced bound and return its value."""
    _BOUNDED_RUN[0] += 1
    token = f"__qa_bounded_{_BOUNDED_RUN[0]}"
    try:
        page.wait_for_function(DISPATCH_JS, arg=[token, expression, arg],
                               timeout=timeout * 1000)
        handle = page.wait_for_function(READ_BACK_JS, arg=[token], timeout=timeout * 1000)
        payload = json.loads(handle.json_value() or "null")
    except Exception as exc:                                     # noqa: BLE001 - reported, not hidden
        detail = {"label": label, "timeout_s": timeout,
                  "error": f"{type(exc).__name__}: {exc}"[:200]}
        if ACTIVE_RECEIPTS:
            ACTIVE_RECEIPTS[-1].check(f"{label}.js_helper_answered_within_{int(timeout)}s", False,
                                      detail)
        raise QAError("js_helper_timeout", detail) from exc
    if payload.get("error"):
        raise QAError("js_helper_error", {"label": label, "error": payload["error"]})
    return payload.get("value")


def start_receipt(name: str) -> Receipt:
    receipt = Receipt(name)
    ACTIVE_RECEIPTS.append(receipt)
    return receipt


def source_hashes() -> dict:
    rows = {relative: (sha256_file(ROOT / relative) if (ROOT / relative).is_file() else "MISSING")
            for relative in HASHED_SOURCES}
    bundle = served_bundle()
    prefix = "dist" if bundle == DIST else f"bundle:{bundle}"
    assets = sorted((bundle / "assets").glob("*")) if (bundle / "assets").is_dir() else []
    rows.update({f"{prefix}/assets/{asset.name}": sha256_file(asset) for asset in assets})
    index = bundle / "index.html"
    rows[f"{prefix}/index.html"] = sha256_file(index) if index.is_file() else "MISSING"
    return rows


class _StaticBundle:
    """Serve one explicit built bundle for the static shell, everything else to the real app.

    Probe-only: the app under test still serves its own routes, authorization and payloads; this
    wrapper only decides which *built assets* the browser loads, so a pre-fix bundle can be driven
    by the very same checks without touching the checkout.
    """

    def __init__(self, app, directory: Path):
        self.app = app
        self.directory = directory

    def __getattr__(self, name):
        # The fixture keeps talking to the real app object (holds, access_log, shim handler); this
        # wrapper only intercepts the ASGI call itself.
        if name == "app":
            raise AttributeError(name)
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path in ("/", "/index.html")
                                           or path.startswith("/assets/")
                                           or path.startswith("/fonts/")):
            await self.app(scope, receive, send)
            return
        from starlette.responses import Response
        relative = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        target = self.directory / relative
        if not target.is_file():
            await self.app(scope, receive, send)
            return
        types = {".html": "text/html", ".js": "text/javascript", ".css": "text/css",
                 ".woff2": "font/woff2", ".woff": "font/woff", ".svg": "image/svg+xml"}
        await Response(target.read_bytes(),
                       media_type=types.get(target.suffix, "application/octet-stream"),
                       headers={"Cache-Control": "no-cache"})(scope, receive, send)


# --------------------------------------------------------------------------------------- fixture

class NotesFixture:
    """Owned temp catalog + real app on loopback + fixture notes rows + identity shim."""

    def __init__(self, tmp: Path, *, actor_login: str, label: str):
        self.tmp = tmp
        self.label = label
        self.actor_login = actor_login
        self.api_port = free_port()
        self.shim_port = free_port()
        self.access_log = tmp / "access.log"
        self.server_log = tmp / "server.log"
        self.origin = f"http://127.0.0.1:{self.shim_port}"
        self.platform = None
        self.transport = None
        self.workspaces: dict[str, str] = {}
        self.runs: dict[str, str] = {}
        self.server = None
        self.thread: threading.Thread | None = None
        self.shim = None
        self.shim_handler = None
        self.app: _QaAsgi | None = None

    # -- construction

    def build(self, *, workspaces: tuple[str, ...] = ("shared", "other", "owner"),
              off_workspace: bool = False):
        # External boundaries are stubbed *before* any production object exists.
        from agent_platform.apps import bootstrap as bootstrap_module
        from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
        bootstrap_module.LocalKaggleAccountInventory = lambda *args, **kwargs: _EmptyInventory()
        # No lane tick can ever dispatch: every job below is driven explicitly by this harness.
        CoordinatorScheduler.start = lambda self: None
        # A real vendor call is impossible: the shipped adapter's one request method refuses.
        import agent_platform.infrastructure.notion_transport as transport_module
        original = transport_module.NotionHttpTransport._request

        def refuse(self_, method, path, body=None):
            REAL_TRANSPORT_ATTEMPTS.append(f"{method} {path}")
            raise QAError("real_notion_transport_called", {"method": method, "path": path})

        transport_module.NotionHttpTransport._request = refuse

        from agent_platform.apps.bootstrap import Platform
        from agent_platform.apps.settings import Settings, tailscale_actor_id
        from agent_platform.tests.test_notion_notes import FakeNotesTransport

        self.tailscale_actor_id = tailscale_actor_id
        self._original_request = original
        settings = Settings(catalog_path=self.tmp / "catalog.sqlite3", notion_api_token=TOKEN,
                            auth_mode="tailscale",
                            tailscale_allowed_logins=(COORDINATOR, MEMBER, MEMBER_TWO, VIEWER,
                                                      WS_OWNER),
                            tailscale_owner_login=COORDINATOR, public_url=PUBLIC_URL)
        self.platform = Platform(settings)
        try:
            # The offline fixture adapter is installed before any runtime is derived, so every
            # service and the lane share it and no real provider path is reachable.
            self.transport = FakeNotesTransport()
            self.platform.notion_transport = self.transport
            self.platform.initialize()
            if self.platform.scheduler.running:
                raise QAError("scheduler_running_in_qa", {"scenario": self.label})
            self._seed(workspaces=workspaces, off_workspace=off_workspace)
        except BaseException:
            with contextlib.suppress(Exception):
                self.platform.close()
                self._close_log_handlers()
            transport_module.NotionHttpTransport._request = original
            raise

        from agent_platform.apps.api.main import create_app
        self.app = _QaAsgi(create_app(platform=self.platform))
        bundle = served_bundle()
        if bundle != DIST:
            self.app = _StaticBundle(self.app, bundle)
        self._serve()
        return self

    def actor(self, login: str) -> str:
        return self.tailscale_actor_id(login)

    def _seed(self, *, workspaces: tuple[str, ...], off_workspace: bool) -> None:
        coordinator = self.actor(COORDINATOR)
        catalogue = {"shared": SHARED, "other": OTHER, "owner": OWNER_ONLY}
        for key in workspaces:
            if key == "owner":
                continue                      # created below under its own non-coordinator owner
            name, slug = catalogue[key]
            self.workspaces[key] = self.platform.workspaces.create(
                name=name, slug=slug, actor_id=coordinator).id
        self.platform.catalog.grant(self.workspaces["shared"], coordinator, self.actor(MEMBER), "member")
        self.platform.catalog.grant(self.workspaces["shared"], coordinator, self.actor(VIEWER), "viewer")
        self._bind(self.workspaces["shared"])
        if off_workspace:
            self.workspaces["off"] = self.platform.workspaces.create(
                name=OFF[0], slug=OFF[1], actor_id=coordinator).id
        if "owner" in workspaces:
            # A workspace owner who is *not* the configured coordinator: the identity the role
            # scenario asserts on. The coordinator joins as a member only to create the run.
            self.workspaces["owner"] = self.platform.workspaces.create(
                name=OWNER_ONLY[0], slug=OWNER_ONLY[1], actor_id=self.actor(WS_OWNER)).id
            self.platform.catalog.grant(self.workspaces["owner"], self.actor(WS_OWNER), coordinator,
                                       "member")
        if "other" in workspaces:
            self.runs["other"] = self._run("other", coordinator, "other")
            self._bind(self.workspaces["other"])
            self._page_row(self.workspaces["other"], self.runs["other"], PAGES["other"])
        if "owner" in workspaces:
            self.runs["wsowner"] = self._run("owner", coordinator, "wsowner")
            self._bind(self.workspaces["owner"])
            self._page_row(self.workspaces["owner"], self.runs["wsowner"], PAGES["wsowner"])
        if off_workspace:
            self.runs["off"] = self._run("off", coordinator, "off")
            self._bind(self.workspaces["off"], enabled=False)
            self._page_row(self.workspaces["off"], self.runs["off"], PAGES["off"])

    def add_run(self, key: str, *, workspace: str = "shared", actor_id: str | None = None) -> str:
        run_id = self._run(workspace, actor_id or self.actor(COORDINATOR), key)
        self.runs[key] = run_id
        self._page_row(self.workspaces[workspace], run_id, PAGES[key])
        return run_id

    def _run(self, workspace_key: str, actor_id: str, name: str) -> str:
        """One real run whose queued submission is settled, so no executor ever starts."""
        runtime = self.platform.workspace(self.workspaces[workspace_key])
        experiment = runtime.experiments.create(workspace_id=self.workspaces[workspace_key],
                                                name=f"qa-{name}", objective="fixture objective",
                                                actor_id=actor_id)
        runtime.experiments.attach_code(experiment.id, code_ref="abc123",
                                        notebook_path="fixture.ipynb", actor_id=actor_id)
        run = runtime.runs.launch(experiment.id, provider="local", actor_id=actor_id,
                                  execution_spec=EXECUTION)
        submit = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        if submit is not None:
            runtime.jobs.ack(submit)
        return run.id

    def sql(self, workspace_id: str, statement: str, parameters=()):
        """Seed or read through one resolved runtime, exactly as a service would."""
        runtime = self.platform.workspace(workspace_id)
        with runtime.session.transaction(), runtime.session.connection() as db:
            return db.execute(statement, parameters)

    def read(self, workspace_id: str, statement: str, parameters=()):
        runtime = self.platform.workspace(workspace_id)
        with runtime.session.connection() as db:
            return [dict(row) for row in db.execute(statement, parameters)]

    def _bind(self, workspace_id: str, *, enabled: bool = True, version: int = 1) -> None:
        self.sql(workspace_id, "DELETE FROM notion_mirror")
        self.sql(workspace_id,
                 "INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,"
                 "collection_state,data_source_id) VALUES(1,?,1,?,'READY',?)",
                 (1 if enabled else 0, PARENT, DATA_SOURCE))

    def _page_row(self, workspace_id: str, run_id: str, page: str) -> None:
        self.sql(workspace_id,
                 "INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,"
                 "create_marker,create_state,desired_version,desired_hash,desired_snapshot,"
                 "acknowledged_version,acknowledged_hash,state,updated_at)"
                 " VALUES(1,?,?,?,'ACK',1,?,?,1,?,'SYNCED',?)",
                 (run_id, page, f"ailab:run:{workspace_id}:{run_id}", "a" * 64, "{}", "a" * 64, NOW))

    # -- the real service, driven by the harness lane

    def import_once(self, run_key: str, *, workspace: str = "shared", text: str = "imported team note",
                    actor_login: str = COORDINATOR, **read_overrides):
        """Queue and process exactly one real import through the real service and store."""
        from agent_platform.tests.test_notion_notes import _read_remote
        runtime = self.platform.workspace(self.workspaces[workspace])
        self.transport.batch = [_read_remote(text=text, page_editor_id=PAGE_EDITOR, **read_overrides)]
        runtime.notion_notes.refresh(run_id=self.runs[run_key], actor_id=self.actor(actor_login))
        job = runtime.jobs.dequeue(kind=NOTES_KIND)
        if job is None:
            raise QAError("expected_notes_job", {"run": self.runs[run_key]})
        outcome = runtime.notion_notes.process_job(job)
        runtime.jobs.ack(job)
        return outcome

    def fail_once(self, run_key: str, *, behavior: str, workspace: str = "shared"):
        """Queue one real import whose provider read fails, and settle it like the lane would."""
        runtime = self.platform.workspace(self.workspaces[workspace])
        self.transport.behavior = behavior
        runtime.notion_notes.refresh(run_id=self.runs[run_key], actor_id=self.actor(COORDINATOR))
        job = runtime.jobs.dequeue(kind=NOTES_KIND)
        if job is None:
            raise QAError("expected_notes_job", {"run": self.runs[run_key]})
        outcome = runtime.notion_notes.process_job(job)
        runtime.jobs.ack(job)
        return outcome

    def lane_run(self, run_key: str, *, text: str, workspace: str = "shared", **read_overrides):
        """Process the *already queued* job for one run, exactly as the coordinator lane does."""
        from agent_platform.tests.test_notion_notes import _read_remote
        runtime = self.platform.workspace(self.workspaces[workspace])
        self.transport.batch = [_read_remote(text=text, page_editor_id=PAGE_EDITOR, **read_overrides)]
        job = runtime.jobs.dequeue(kind=NOTES_KIND)
        if job is None:
            raise QAError("expected_queued_notes_job", {"run": self.runs[run_key]})
        outcome = runtime.notion_notes.process_job(job)
        runtime.jobs.ack(job)
        return outcome

    # -- durable reads

    def jobs(self) -> list[dict]:
        """Every durable job, in insertion order (job ids are opaque hashes, not a sequence)."""
        rows = []
        for workspace_id in sorted(set(self.workspaces.values())):
            rows += self.read(workspace_id,
                              "SELECT rowid AS seq, id, kind, state, attempts, payload FROM jobs "
                              "ORDER BY rowid")
        return rows

    def notes_jobs(self) -> list[dict]:
        return [row for row in self.jobs() if row["kind"] == NOTES_KIND]

    def queued_notes_jobs(self, run_id: str) -> list[dict]:
        """The jobs for one run that are still owed work: the durable intent behind a click."""
        return [row for row in self.notes_jobs()
                if json.loads(row["payload"]).get("run_id") == run_id
                and str(row["state"]).lower() in ("pending", "leased", "running")]

    def revisions(self, run_key: str, workspace: str = "shared") -> list[dict]:
        return self.read(self.workspaces[workspace],
                         "SELECT revision,source,complete,truncated,text,text_chars,mentions,"
                         "partial_reason,observed_at,page_editor_id FROM notion_run_note_revisions "
                         "WHERE local_run_id=? ORDER BY revision", (self.runs[run_key],))

    def state_row(self, run_key: str, workspace: str = "shared") -> dict:
        rows = self.read(self.workspaces[workspace],
                         "SELECT state,current_revision,current_complete,current_truncated,"
                         "partial_revision,baseline_revision,conflict,observed_at,page_editor_id,"
                         "error_category,required_action,updated_at FROM notion_run_notes "
                         "WHERE local_run_id=?", (self.runs[run_key],))
        return rows[0] if rows else {}

    def notes_digest(self, run_key: str, workspace: str = "shared") -> str:
        """Everything a cached read must not touch: revisions, state row and the durable jobs."""
        payload = [self.revisions(run_key, workspace), self.state_row(run_key, workspace), self.jobs()]
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    def logs_digest(self, run_key: str, workspace: str = "shared") -> str:
        """The run's own record and local notes: an import must never touch them."""
        rows = self.read(self.workspaces[workspace],
                         "SELECT id,status,version,payload FROM runs WHERE id=?", (self.runs[run_key],))
        comments = self.read(self.workspaces[workspace],
                             "SELECT id,payload FROM comments WHERE run_id=?", (self.runs[run_key],))
        return hashlib.sha256(json.dumps([rows, comments], sort_keys=True, default=str).encode()).hexdigest()

    # -- holds and serving

    def hold(self, prefix: str, *, method: str | None = None, times: int = 1,
             max_seconds: float = 60.0) -> dict:
        hold = {"prefix": prefix, "method": method, "times": times, "started": threading.Event(),
                "event": threading.Event(), "max_seconds": max_seconds, "released": None, "hits": 0}
        self.app.holds[prefix] = hold
        return hold

    def release(self, hold: dict) -> None:
        hold["event"].set()

    def _serve(self) -> None:
        import uvicorn
        config_dict = json.loads(json.dumps(ACCESS_LOG_CONFIG))
        config_dict["handlers"]["file"]["filename"] = str(self.access_log)
        import logging.config
        logging.config.dictConfig(config_dict)
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.api_port, log_level="info", access_log=True,
            log_config=config_dict))
        self.thread = threading.Thread(target=self.server.run, name=f"notes-ui-uvicorn-{self.label}",
                                       daemon=True)
        self.thread.start()
        wait_ready(f"http://127.0.0.1:{self.api_port}/health")
        # QA-only Serve stand-in: the browser reaches the loopback socket over http, so the shim
        # forwards the configured shared-mode authority *and* rewrites its own loopback origin,
        # exactly as Serve does in production, so a real mutation passes the app's origin guard.
        from urllib.parse import urlsplit
        from agent_platform.tests.desktop_qa_notion_logs_integration import _ServeShim

        class _QuietShim(_ServeShim):
            """Counts client aborts instead of printing a traceback for each.

            When a bounded cached read is abandoned at the polling deadline the browser closes its
            socket before the held response is written; that is the behaviour under test, so it is
            counted as evidence rather than left as unexplained stderr noise.
            """
            aborted_writes = 0

            def handle_error(self, request, client_address):
                type(self).aborted_writes += 1

        handler = type("Shim", (_QuietShim,), {"actor": self.actor_login,
                                               "authority": urlsplit(PUBLIC_URL).netloc,
                                               "upstream": self.api_port, "forwarded": []})
        self.shim_handler = handler
        from http.server import ThreadingHTTPServer
        self.shim = ThreadingHTTPServer(("127.0.0.1", self.shim_port), handler)
        threading.Thread(target=self.shim.serve_forever, daemon=True).start()

    # -- teardown with proof

    def backup(self, target: Path, receipt: Receipt) -> dict:
        """Retain the real fixtures: a SQLite *backup* of every workspace file plus the catalog.

        The backup API is used instead of copying the files, so a WAL that has not been checkpointed
        cannot leave a torn copy behind. The owned temp directory is removed afterwards, so these
        retained copies are the only remaining evidence of what the checks actually wrote.
        """
        import sqlite3
        target.mkdir(parents=True, exist_ok=True)
        sources = {key: self.platform.workspace(workspace_id).session.path
                   for key, workspace_id in sorted(self.workspaces.items())}
        sources["catalog"] = self.tmp / "catalog.sqlite3"
        retained: dict[str, dict] = {}
        for key, source in sources.items():
            dest = target / f"{self.label}-{key}.sqlite3"
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as src:
                with sqlite3.connect(dest) as out:
                    src.backup(out)
            with sqlite3.connect(dest) as check:
                integrity = str(check.execute("PRAGMA integrity_check").fetchone()[0])
                tables = {name: check.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                          for (name,) in check.execute(
                              "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}
            retained[key] = {"source": str(source), "backup": str(dest), "integrity_check": integrity,
                             "sha256": sha256_file(dest), "tables": tables}
            receipt.check(f"{self.label}.backup_{key}_integrity_ok", integrity == "ok",
                          {"integrity": integrity, "backup": str(dest), "sha256": retained[key]["sha256"]})
        notes_rows = {key: {name: count for name, count in value["tables"].items()
                            if name.startswith("notion")} for key, value in retained.items()}
        receipt.check(f"{self.label}.backup_retains_real_notes_rows",
                      any(sum(counts.values()) > 0 for counts in notes_rows.values()),
                      {"notion_rows": notes_rows})
        receipt.check(f"{self.label}.backup_retains_run_history",
                      any(value["tables"].get("runs", 0) > 0 for value in retained.values()),
                      {"runs": {key: value["tables"].get("runs", 0) for key, value in retained.items()}})
        (target / f"{self.label}-fixtures.json").write_text(
            json.dumps({"label": self.label, "retained_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        "databases": retained, "notion_rows": notes_rows,
                        "temp_dir": str(self.tmp)}, indent=2), encoding="utf-8")
        return retained

    def close(self, receipt: Receipt) -> None:
        try:
            if self.server is not None:
                self.server.should_exit = True
                if self.thread is not None:
                    self.thread.join(timeout=20)
                receipt.check(f"{self.label}.uvicorn_stopped",
                              self.thread is not None and not self.thread.is_alive(),
                              {"thread": getattr(self.thread, "name", None)})
            if self.shim is not None:
                self.shim.shutdown()
                self.shim.server_close()
                receipt.check(f"{self.label}.shim_closed", True, {"port": self.shim_port})
            if self.platform is not None:
                self.platform.close()
            receipt.check(f"{self.label}.api_port_released", port_closed(self.api_port),
                          {"port": self.api_port})
            receipt.check(f"{self.label}.shim_port_released", port_closed(self.shim_port),
                          {"port": self.shim_port})
            receipt.check(f"{self.label}.server_log_clean",
                          not server_log_problems(self.server_log)
                          and not server_log_problems(self.access_log), {})
            receipt.check(f"{self.label}.no_real_provider_call", REAL_TRANSPORT_ATTEMPTS == [],
                          {"attempts": REAL_TRANSPORT_ATTEMPTS[:4]})
            receipt.check(f"{self.label}.fixture_transport_only_reads",
                          self.transport is not None and self.transport.only_reads(),
                          {"calls": len(self.transport.calls) if self.transport else None})
            self._close_log_handlers()
        except Exception as exc:                                     # never mask the real failure
            receipt.check(f"{self.label}.teardown", False, {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            import agent_platform.infrastructure.notion_transport as transport_module
            with contextlib.suppress(Exception):
                transport_module.NotionHttpTransport._request = self._original_request

    def _close_log_handlers(self) -> None:
        import logging
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                if isinstance(handler, logging.FileHandler) \
                        and Path(handler.baseFilename) == self.access_log:
                    logger.removeHandler(handler)
                    handler.close()
        logging.getLogger("uvicorn.access").handlers = []

    def evidence(self) -> dict:
        return {"mode": "shared-mode identity shim over loopback", "api_port": self.api_port,
                "shim_port": self.shim_port, "origin": self.origin, "owner_process_pid": os.getpid(),
                "api_thread": getattr(self.thread, "name", None), "access_log": str(self.access_log),
                "workspaces": dict(self.workspaces), "runs": dict(self.runs),
                "bundle": str(served_bundle()),
                "aborted_client_writes": getattr(self.shim_handler, "aborted_writes", None),
                "transport": "fixture adapter (FakeNotesTransport); real transport method replaced"}


@contextlib.contextmanager
def fixture(label: str, *, actor_login: str, receipt: Receipt | None = None,
            workspaces: tuple[str, ...] = ("shared", "other", "owner"), off_workspace: bool = False):
    """Own temp catalog -> run -> graceful shutdown -> *then* remove the owned directory."""
    tmp = Path(tempfile.mkdtemp(prefix=f"notion-notes-{label}-"))
    built: NotesFixture | None = None
    try:
        built = NotesFixture(tmp, actor_login=actor_login, label=label).build(
            workspaces=workspaces, off_workspace=off_workspace)
        yield built
    finally:
        if built is not None and receipt is not None:
            if BACKUPS is not None:
                # Retain the real fixtures *before* the platform closes and the temp dir goes away.
                built.backup(BACKUPS, receipt)
            built.close(receipt)
        import gc
        gc.collect()          # release unreferenced SQLite handles before the removal
        shutil.rmtree(tmp, ignore_errors=True)
        if receipt is not None:
            receipt.check(f"{label}.temp_dir_removed", not tmp.exists(), {"tmp": str(tmp)})


class InstalledBrowser(Browser):
    """The proven owned-profile browser, launched from the Chromium installed on this host."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        from agent_platform.tests.desktop_qa_notion_logs import _launch_chromium
        try:
            self._pw = sync_playwright().start()
            self.context, chromium = _launch_chromium(self._pw, self.profile)
        except Exception as exc:
            raise QAError("browser_launch_failed", {"error": f"{type(exc).__name__}: {exc}"}) from exc
        self.receipt = {"user_data_dir": str(self.profile), "chromium": chromium,
                        "version": getattr(self.context.browser, "version", None),
                        "context_handle": "playwright_owned"}
        return self

    def shot_full(self, page, name: str, target: str | None = None) -> dict:
        """A full-page capture: everything the document renders is in the image, so the panel's
        proof is that it is laid out and not hidden rather than that it fits the viewport."""
        selector = target or f"{PANEL} > summary"
        proof = page.locator(selector).first.evaluate("""node => {
            const box = node.getBoundingClientRect();
            const style = getComputedStyle(node);
            return {width: Math.round(box.width), height: Math.round(box.height),
                    visibility: style.visibility, display: style.display,
                    rendered: box.width > 0 && box.height > 0 && style.visibility !== 'hidden'
                              && style.display !== 'none'};
        }""")
        path = self.shots / name
        page.screenshot(path=str(path), full_page=True)
        return {"path": str(path), "bytes": path.stat().st_size if path.exists() else 0,
                "size": png_size(path), "full_page": True, "target": selector, "focus": proof,
                "labels_visible": proof["rendered"]}


# -------------------------------------------------------------------------------- browser work

INSPECTOR = ".panel.inspector"
PANEL = f"{INSPECTOR} details.notion-notes"
BODY = f"{PANEL} > .notion-notes-body"
ACCEPTED = f"{BODY} > .notion-notes-text"
DIAGNOSTIC = f"{PANEL} .notion-notes-diagnostic"
HISTORY = f"{PANEL} details.notion-notes-history"
REVISIONS = f"{HISTORY} .notion-notes-revisions > li"


def open_app(page, fx: NotesFixture, workspace_name: str) -> None:
    page.goto(fx.origin, wait_until="load", timeout=45000)
    page.locator("select#workspace").wait_for(timeout=30000)
    select_workspace(page, workspace_name)


def select_workspace(page, name: str) -> None:
    page.locator("select#workspace").select_option(label=name)
    page.wait_for_timeout(600)


def open_run(page, run_id: str) -> None:
    """Real App navigation: click the run row and wait for that run's inspector."""
    page.locator("button.run-row", has_text=run_id[:16]).first.click()
    page.locator(f"{INSPECTOR} .panel-head .eyebrow", has_text=run_id).wait_for(timeout=20000)


def close_inspector(page) -> None:
    page.get_by_role("button", name="Close run inspector").click()
    page.locator(INSPECTOR).wait_for(state="detached", timeout=10000)


def expand(page) -> None:
    page.locator(PANEL).evaluate("node => { node.open = true; }")


def expand_history(page) -> None:
    page.locator(HISTORY).evaluate("node => { node.open = true; }")


def panel_open(page) -> bool:
    return bool(page.locator(PANEL).evaluate("node => node.open"))


def history_open(page) -> bool:
    return bool(page.locator(HISTORY).evaluate("node => node.open"))


def open_notes_panel(page) -> bool:
    """The user's own way back in: a real click on the panel's summary when it is closed.

    A programmatic DOM read (or a JS ``open = true`` on a nested disclosure) passes on a collapsed
    panel whose content is never rendered, so anything that has to be *seen* - above all a
    screenshot - opens the panel the way a person would instead of relying on that."""
    if not panel_open(page):
        page.locator(f"{PANEL} > summary").first.click()
        page.locator(f"{PANEL} > summary").first.wait_for(state="visible", timeout=5000)
    return panel_open(page)


def summary_text(page) -> str:
    return page.locator(f"{PANEL} > summary").inner_text()


def wait_notes(page, needle: str = "", timeout: float = 25000) -> str:
    """Wait for the panel and the cached state it renders; never sample the DOM once and hope."""
    deadline = time.monotonic() + timeout / 1000
    summary = ""
    while time.monotonic() < deadline:
        locator = page.locator(f"{PANEL} > summary")
        if locator.count():
            summary = locator.inner_text()
            if not needle or needle.lower() in summary.lower():
                break
        page.wait_for_timeout(150)
    return summary


def notes_body(page, needle: str = "import state", timeout: float = 15000) -> str:
    """Expand the collapsed section and return its text once the status grid is rendered."""
    expand(page)
    deadline = time.monotonic() + timeout / 1000
    text = ""
    while time.monotonic() < deadline:
        text = page.locator(BODY).inner_text()
        if needle.lower() in text.lower():
            return text
        page.wait_for_timeout(100)
    return text


def wait_body_text(page, needle: str, timeout: float = 15000) -> str:
    deadline = time.monotonic() + timeout / 1000
    text = ""
    while time.monotonic() < deadline:
        text = page.locator(BODY).inner_text()
        if needle.lower() in text.lower():
            return text
        page.wait_for_timeout(150)
    return text


def focus_panel(page, target: str | None = None, attempts: int = 8) -> dict:
    """Scroll a labelled part of the notes panel into view and report whether it is really on
    screen, so every screenshot carries the labels it is supposed to prove. Retried because a
    collapse or a viewport change can reflow the document under the requested position."""
    selector = target or f"{PANEL} > summary"
    locator = page.locator(selector).first
    box = None
    viewport = page.viewport_size or {"width": 0, "height": 0}
    for _ in range(attempts):
        locator.evaluate("node => node.scrollIntoView({block:'center',behavior:'instant'})")
        page.wait_for_timeout(200)
        box = locator.bounding_box()
        viewport = page.viewport_size or viewport
        if box and box["width"] > 0 and box["y"] >= 0 \
                and box["y"] + min(box["height"] or 0, 40) <= viewport["height"]:
            break
    visible = bool(box and box["width"] > 0 and box["y"] >= 0
                   and box["y"] + min(box["height"] or 0, 40) <= viewport["height"])
    return {"target": selector, "box": box, "viewport": viewport, "visible": visible}


def shot_panel(browser: Browser, page, name: str, *, width: int, height: int,
               target: str | None = None) -> dict:
    """One viewport screenshot whose subject is asserted to be visible when it was taken."""
    focus = focus_panel(page, target)
    shot = browser.shot(page, name, width=width, height=height)
    shot["focus"] = focus
    shot["labels_visible"] = focus["visible"]
    return shot


def wait_notion_area(page, timeout: float = 20) -> None:
    """Let the pre-existing mirror/log panels finish their own reads before sampling the area."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if page.locator(f"{INSPECTOR} details.notion-logs").count() == 1:
            return
        page.wait_for_timeout(150)


def alert_layouts(page) -> list[dict]:
    """Every alert's own geometry: the shared ``.alert`` style gives its single text span
    ``flex:1``, so a second span (or a bare text node) in the row collapses the message into a
    one-word-wide column. Measure it instead of trusting the markup."""
    return bounded_js(page, """(selector) => Array.from(
        document.querySelectorAll(selector + ' .alert')).map(alert => {
        const box = alert.getBoundingClientRect();
        const spans = Array.from(alert.children).filter(node => node.tagName === 'SPAN');
        return {className: alert.className, width: Math.round(box.width),
                height: Math.round(box.height), spans: spans.length,
                span_widths: spans.map(span => Math.round(span.getBoundingClientRect().width)),
                text: (alert.textContent || '').slice(0, 400)};
    })""", PANEL, label="layout.alert")


def alerts_are_readable(layouts: list[dict]) -> bool:
    """No alert message may be squeezed into a sliver of its own box."""
    return all(alert["width"] > 0 and alert["height"] <= 160
               and alert["span_widths"]
               and min(alert["span_widths"]) >= 0.3 * alert["width"] for alert in layouts) \
        if layouts else False


def notes_layout(page) -> dict:
    """Where the notes panel actually sits, and whether the collapse contract holds."""
    return bounded_js(page, """(selector) => {
        const inspector = document.querySelector(selector);
        const panel = inspector ? inspector.querySelector('details.notion-notes') : null;
        const mirror = inspector ? inspector.querySelector('section.notion-panel') : null;
        const history = panel ? panel.querySelector('details.notion-notes-history') : null;
        return {panels: inspector ? inspector.querySelectorAll('details.notion-notes').length : 0,
                document_panels: document.querySelectorAll('details.notion-notes').length,
                inside_inspector: Boolean(panel),
                inside_mirror_panel: Boolean(mirror && panel && mirror.contains(panel)),
                after_mirror_panel: Boolean(mirror && panel &&
                    (mirror.compareDocumentPosition(panel) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0),
                open: panel ? panel.open : null,
                history_open: history ? history.open : null,
                history_count: panel ? panel.querySelectorAll('details.notion-notes-history').length : 0,
                log_panels: inspector ? inspector.querySelectorAll('details.notion-logs').length : 0};
    }""", INSPECTOR, label="layout.notes")


def text_layout(page) -> dict:
    """Rendered geometry of the accepted text: it must wrap, never widen the layout."""
    return bounded_js(page, """(selector) => {
        const nodes = document.querySelectorAll(selector);
        const node = nodes[0];
        return {count: nodes.length,
                scrollWidth: node ? node.scrollWidth : null,
                clientWidth: node ? node.clientWidth : null,
                inner_media: document.querySelectorAll(
                    'details.notion-notes .notion-notes-text img, details.notion-notes .notion-notes-text script')
                    .length,
                document_scroll: document.documentElement.scrollWidth,
                document_client: document.documentElement.clientWidth};
    }""", ACCEPTED, label="layout.text")


def notes_gets(entries: list[dict], run_id: str, suffix: str = "") -> list[dict]:
    tail = f"/runs/{run_id}/notion/notes{suffix}"
    return [row for row in entries if row["method"] == "GET" and row["path"].split("?")[0].endswith(tail)]


def refresh_posts(entries: list[dict], run_id: str) -> list[dict]:
    tail = f"/runs/{run_id}/notion/notes/refresh"
    return [row for row in entries if row["method"] == "POST" and row["path"].split("?")[0].endswith(tail)]


def notes_traffic(entries: list[dict], run_id: str) -> list[dict]:
    """Every request this feature can issue for one run: status, history or refresh."""
    marker = f"/runs/{run_id}/notion/notes"
    return [row for row in entries if marker in row["path"].split("?")[0]]


def path_histogram(entries: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in entries:
        key = f"{row['method']} {row['path'].split('?')[0]}"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1])[:8])


def poll_is_bounded(span: dict) -> bool:
    """The panel's refresh poll: one read per ~3s, a final read squeezed to the 60s deadline,
    never a busy loop, never more than a bounded number of reads."""
    gaps = span["gaps"]
    return (2 <= span["count"] <= 22 and span["span"] <= 62
            and all(1.0 <= gap <= 4.0 for gap in gaps)
            and sum(1 for gap in gaps if gap < 2.5) <= 1)


def cached_read_span(browser: Browser, run_id: str, *, since: float = 0.0) -> dict:
    """When the browser itself issued the cached reads, straight from the browser's own log."""
    rows = [row for row in browser.request_log if row["method"] == "GET"
            and row["url"].split("?")[0].endswith(f"/runs/{run_id}/notion/notes")
            and row["started_wall"] >= since]
    if len(rows) < 2:
        return {"count": len(rows), "span": 0.0, "gaps": []}
    ordered = sorted(row["started_wall"] for row in rows)
    gaps = [round(b - a, 2) for a, b in zip(ordered, ordered[1:])]
    return {"count": len(rows), "span": round(ordered[-1] - ordered[0], 2), "gaps": gaps}


def external_hosts(browser: Browser) -> list[str]:
    hosts = set()
    for row in browser.request_log:
        host = re.sub(r"^https?://", "", row["url"]).split("/")[0]
        if not host.startswith("127.0.0.1:"):
            hosts.add(host)
    return sorted(hosts)


def scoped_notes(fx: NotesFixture, workspace_id: str, run_id: str, login: str) -> tuple[int, dict]:
    return http_json(fx.origin, f"/v1/workspaces/{workspace_id}/runs/{run_id}/notion/notes",
                     headers={"X-QA-Actor": login})


def open_notes_page(browser: Browser, fx: NotesFixture, workspace_name: str, run_id: str,
                    *, login: str | None = None, width: int = 1440, height: int = 1000,
                    ready: str = ""):
    """One page showing the selected run's notes panel, expanded and settled."""
    page = browser.page(width=width, height=height)
    if login:
        page.set_extra_http_headers({"X-QA-Actor": login})
    open_app(page, fx, workspace_name)
    open_run(page, run_id)
    wait_notes(page, ready)
    notes_body(page)
    return page


# -- focused evidence helpers for the four reviewed findings

def browser_notes_gets(browser: Browser, run_id: str, suffix: str = "") -> list[dict]:
    """Browser-side rows for this feature; the URL keeps the query string the panel really sent."""
    tail = f"/runs/{run_id}/notion/notes{suffix}"
    return [row for row in browser.request_log if row["method"] == "GET"
            and urlsplit(row["url"]).path.endswith(tail)]


def browser_refresh_posts(browser: Browser, run_id: str) -> list[dict]:
    tail = f"/runs/{run_id}/notion/notes/refresh"
    return [row for row in browser.request_log if row["method"] == "POST"
            and urlsplit(row["url"]).path.endswith(tail)]


def query_of(row: dict) -> dict:
    return dict(parse_qsl(urlsplit(row["url"]).query))


def server_gets(fx: NotesFixture, run_id: str, suffix: str = "") -> list[dict]:
    """Server-side rows: the authoritative answer to "did this request reach the app"."""
    return notes_gets(access_entries(fx.access_log), run_id, suffix)


def parse_query(row: dict) -> dict:
    """The query the *server* logged, so a cursor assertion never depends on the browser only."""
    _, _, query = row["path"].partition("?")
    return dict(parse_qsl(query))


def revision_rows(page) -> list[str]:
    return bounded_js(page, """(selector) => Array.from(document.querySelectorAll(selector))
        .map(node => { const strong = node.querySelector('strong');
                       return strong ? strong.textContent.trim() : '?'; })""", REVISIONS,
                      label="history.revision_rows")


def wait_history_rows(page, count: int, timeout: float = 20000) -> list[str]:
    end = time.monotonic() + timeout / 1000          # milliseconds, like every other wait here
    rows = revision_rows(page)
    while time.monotonic() < end and len(rows) < count:
        page.wait_for_timeout(120)
        rows = revision_rows(page)
    return rows


def history_ui(page) -> dict:
    """Everything the history disclosure currently shows, read from the live DOM."""
    return bounded_js(page, """() => {
        const scope = document.querySelector('details.notion-notes-history');
        // A panel that was just remounted for a new actor legitimately has no history disclosure
        // yet, so the absent case returns the same shape with empty defaults instead of a partial
        // dict: callers then fail a named check on the real state rather than raising KeyError.
        if (!scope) return {present: false, open: false, rows: 0, button: null,
                            button_disabled: null, busy: false, summary: null, notes: []};
        const button = scope.querySelector('.notion-actions button');
        const label = button ? button.textContent.trim() : null;
        return {present: true, open: scope.open,
                rows: scope.querySelectorAll('.notion-notes-revisions > li').length,
                button: label, button_disabled: button ? button.disabled : null,
                busy: Boolean(label && /Loading/.test(label)),
                summary: scope.querySelector('summary') ? scope.querySelector('summary').textContent.trim() : null,
                notes: Array.from(scope.querySelectorAll(':scope > .notion-notes-body > p.notion-note'))
                    .map(node => node.textContent.trim())};
    }""", label="history.ui")


def load_more_same_frame(page, times: int = 2) -> int:
    """Dispatch N clicks on the load-more control inside one frame, exactly as a fast user would."""
    return bounded_js(page, """(count) => {
        const button = document.querySelector('details.notion-notes-history .notion-actions button');
        if (!button) return 0;
        for (let index = 0; index < count; index += 1) button.click();
        return count;
    }""", times, label="history.load_more_same_frame")


def click_load_more(page, timeout: float = 5000) -> bool:
    """Click the load-next control if it is really there; report whether it could be clicked.

    Returning a boolean instead of throwing keeps a missing control a recorded failure of the check
    that asked for it rather than an aborted run.
    """
    end = time.time() + timeout / 1000
    while time.time() < end:
        clicked = bounded_js(page, """() => {
            const button = document.querySelector('details.notion-notes-history .notion-actions button');
            if (!button || button.disabled) return false;
            button.click();
            return true;
        }""", label="history.click_load_more")
        if clicked:
            return True
        page.wait_for_timeout(120)
    return False


def click_topbar_refresh(page) -> None:
    """The real App control that re-reads `/v1/me`, i.e. re-reads *who is signed in*."""
    page.locator(".topbar .top-actions button").first.click()


def rail_actor(page) -> str:
    return page.locator(".rail-footer span").first.inner_text().strip()


def wait_rail_actor(page, login: str, timeout: float = 25000) -> dict:
    expected = f"tailscale:{login}"
    end = time.monotonic() + timeout / 1000          # was seconds: a 25 s bound lasted ~7 hours
    seen = rail_actor(page)
    while time.monotonic() < end and seen != expected:
        page.wait_for_timeout(150)
        seen = rail_actor(page)
    return {"expected": expected, "seen": seen, "match": seen == expected}


def scoped_view(fx: NotesFixture, workspace_id: str, login: str) -> dict:
    """The real server's view of one actor: their workspace role plus their scoped capabilities."""
    status, body = http_json(fx.origin, f"/v1/workspaces/{workspace_id}/accounts",
                             headers={"X-QA-Actor": login})
    _, workspaces = http_json(fx.origin, "/v1/workspaces", headers={"X-QA-Actor": login})
    role = next((row.get("role") for row in workspaces or [] if row.get("id") == workspace_id), None)
    return {"status": status, "role": role, "capabilities": (body or {}).get("capabilities")}


def retain_screenshots(receipt: Receipt, shots: list[dict]) -> None:
    receipt.evidence["screenshots"] = [shot for shot in shots if shot]


def start_state_sampling(page) -> None:
    """Record, every animation frame, what the notes panel really shows and which DOM node shows it.

    The node identity is what distinguishes "the panel was remounted for the new actor" from "the
    panel kept its state and was re-rendered", and the row count is what a flash of the previous
    actor's list would show up as.
    """
    bounded_js(page, """() => {
        window.__qaSamples = [];
        window.__qaNodeSeq = 0;
        const started = performance.now();
        const tick = () => {
            const panel = document.querySelector('details.notion-notes');
            const history = document.querySelector('details.notion-notes-history');
            const rail = document.querySelector('.rail-footer span');
            if (panel && !panel.__qaId) panel.__qaId = ++window.__qaNodeSeq;
            window.__qaSamples.push({
                t: Math.round(performance.now()),
                rail: rail ? rail.textContent.trim() : null,
                rows: history ? history.querySelectorAll('.notion-notes-revisions > li').length : -1,
                open: history ? history.open : null,
                node: panel ? panel.__qaId : null,
                present: Boolean(panel)});
            if (window.__qaSamples.length > 900)
                window.__qaSamples.splice(0, window.__qaSamples.length - 900);
            // A scenario that aborts before stopping the sampler must not leave a frame loop running
            // for the life of the page: it self-cancels, and the array above stays bounded.
            window.__qaRaf = performance.now() - started < 60000
                ? requestAnimationFrame(tick) : null;
        };
        tick();
    }""", label="actor.start_state_sampling")


def stop_state_sampling(page) -> list[dict]:
    return bounded_js(page, """() => { if (window.__qaRaf) cancelAnimationFrame(window.__qaRaf);
        return window.__qaSamples || []; }""", label="actor.stop_state_sampling")


# ---------------------------------------------------------------------------------- scenarios

def scenario_complete(shots: Path) -> Receipt:
    """Real imports of a complete value (incl. a revert) rendered, escaped and wrapped."""
    receipt = start_receipt("complete")
    with fixture("complete", actor_login=COORDINATOR, receipt=receipt,
                 workspaces=("shared",)) as fx:
        receipt.evidence.update(fx.evidence())
        shared = fx.workspaces["shared"]
        text_run = fx.add_run("text")
        empty_run = fx.add_run("empty")
        paging_run = fx.add_run("paging")

        # --- the real service records the history the panel will show (four observations)
        for value in (REVERT_TEXT, "second human note", REVERT_TEXT, LONG_TEXT):
            fx.import_once("text", text=value)
        fx.import_once("empty", text="")
        for index in range(1, 22):
            fx.import_once("paging", text=f"observed page revision {index}")
        rows = fx.revisions("text")
        receipt.equal("complete.real_revision_count", len(rows), 4)
        receipt.check("complete.real_sources",
                      [row["source"] for row in rows] == ["text", "text", "text", "text"],
                      [row["source"] for row in rows])
        receipt.check("complete.genuine_revert_recorded",
                      rows[0]["text"] == rows[2]["text"] == REVERT_TEXT and rows[1]["text"] != REVERT_TEXT,
                      [row["text"][:24] for row in rows])
        receipt.check("complete.accepted_value_is_the_full_8000_char_text",
                      rows[3]["text"] == LONG_TEXT and rows[3]["text_chars"] == MAX_NOTES_CHARS
                      and bool(rows[3]["complete"]), {"chars": rows[3]["text_chars"],
                                                      "complete": rows[3]["complete"]})
        receipt.check("complete.empty_run_is_an_accepted_empty_revision",
                      [(row["source"], bool(row["complete"]), row["text"])
                       for row in fx.revisions("empty")] == [("empty", True, "")],
                      fx.revisions("empty"))
        state = fx.state_row("text")
        receipt.equal("complete.state_row_is_imported", state.get("state"), "IMPORTED")

        # --- the cached API projection, read directly with the real identity
        status, body = scoped_notes(fx, shared, text_run, COORDINATOR)
        receipt.equal("complete.api_status_200", status, 200)
        receipt.equal("complete.api_accepted_revision", body.get("current_revision"), 4)
        receipt.equal("complete.api_author_is_unknown", body.get("notes_author"), "unknown")
        receipt.equal("complete.api_source", body.get("current_source"), "text")
        receipt.check("complete.api_carries_the_stored_text", body.get("current_text") == LONG_TEXT,
                      {"chars": body.get("current_chars")})
        receipt.check("complete.api_projection_has_no_digest_or_url",
                      not {"current_digest", "baseline_platform_revision", "page_url"} & set(body),
                      sorted(body)[:8])

        reads_before = len(fx.transport.read_calls)
        digest_before = fx.notes_digest("text")
        execution_before = fx.logs_digest("text")
        paging_digest_before = fx.notes_digest("paging")

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            dialogs: list[str] = []
            page = browser.page(width=1440, height=1000)
            page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
            open_app(page, fx, SHARED[0])
            open_run(page, text_run)
            summary = wait_notes(page, "accepted rev #4")
            wait_notion_area(page)
            layout = notes_layout(page)
            receipt.evidence["layout"] = layout
            receipt.check("complete.panel_is_a_single_section_in_the_run_inspector",
                          layout["panels"] == 1 and layout["document_panels"] == 1
                          and layout["inside_inspector"], layout)
            receipt.check("complete.panel_sits_next_to_the_mirror_panel_not_inside_it",
                          layout["after_mirror_panel"] and not layout["inside_mirror_panel"]
                          and layout["log_panels"] == 1, layout)
            receipt.check("complete.collapsed_by_default", panel_open(page) is False, layout)
            receipt.check("complete.collapsed_summary_is_honest",
                          "accepted rev #4" in summary and "author unknown" in summary
                          and "last attempt" in summary, summary[:180])
            receipt.check("complete.history_collapsed_before_any_disclosure",
                          layout["history_open"] is False and layout["history_count"] == 1, layout)

            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("complete.expanded_shows_cached_state_and_source",
                          "import state" in lowered and "imported" in lowered
                          and "accepted revision" in lowered and "#4 · complete" in lowered, lowered[:220])
            receipt.check("complete.author_unknown_and_editor_labelled",
                          "unknown · never inferred" in lowered
                          and f"page editor (not the notes author): {PAGE_EDITOR}" in lowered, lowered[:400])
            receipt.check("complete.last_attempt_is_not_claimed_as_the_import_time",
                          "latest provider attempt, not the last complete import" in lowered, lowered[:400])
            receipt.check("complete.no_notion_contact_claim",
                          "does not contact notion" in lowered, lowered[:200])

            rendered = page.locator(ACCEPTED).text_content()
            receipt.check("complete.accepted_text_is_the_stored_value_byte_for_byte",
                          rendered == LONG_TEXT, {"rendered": len(rendered or ""), "chars": MAX_NOTES_CHARS})
            receipt.check("complete.xss_payload_is_literal_text_not_markup",
                          page.locator(f"{PANEL} .notion-notes-text img").count() == 0
                          and page.locator(f"{PANEL} .notion-notes-text script").count() == 0
                          and page.locator(f"{PANEL} .notion-notes-text b").count() == 0
                          and (rendered or "").startswith("<img src=x onerror="), {})
            receipt.check("complete.no_dialog_was_opened", dialogs == [], dialogs[:2])
            receipt.check("complete.no_console_or_page_errors",
                          browser.console_errors == [] and browser.page_errors == [],
                          {"console": browser.console_errors[:2], "page": browser.page_errors[:2]})

            geometry = text_layout(page)
            receipt.evidence["text_geometry_1440"] = geometry
            receipt.check("complete.text_wraps_instead_of_widening_1440",
                          geometry["count"] == 1 and geometry["inner_media"] == 0
                          and geometry["scrollWidth"] <= geometry["clientWidth"] + 1
                          and geometry["document_scroll"] <= geometry["document_client"], geometry)
            overflow = horizontal_overflow(page)
            receipt.check("complete.no_horizontal_overflow_1440",
                          overflow["scroll"] <= overflow["client"], overflow)
            receipt.check("complete.no_nan_or_undefined",
                          no_nan_or_undefined(page) == {"nan": False, "undefined": False},
                          no_nan_or_undefined(page))
            shots_index = [shot_panel(browser, page, "notes-complete-expanded-1440x1000.png",
                                      width=1440, height=1000)]
            page.set_viewport_size({"width": 1366, "height": 900})
            page.wait_for_timeout(400)
            geometry_1366 = text_layout(page)
            overflow_1366 = horizontal_overflow(page)
            receipt.evidence["text_geometry_1366"] = geometry_1366
            receipt.check("complete.text_wraps_instead_of_widening_1366",
                          geometry_1366["scrollWidth"] <= geometry_1366["clientWidth"] + 1
                          and overflow_1366["scroll"] <= overflow_1366["client"], geometry_1366)
            shots_index.append(shot_panel(browser, page, "notes-complete-expanded-1366x900.png",
                                          width=1366, height=900))
            shots_index.append(browser.shot_full(page, "notes-complete-expanded-1366x900-full.png"))
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            page.wait_for_timeout(250)
            shots_index.append(shot_panel(browser, page, "notes-complete-collapsed-1440x1000.png",
                                          width=1440, height=1000))

            # --- disclosure-driven history: bounded, chronological, source-labelled, revert kept
            note_gets_before = len(notes_gets(access_entries(fx.access_log), text_run))
            history_gets_before = len(notes_gets(access_entries(fx.access_log), text_run, "/history"))
            page.locator(PANEL).evaluate("node => { node.open = true; }")
            expand_history(page)
            history_text = ""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if page.locator(REVISIONS).count() >= 4:
                    history_text = page.locator(HISTORY).inner_text()
                    break
                page.wait_for_timeout(150)
            entries = access_entries(fx.access_log)
            history_gets = notes_gets(entries, text_run, "/history")
            receipt.check("complete.history_disclosure_issued_exactly_one_bounded_page",
                          len(history_gets) - history_gets_before == 1
                          and history_gets[-1]["path"].endswith("after_revision=0&limit=20")
                          if history_gets else False,
                          [row["path"] for row in history_gets][:3])
            revision_texts = page.locator(REVISIONS).all_inner_texts()
            receipt.check("complete.history_is_chronological_and_source_labelled",
                          len(revision_texts) == 4
                          and all(f"#{index+1}" in revision_texts[index] for index in range(4))
                          and all("text · complete" in item for item in revision_texts), revision_texts[:2])
            receipt.check("complete.history_keeps_the_genuine_revert",
                          REVERT_TEXT in revision_texts[0] and REVERT_TEXT in revision_texts[2]
                          and "second human note" in revision_texts[1], {})
            receipt.check("complete.history_shows_the_full_accepted_value",
                          revision_texts[3].count("L") > 1000, {"chars": len(revision_texts[3])})
            receipt.check("complete.no_load_more_offered_for_a_partial_page",
                          page.locator(f"{HISTORY} .notion-actions button").count() == 0, {})
            shots_index.append(shot_panel(browser, page, "notes-history-expanded-1440x1000.png",
                                          width=1440, height=1000,
                                          target=f"{HISTORY} > summary"))
            receipt.evidence["screenshots"] = shots_index

            # --- expanding and reading is free: no provider call, no job, no write, no timer
            receipt.check("complete.expanding_called_no_provider",
                          len(fx.transport.read_calls) == reads_before,
                          {"before": reads_before, "after": len(fx.transport.read_calls)})
            receipt.check("complete.reading_wrote_nothing",
                          fx.notes_digest("text") == digest_before
                          and fx.logs_digest("text") == execution_before, {})
            receipt.check("complete.reading_queued_no_job",
                          len(fx.notes_jobs()) == 26, {"jobs": len(fx.notes_jobs())})
            idle_before = len(notes_gets(access_entries(fx.access_log), text_run))
            page.wait_for_timeout(6000)
            idle_after = len(notes_gets(access_entries(fx.access_log), text_run))
            receipt.check("complete.no_timer_while_idle_or_collapsed", idle_after == idle_before,
                          {"before": idle_before, "after": idle_after})
            receipt.check("complete.notes_reads_stay_on_the_owned_origin",
                          external_hosts(browser) == [], external_hosts(browser))

            # --- bounded paging: Load more must use the API's own after_revision
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            open_run(page, empty_run)
            wait_notes(page, "accepted empty")
            body_text = notes_body(page)
            receipt.check("complete.accepted_empty_is_not_missing_or_never_imported",
                          "present and empty" in body_text.lower()
                          and "not a missing property and not a failed import" in body_text.lower()
                          and "nothing has been imported for this run yet" not in body_text.lower(),
                          body_text[:260])
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            open_run(page, paging_run)
            wait_notes(page, "accepted rev #21")
            notes_body(page)
            expand_history(page)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and page.locator(REVISIONS).count() < 20:
                page.wait_for_timeout(150)
            first_page = page.locator(REVISIONS).count()
            paging_gets_before = len(notes_gets(access_entries(fx.access_log), paging_run, "/history"))
            receipt.check("complete.history_first_page_is_bounded_to_20", first_page == 20,
                          {"rows": first_page})
            receipt.check("complete.load_more_is_offered_while_a_full_page_returned",
                          page.locator(f"{HISTORY} .notion-actions button", has_text="Load next revisions")
                          .count() == 1
                          and not page.locator(f"{HISTORY} .notion-actions button").is_disabled(),
                          {"label": history_ui(page)["button"]})
            page.locator(f"{HISTORY} .notion-actions button").click()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and page.locator(REVISIONS).count() < 21:
                page.wait_for_timeout(150)
            paging_entries = access_entries(fx.access_log)
            paging_gets = notes_gets(paging_entries, paging_run, "/history")
            receipt.check("complete.load_more_pages_with_the_api_after_revision",
                          len(paging_gets) - paging_gets_before == 1
                          and paging_gets[-1]["path"].endswith("after_revision=20&limit=20"),
                          [row["path"] for row in paging_gets][-2:])
            receipt.check("complete.all_revisions_loaded_once_in_order",
                          page.locator(REVISIONS).count() == 21
                          and "observed page revision 21" in page.locator(REVISIONS).all_inner_texts()[-1],
                          {"rows": page.locator(REVISIONS).count()})
            receipt.check("complete.load_more_retires_when_the_history_is_exhausted",
                          page.locator(f"{HISTORY} .notion-actions button").count() == 0, {})
            receipt.check("complete.paging_called_no_provider_and_wrote_nothing",
                          len(fx.transport.read_calls) == reads_before
                          and fx.notes_digest("paging") == paging_digest_before,
                          {"reads": len(fx.transport.read_calls)})
    return receipt


def scenario_attention(shots: Path) -> Receipt:
    """Partial, missing, never-imported, disabled and provider-outage states, each labelled."""
    receipt = start_receipt("attention")
    with fixture("attention", actor_login=COORDINATOR, receipt=receipt, workspaces=("shared",),
                 off_workspace=True) as fx:
        receipt.evidence.update(fx.evidence())
        partial_run = fx.add_run("partial")
        missing_run = fx.add_run("missing")
        never_run = fx.add_run("never")
        outage_run = fx.add_run("outage")

        fx.import_once("partial", text="accepted baseline text")
        fx.import_once("partial", text="a truncated tail of the value", mentions=25,
                       provider_complete=False, provider_incomplete_reason="NOTION_NOTES_MENTION_LIMIT")
        fx.import_once("missing", present=False)
        fx.import_once("outage", text="value that must survive an outage")
        fx.fail_once("outage", behavior="forbidden")
        receipt.equal("attention.partial_state", fx.state_row("partial").get("state"), "STALE")
        receipt.equal("attention.missing_category", fx.state_row("missing").get("error_category"),
                      "NOTION_NOTES_PROPERTY_MISSING")
        receipt.equal("attention.never_has_no_state_row", fx.state_row("never"), {})
        receipt.equal("attention.outage_category", fx.state_row("outage").get("error_category"),
                      "NOTION_FORBIDDEN")
        receipt.check("attention.outage_kept_the_accepted_revision",
                      fx.state_row("outage").get("current_revision") == 1
                      and fx.revisions("outage")[0]["text"] == "value that must survive an outage", {})
        receipt.check("attention.partial_never_replaced_the_accepted_revision",
                      fx.revisions("partial")[-1]["text"] == "a truncated tail of the value"
                      and fx.state_row("partial").get("current_revision") == 1, fx.state_row("partial"))

        reads_before = len(fx.transport.read_calls)
        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)

            # --- partial: the accepted value stays, the diagnostic is separately labelled
            open_app(page, fx, SHARED[0])
            open_run(page, partial_run)
            wait_notes(page, "diagnostic #2")
            summary = summary_text(page)
            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("attention.partial_summary_names_both_values",
                          "accepted rev #1" in summary and "diagnostic #2" in summary, summary[:180])
            receipt.check("attention.partial_keeps_the_accepted_text",
                          page.locator(ACCEPTED).text_content() == "accepted baseline text", {})
            receipt.check("attention.diagnostic_is_separately_labelled_and_bounded",
                          "current diagnostic · revision #2" in lowered
                          and "does not replace the accepted text" in lowered
                          and page.locator(f"{DIAGNOSTIC} .notion-notes-partial").text_content()
                          == "a truncated tail of the value", {})
            receipt.check("attention.diagnostic_reason_is_named",
                          "inline mention limit" in lowered, lowered[:400])
            receipt.check("attention.partial_state_label_is_not_success",
                          "accepted value kept" in lowered and "imported · rev" not in lowered, {})
            shots = [shot_panel(browser, page, "notes-partial-diagnostic-1366x900.png",
                                width=1366, height=900, target=DIAGNOSTIC)]

            # --- missing property: a labelled refusal, never a false empty import
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            open_run(page, missing_run)
            wait_notes(page, "needs a person")
            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("attention.missing_property_is_named_with_its_action",
                          "has no notes property" in lowered
                          and "add a rich-text notes property to this run's notion page, then refresh"
                          in lowered and "notion_notes_property_missing" in lowered, lowered[:400])
            receipt.check("attention.missing_property_is_not_an_empty_or_synced_value",
                          "needs a person" in lowered and "accepted revision\nnone recorded" in lowered
                          and "imported · rev" not in lowered and "present and empty" not in lowered
                          and "no accepted revision is recorded for this run" in lowered
                          and "never becomes an accepted value" in lowered, lowered[:400])
            receipt.check("attention.missing_property_has_no_accepted_text_node",
                          page.locator(ACCEPTED).count() == 0, {})
            missing_alerts = alert_layouts(page)
            receipt.check("attention.missing_property_alert_is_readable",
                          alerts_are_readable(missing_alerts), missing_alerts)
            shots.append(shot_panel(browser, page, "notes-missing-property-1366x900.png",
                                    width=1366, height=900))

            # --- never imported vs accepted empty, on the same workspace
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            open_run(page, never_run)
            wait_notes(page, "never imported")
            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("attention.never_imported_is_a_genuine_empty_state",
                          "never imported for this run" in summary_text(page).lower()
                          and "nothing has been imported for this run yet" in lowered
                          and "must already be acknowledged in the run mirror" in lowered, lowered[:300])
            receipt.check("attention.never_imported_offers_the_owner_action",
                          page.locator(f"{PANEL} .notion-owner-controls button").count() >= 1, {})
            shots.append(shot_panel(browser, page, "notes-never-imported-1366x900.png",
                                    width=1366, height=900))

            # --- provider outage: the required action is visible and the old text survives
            page.locator(PANEL).evaluate("node => { node.open = false; }")
            open_run(page, outage_run)
            wait_notes(page, "needs a person")
            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("attention.outage_shows_the_required_action",
                          "the notion integration cannot read this page" in lowered
                          and "notion_forbidden" in lowered, lowered[:400])
            receipt.check("attention.outage_preserved_the_accepted_text",
                          page.locator(ACCEPTED).text_content() == "value that must survive an outage"
                          and "grant the integration read access to this data source" in lowered, {})
            outage_alerts = alert_layouts(page)
            receipt.check("attention.outage_alert_is_readable_not_a_squeezed_column",
                          alerts_are_readable(outage_alerts) and outage_alerts, outage_alerts)
            receipt.check("attention.outage_alert_keeps_message_action_and_category_together",
                          len(outage_alerts) == 1 and "notion_forbidden" in outage_alerts[0]["text"].lower()
                          and "grant the integration read access" in outage_alerts[0]["text"].lower(),
                          outage_alerts)
            shots.append(shot_panel(browser, page, "notes-outage-error-1366x900.png",
                                    width=1366, height=900, target=f"{PANEL} .alert"))

            # --- binding disabled: an honest off state with the existing owner action
            select_workspace(page, OFF[0])
            open_run(page, fx.runs["off"])
            wait_notes(page, "import is disabled")
            body_text = notes_body(page)
            lowered = body_text.lower()
            receipt.check("attention.disabled_binding_is_off_not_empty",
                          "off · binding disabled" in lowered and "is off because" in lowered
                          and "initialize the run collection" in lowered, lowered[:320])
            receipt.check("attention.disabled_binding_control_is_not_offered_as_usable",
                          page.locator(f"{PANEL} .notion-owner-controls button").first.is_disabled(), {})
            shots.append(shot_panel(browser, page, "notes-binding-off-1366x900.png",
                                    width=1366, height=900))
            receipt.evidence["screenshots"] = shots

            receipt.check("attention.reading_called_no_provider",
                          len(fx.transport.read_calls) == reads_before, {})
            receipt.check("attention.reads_stayed_on_the_owned_origin",
                          external_hosts(browser) == [], external_hosts(browser))
    return receipt


def scenario_refresh(shots: Path) -> Receipt:
    """The owner's real refresh: one durable job, one intent, then the real lane's result."""
    receipt = start_receipt("refresh")
    with fixture("refresh", actor_login=COORDINATOR, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shared = fx.workspaces["shared"]
        run_id = fx.add_run("text")
        fx.import_once("text", text="imported before the refresh")
        baseline_reads = len(fx.transport.read_calls)
        jobs_before = len(fx.notes_jobs())

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            open_app(page, fx, SHARED[0])
            open_run(page, run_id)
            wait_notes(page, "accepted rev #1")
            notes_body(page)
            receipt.check("refresh.owner_sees_the_refresh_control",
                          page.locator(f"{PANEL} .notion-owner-controls button",
                                       has_text="Refresh from Notion").is_enabled(), {})

            # --- two clicks in the *same frame*: exactly one intent may reach the server
            button = page.locator(f"{PANEL} .notion-owner-controls button", has_text="Refresh from Notion")
            button.evaluate("node => { node.click(); node.click(); }")
            visible = ""
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                visible = page.locator(BODY).inner_text()
                if "queued as" in visible.lower() or "queueing" in visible.lower():
                    break
                page.wait_for_timeout(100)
            receipt.check("refresh.immediate_busy_or_queued_feedback",
                          "queueing" in visible.lower() or "queued as" in visible.lower()
                          or button.evaluate("node => node.getAttribute('aria-busy')") == "true",
                          visible[:200])
            entry_deadline = time.monotonic() + 15
            while time.monotonic() < entry_deadline and not refresh_posts(access_entries(fx.access_log), run_id):
                page.wait_for_timeout(150)
            entries = access_entries(fx.access_log)
            posts = refresh_posts(entries, run_id)
            receipt.check("refresh.same_frame_double_click_sent_one_post",
                          [row["status"] for row in posts] == [202], [row["status"] for row in posts])
            jobs_after = fx.notes_jobs()
            receipt.equal("refresh.one_durable_job_was_created", len(jobs_after), jobs_before + 1)
            queued = fx.queued_notes_jobs(run_id)
            receipt.equal("refresh.exactly_one_job_is_owed_work", len(queued), 1)
            payload = json.loads(queued[-1]["payload"]) if queued else {}
            receipt.equal("refresh.job_names_the_selected_run", payload.get("run_id"), run_id)
            receipt.equal("refresh.job_kind", queued[-1]["kind"] if queued else None, NOTES_KIND)
            receipt.equal("refresh.job_captured_the_server_actor", payload.get("actor_id"),
                          fx.actor(COORDINATOR))
            receipt.check("refresh.job_records_the_binding_revision",
                          payload.get("binding_version") == 1, payload)
            receipt.check("refresh.job_is_pending_and_durable",
                          bool(queued) and str(queued[-1]["state"]).lower() == "pending",
                          [row["state"] for row in fx.notes_jobs()])
            receipt.equal("refresh.api_read_records_no_provider_call_during_the_click",
                          len(fx.transport.read_calls), baseline_reads)
            receipt.check("refresh.cached_state_is_pending_after_the_click",
                          fx.state_row("text").get("state") == "PENDING", fx.state_row("text"))
            shot_busy = shot_panel(browser, page, "notes-refresh-pending-owner-1440x1000.png",
                                   width=1440, height=1000)

            # --- the real lane completes the queued import while the panel polls cached state
            outcome = fx.lane_run("text", text="imported after the refresh")
            receipt.check("refresh.fixture_lane_completed_the_job", not outcome.category,
                          {"category": outcome.category})
            settled = ""
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                settled = page.locator(ACCEPTED).text_content() or ""
                if settled == "imported after the refresh":
                    break
                page.wait_for_timeout(250)
            receipt.check("refresh.panel_shows_the_new_cached_accepted_value_without_a_reload",
                          settled == "imported after the refresh", {"rendered": settled[:40]})
            receipt.check("refresh.no_second_post_was_ever_sent",
                          len(refresh_posts(access_entries(fx.access_log), run_id)) == 1, {})
            span = cached_read_span(browser, run_id)
            receipt.evidence["refresh_poll"] = span
            receipt.check("refresh.poll_is_bounded_and_at_most_3s_apart", poll_is_bounded(span), span)
            receipt.check("refresh.new_revision_and_source_are_shown",
                          "accepted rev #2" in summary_text(page)
                          and "imported after the refresh" in page.locator(ACCEPTED).text_content(), {})
            shot_done = shot_panel(browser, page, "notes-refresh-completed-owner-1440x1000.png",
                                   width=1440, height=1000)

            # --- the poll really stops once the job settled
            settled_reads = len(notes_gets(access_entries(fx.access_log), run_id))
            page.wait_for_timeout(7000)
            receipt.check("refresh.polling_stopped_after_the_job_settled",
                          len(notes_gets(access_entries(fx.access_log), run_id)) == settled_reads,
                          {"before": settled_reads,
                           "after": len(notes_gets(access_entries(fx.access_log), run_id))})

            # --- member, viewer and a workspace owner without the capability: cached reads only
            shots_index = [shot_busy, shot_done]
            cached = []
            for name, login, workspace_name, ready, shot in (
                    ("member", MEMBER, SHARED[0], "accepted rev #2", "notes-member-1366x900.png"),
                    ("viewer", VIEWER, SHARED[0], "accepted rev #2", "notes-viewer-1366x900.png"),
                    ("wsowner", WS_OWNER, OWNER_ONLY[0], "never imported",
                     "notes-wsowner-1366x900.png")):
                run_for = run_id if workspace_name == SHARED[0] else fx.runs["wsowner"]
                page_role = open_notes_page(browser, fx, workspace_name, run_for, login=login,
                                            width=1366, height=900, ready=ready)
                body_text = page_role.locator(BODY).inner_text()
                lowered = body_text.lower()
                receipt.check(f"refresh.{name}.cached_notes_are_readable",
                              ("imported after the refresh" in lowered) if run_for == run_id
                              else ("nothing has been imported for this run yet" in lowered),
                              lowered[:200])
                receipt.check(f"refresh.{name}.no_refresh_control_is_offered",
                              page_role.locator(f"{PANEL} .notion-owner-controls button").count() == 0,
                              {})
                receipt.check(f"refresh.{name}.truthful_reason_is_shown",
                              ("you own this workspace, but an import spends the shared notion "
                               "credential" in lowered) if name == "wsowner" else
                              ("only the workspace owner with the configured coordinator capability"
                               in lowered), lowered[-420:])
                shots_index.append(shot_panel(browser, page_role, shot, width=1366, height=900))
                cached.append(scoped_notes(fx, fx.workspaces["shared" if run_for == run_id else "owner"],
                                           run_for, login)[0])
                page_role.close()
            receipt.check("refresh.cached_reads_are_allowed_for_authorized_roles",
                          cached == [200, 200, 200], cached)
            receipt.evidence["screenshots"] = shots_index
            receipt.check("refresh.no_unexpected_http_status",
                          not bad_statuses(access_entries(fx.access_log)),
                          bad_statuses(access_entries(fx.access_log))[:5])
            receipt.check("refresh.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser) == [], external_hosts(browser))

        # --- direct, real-identity writes: refused by authorization, nothing durable changed
        jobs_snapshot = len(fx.notes_jobs())
        reads_snapshot = len(fx.transport.read_calls)
        for name, login in (("member", MEMBER), ("viewer", VIEWER), ("wsowner", WS_OWNER)):
            workspace_id = fx.workspaces["shared"] if login != WS_OWNER else fx.workspaces["owner"]
            run_for = run_id if login != WS_OWNER else fx.runs["wsowner"]
            path = f"/v1/workspaces/{workspace_id}/runs/{run_for}/notion/notes/refresh"
            status_plain, _ = http_json(fx.origin, path, method="POST", headers={"X-QA-Actor": login})
            receipt.equal(f"refresh.{name}.direct_post_without_origin_refused", status_plain, 403)
            status_origin, _ = http_json(fx.origin, path, method="POST",
                                         headers={"X-QA-Actor": login, "Origin": PUBLIC_URL})
            receipt.equal(f"refresh.{name}.direct_post_with_the_configured_origin_refused",
                          status_origin, 403)
        receipt.equal("refresh.refused_writes_created_no_job", len(fx.notes_jobs()), jobs_snapshot)
        receipt.equal("refresh.refused_writes_called_no_provider",
                      len(fx.transport.read_calls), reads_snapshot)
        receipt.check("refresh.refused_writes_left_the_cached_state_alone",
                      fx.state_row("text").get("state") == "IMPORTED"
                      and fx.revisions("text")[-1]["text"] == "imported after the refresh", {})
    return receipt


def scenario_fences(shots: Path) -> Receipt:
    """Held reads and writes, scope changes, a closed panel and the poll budget."""
    receipt = start_receipt("fences")
    with fixture("fences", actor_login=COORDINATOR, receipt=receipt,
                 workspaces=("shared", "other")) as fx:
        receipt.evidence.update(fx.evidence())
        shared, other = fx.workspaces["shared"], fx.workspaces["other"]
        run_a = fx.add_run("text")
        run_b = fx.add_run("empty")
        run_pending = fx.add_run("pending")
        fx.import_once("text", text="panel A accepted text")
        fx.import_once("empty", text="")
        fx.import_once("other", text="other workspace text", workspace="other")

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            open_app(page, fx, SHARED[0])

            # --- a held read for A, released only after the user moved to B
            hold = fx.hold(f"/v1/workspaces/{shared}/runs/{run_a}/notion/notes", method="GET", times=1)
            open_run(page, run_a)
            receipt.check("fences.held_read_was_genuinely_in_flight", hold["started"].wait(10), {})
            page.locator(f"{PANEL} > summary").wait_for(timeout=10000)
            open_run(page, run_b)
            wait_notes(page, "accepted empty")
            notes_body(page)
            fx.release(hold)
            page.wait_for_timeout(2500)
            body_b = page.locator(BODY).inner_text()
            receipt.check("fences.held_read_for_a_never_paints_into_b",
                          "panel A accepted text" not in body_b
                          and "present and empty" in body_b.lower(), body_b[:200])
            receipt.check("fences.held_read_was_released_not_leaked", hold["released"] is not False, hold)

            # --- A -> B -> A: the returning panel is a fresh mount with A's own state
            hold_a2 = fx.hold(f"/v1/workspaces/{shared}/runs/{run_a}/notion/notes", method="GET",
                              times=1)
            open_run(page, run_a)
            receipt.check("fences.second_hold_was_in_flight", hold_a2["started"].wait(10), {})
            open_run(page, run_b)
            wait_notes(page, "accepted empty")
            open_run(page, run_a)
            wait_notes(page, "accepted rev #1")
            notes_body(page)
            receipt.check("fences.returning_to_a_shows_a_own_text",
                          page.locator(ACCEPTED).text_content() == "panel A accepted text", {})
            receipt.check("fences.returning_to_a_did_not_flash_b_text",
                          "present and empty" not in page.locator(BODY).inner_text().lower(), {})
            fx.release(hold_a2)
            page.wait_for_timeout(2500)
            receipt.check("fences.late_response_from_the_first_a_did_not_clobber_the_second",
                          page.locator(ACCEPTED).text_content() == "panel A accepted text"
                          and not page.locator(f"{PANEL} .alert.error").count(), {})

            # --- a held POST plus the panel's own poll, interrupted by a run change
            hold_post = fx.hold(f"/v1/workspaces/{shared}/runs/{run_pending}/notion/notes/refresh",
                                method="POST", times=1)
            open_run(page, run_pending)
            wait_notes(page, "never imported")
            notes_body(page)
            page.locator(f"{PANEL} .notion-owner-controls button", has_text="Refresh from Notion").click()
            receipt.check("fences.held_post_was_genuinely_in_flight", hold_post["started"].wait(10), {})
            receipt.check("fences.busy_state_is_visible_while_the_write_is_held",
                          page.locator(f"{PANEL} .notion-owner-controls button").first.get_attribute(
                              "aria-busy") == "true"
                          or "queueing" in page.locator(BODY).inner_text().lower(), {})
            open_run(page, run_b)
            wait_notes(page, "accepted empty")
            fx.release(hold_post)
            reads_at_switch = len(notes_gets(access_entries(fx.access_log), run_pending))
            page.wait_for_timeout(4000)
            receipt.check("fences.held_write_completion_did_not_paint_busy_or_notice_into_b",
                          "queueing" not in page.locator(BODY).inner_text().lower()
                          and "queued as" not in page.locator(BODY).inner_text().lower()
                          and not page.locator(f"{PANEL} .alert.error").count(), {})
            receipt.check("fences.abandoned_run_is_not_polled_after_the_switch",
                          len(notes_gets(access_entries(fx.access_log), run_pending)) == reads_at_switch,
                          {"before": reads_at_switch,
                           "after": len(notes_gets(access_entries(fx.access_log), run_pending))})
            receipt.check("fences.the_write_still_created_its_durable_job",
                          len([row for row in fx.notes_jobs()
                               if json.loads(row["payload"]).get("run_id") == run_pending]) == 1, {})

            # --- a closed panel: no further reads for that run and no eager history anywhere
            open_run(page, run_pending)
            wait_notes(page, "queued")
            expand(page)
            page.locator(f"{PANEL} .notion-owner-controls button", has_text="Refresh from Notion").click()
            wait_body_text(page, "queued as", timeout=15000)
            closed_at = len(access_entries(fx.access_log))
            notes_closed_at = len(notes_traffic(access_entries(fx.access_log), run_pending))
            posts_closed_at = len(refresh_posts(access_entries(fx.access_log), run_pending))
            history_gets_closed = len(notes_gets(access_entries(fx.access_log), run_pending, "/history"))
            close_inspector(page)
            page.wait_for_timeout(6000)
            entries_closed = access_entries(fx.access_log)
            # The app's own pre-existing pollers keep running (documented, not this feature): what
            # must stop dead is every request this panel can issue for the run it was showing.
            receipt.check("fences.closed_panel_issues_no_further_requests",
                          len(notes_traffic(entries_closed, run_pending)) == notes_closed_at
                          and len(refresh_posts(entries_closed, run_pending)) == posts_closed_at,
                          {"notes_before": notes_closed_at,
                           "notes_after": len(notes_traffic(entries_closed, run_pending)),
                           "posts_before": posts_closed_at,
                           "posts_after": len(refresh_posts(entries_closed, run_pending)),
                           "all_before": closed_at, "all_after": len(entries_closed),
                           "other_traffic": path_histogram(entries_closed[closed_at:])})
            receipt.check("fences.closed_panel_never_fetched_history",
                          len(notes_gets(entries_closed, run_pending, "/history")) == history_gets_closed,
                          {})
            receipt.check("fences.history_is_never_fetched_without_disclosure",
                          not notes_gets(entries_closed, run_a, "/history")
                          and not notes_gets(entries_closed, run_b, "/history"), {})

            # --- the poll budget: pending for the whole window, then truth and a manual control
            open_run(page, run_pending)
            wait_notes(page, "queued")
            notes_body(page)
            before_click = len(refresh_posts(access_entries(fx.access_log), run_pending))
            budget_started_wall = time.time()
            page.locator(f"{PANEL} .notion-owner-controls button", has_text="Refresh from Notion").click()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if refresh_posts(access_entries(fx.access_log), run_pending) and \
                        "queued as" in page.locator(BODY).inner_text().lower():
                    break
                page.wait_for_timeout(200)
            start = time.monotonic()
            expired_text = ""
            while time.monotonic() - start < 90:
                body_now = page.locator(BODY).inner_text()
                if "still pending after 60 seconds" in body_now.lower():
                    expired_text = body_now
                    break
                page.wait_for_timeout(500)
            elapsed = round(time.monotonic() - start, 1)
            receipt.evidence["poll_budget_seconds"] = elapsed
            receipt.check("fences.poll_budget_expires_with_the_truth_and_a_manual_control",
                          "still pending after 60 seconds" in expired_text.lower()
                          and "neither cancelled nor failed" in expired_text.lower()
                          and page.locator(f"{PANEL} .notion-owner-controls button",
                                           has_text="Check status").count() == 1
                          and "failed" not in page.locator(f"{PANEL} .notion-owner-controls")
                          .inner_text().lower().replace("neither cancelled nor failed", ""), elapsed)
            receipt.check("fences.poll_budget_is_about_a_minute_not_unbounded",
                          45 <= elapsed <= 85, elapsed)
            span = cached_read_span(browser, run_pending, since=budget_started_wall)
            receipt.evidence["budget_poll"] = span
            receipt.check("fences.budget_poll_count_and_cadence_are_bounded",
                          poll_is_bounded(span), span)
            receipt.equal("fences.no_automatic_retry_of_the_refresh_post",
                         len(refresh_posts(access_entries(fx.access_log), run_pending)), before_click + 1)
            stopped_at = len(notes_gets(access_entries(fx.access_log), run_pending))
            page.wait_for_timeout(6000)
            receipt.check("fences.polling_stopped_at_the_budget_edge",
                          len(notes_gets(access_entries(fx.access_log), run_pending)) == stopped_at,
                          {"before": stopped_at,
                           "after": len(notes_gets(access_entries(fx.access_log), run_pending))})
            shots_index = [shot_panel(browser, page, "notes-poll-budget-expired-1366x900.png",
                                      width=1366, height=900)]
            page.locator(f"{PANEL} .notion-owner-controls button", has_text="Check status").click()
            page.wait_for_timeout(1500)
            receipt.check("fences.manual_check_status_reads_once_and_reports_truth",
                          len(notes_gets(access_entries(fx.access_log), run_pending)) == stopped_at + 1
                          and "refresh queued" in page.locator(BODY).inner_text().lower()
                          and not page.locator(f"{PANEL} .alert.error").count(), {})
            receipt.check("fences.manual_check_keeps_the_control_while_the_job_is_still_pending",
                          page.locator(f"{PANEL} .notion-owner-controls button",
                                       has_text="Check status").count() == 1, {})
            receipt.check("fences.no_nan_or_undefined_across_the_scenario",
                          no_nan_or_undefined(page) == {"nan": False, "undefined": False}, {})
            receipt.check("fences.no_horizontal_overflow",
                          horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"], {})
            receipt.evidence["screenshots"] = shots_index
            receipt.equal("fences.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser), [])
            receipt.check("fences.other_workspace_state_is_untouched",
                          fx.state_row("other", "other").get("state") == "IMPORTED"
                          and fx.runs["other"], {})
    return receipt


def scenario_actor(shots: Path) -> Receipt:
    """Two different people with the *same* workspace role and capabilities.

    A cached page held under the first actor's identity must not paint into the second actor's
    panel, must not stop the second actor's own in-flight read, and must not skip the reset and
    fresh read that a real identity change owes the panel.
    """
    receipt = start_receipt("actor")
    with fixture("actor", actor_login=MEMBER, receipt=receipt, workspaces=("shared",)) as fx:
        receipt.evidence.update(fx.evidence())
        shared = fx.workspaces["shared"]
        run = fx.add_run("actor")
        for index in range(1, 46):                    # 45 real revisions: three cached pages
            fx.import_once("actor", text=f"actor isolation revision {index}")
        fx.platform.catalog.grant(shared, fx.actor(COORDINATOR), fx.actor(MEMBER_TWO), "member")
        view_a, view_b = scoped_view(fx, shared, MEMBER), scoped_view(fx, shared, MEMBER_TWO)
        receipt.check("actor.same_role_and_same_server_capabilities",
                      view_a == view_b and view_a["role"] == "member"
                      and view_a["capabilities"].get("can_admin_integrations") is False,
                      {"first": view_a, "second": view_b})
        receipt.check("actor.actor_ids_really_differ",
                      fx.actor(MEMBER) != fx.actor(MEMBER_TWO),
                      {"first": fx.actor(MEMBER), "second": fx.actor(MEMBER_TWO)})
        history = f"/v1/workspaces/{shared}/runs/{run}/notion/notes/history"
        jobs_before = len(fx.notes_jobs())            # the 45 fixture imports already ran

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = notes_page(browser, 1440, 1000)
            page.set_extra_http_headers({"X-QA-Actor": MEMBER})
            step("actor: opening the app and the run as the first member")
            open_app(page, fx, SHARED[0])
            open_run(page, run)
            wait_notes(page, "accepted rev #45")
            expand(page)
            expand_history(page)
            receipt.check("actor.first_actor_loads_the_first_page", len(wait_history_rows(page, 20)) == 20,
                          revision_rows(page)[:2])
            reads_before = len(server_gets(fx, run))
            history_before = len(server_gets(fx, run, "/history"))
            posts_before = len(refresh_posts(access_entries(fx.access_log), run))

            # The first actor's second page is issued and held: provably in flight under that identity.
            step("actor: holding the first actor's second page")
            held_first = fx.hold(history, times=1, max_seconds=120)
            first_dispatched = click_load_more(page)
            in_flight = held_first["started"].wait(15)
            receipt.check("actor.first_actors_page_is_really_held_in_flight",
                          first_dispatched and in_flight and held_first["hits"] == 1,
                          {"dispatched": first_dispatched, "started": in_flight, "hits": held_first["hits"]})

            # The signed-in person changes. Same workspace, same run, same role, same capabilities.
            step("actor: switching the signed-in person to the second member")
            start_state_sampling(page)
            page.set_extra_http_headers({"X-QA-Actor": MEMBER_TWO})
            click_topbar_refresh(page)
            switched = wait_rail_actor(page, MEMBER_TWO)
            receipt.check("actor.the_signed_in_actor_really_changed",
                          switched["match"], switched)
            switched_ui = history_ui(page)
            receipt.check("actor.new_actor_starts_from_a_reset_panel_and_discards_the_old_list",
                          switched_ui["rows"] == 0 and not switched_ui["open"], switched_ui)
            frames = stop_state_sampling(page)
            identity = f"tailscale:{MEMBER_TWO}"
            for_new_actor = [frame for frame in frames if frame["rail"] == identity]
            before_switch = [frame for frame in frames if frame["rail"] != identity]
            nodes_before = {frame["node"] for frame in before_switch}
            nodes_after = {frame["node"] for frame in for_new_actor}
            receipt.check("actor.no_frame_shows_the_previous_actors_history_to_the_new_actor",
                          bool(for_new_actor) and all(frame["rows"] <= 0 for frame in for_new_actor),
                          {"frames_after_switch": len(for_new_actor),
                           "rows_seen": sorted({frame["rows"] for frame in for_new_actor}),
                           "frames_before_switch": len(before_switch),
                           "note": "-1 means the remounted panel has no history disclosure yet; "
                                   "any positive count would be the previous actor's list"})
            receipt.check("actor.panel_was_remounted_for_the_new_actor_not_reused",
                          bool(nodes_after) and not (nodes_after & nodes_before),
                          {"nodes_before": sorted(nodes_before)[:3], "nodes_after": sorted(nodes_after)[:3]})
            # wait_rail_actor proves the identity repaint and the remount, but the new scope's cached
            # GET and its access-log append still need to land. Pump through the page (so Playwright
            # keeps draining events) for a bounded window and record what was really seen. A count
            # above the target is a real extra read: it fails here instead of being hidden or having
            # the baseline reset.
            target = reads_before + 1
            samples: list[dict] = []
            settle_end = time.monotonic() + 5
            while time.monotonic() < settle_end and len(server_gets(fx, run)) < target:
                page.wait_for_timeout(100)
                samples.append({"elapsed_s": round(5 - max(0.0, settle_end - time.monotonic()), 2),
                                "gets": len(server_gets(fx, run))})
            at_target = len(server_gets(fx, run))
            receipt.check("actor.the_fresh_read_landed_without_any_extra_read",
                          at_target == target,
                          {"before": reads_before, "target": target, "seen": at_target,
                           "samples": samples[-5:]})
            page.wait_for_timeout(1000)                 # any further read would show up in this window
            after_switch = len(server_gets(fx, run))
            receipt.check("actor.new_actor_issues_exactly_one_fresh_cached_read",
                          after_switch == target,
                          {"before": reads_before, "target": target, "after": after_switch})
            history_at_switch = len(server_gets(fx, run, "/history"))
            page.wait_for_timeout(1200)
            receipt.check("actor.reset_does_not_eagerly_fetch_history",
                          len(server_gets(fx, run, "/history")) == history_at_switch,
                          {"at_switch": history_at_switch,
                           "after": len(server_gets(fx, run, "/history"))})

            # The remounted panel starts closed, and everything above was measured on it that way.
            # From here the second user acts: opening the outer Notes disclosure is a real click, not
            # an override of hidden CSS, and only then is the nested History opened by the normal flow.
            was_closed = not panel_open(page)
            opened = open_notes_panel(page)
            receipt.check("actor.second_user_opens_the_notes_panel_and_it_is_really_open",
                          opened, {"was_closed": was_closed, "panel_open": opened})

            # The second actor loads its own page one, then holds its own page two.
            step("actor: the second actor reads its own pages")
            expand_history(page)
            receipt.check("actor.second_user_reaches_the_history_disclosure",
                          history_open(page), {"history_open": history_open(page)})
            receipt.check("actor.second_actor_reads_its_own_first_page",
                          len(wait_history_rows(page, 20)) == 20, revision_rows(page)[:2])
            held_second = fx.hold(history, times=1, max_seconds=60)
            second_dispatched = click_load_more(page)
            second_in_flight = held_second["started"].wait(15)
            while_held = history_ui(page)
            receipt.check("actor.second_actors_own_read_is_busy",
                          second_dispatched and second_in_flight and while_held["busy"] is True,
                          {"dispatched": second_dispatched, "ui": while_held})

            # The first actor's stale page lands now.
            fx.release(held_first)
            page.wait_for_timeout(2500)
            during = history_ui(page)
            receipt.check("actor.stale_page_from_the_other_actor_is_discarded",
                          during["rows"] == 20, during)
            receipt.check("actor.stale_response_cannot_clear_the_newer_busy_read",
                          during["busy"] is True, during)
            fx.release(held_second)
            landed = wait_history_rows(page, 40)
            receipt.check("actor.new_actors_own_page_still_lands_after_the_stale_one",
                          len(landed) == 40 and landed[-1] == "#40", landed[-3:])
            # The shot must prove what it claims: both disclosures really open, the first revision row
            # really visible in this viewport, and the row text recorded as it was rendered.
            first_row = page.locator(f"{REVISIONS}:first-child").first
            first_row.wait_for(state="visible", timeout=5000)
            open_state = {"panel_open": panel_open(page), "history_open": history_open(page),
                          "first_row": revision_rows(page)[:1],
                          "viewport": page.viewport_size}
            receipt.check("actor.isolation_shot_has_both_disclosures_open_and_the_first_row_visible",
                          open_state["panel_open"] and open_state["history_open"]
                          and bool(open_state["first_row"]), open_state)
            shots_index = [shot_panel(browser, page, "notes-actor-isolation-1440x1000.png",
                                      width=1440, height=1000,
                                      target=f"{REVISIONS}:first-child")]
            receipt.check("actor.isolation_shot_really_shows_its_subject",
                          shots_index[0]["labels_visible"] is True,
                          {"labels_visible": shots_index[0]["labels_visible"],
                           "focus": shots_index[0]["focus"], "first_row": revision_rows(page)[:1]})
            page.close()

            receipt.check("actor.members_never_queued_an_import",
                          len(refresh_posts(access_entries(fx.access_log), run)) == posts_before == 0
                          and len(fx.notes_jobs()) == jobs_before,
                          {"posts": posts_before, "jobs_before": jobs_before,
                           "jobs_after": len(fx.notes_jobs())})
            receipt.check("actor.every_history_page_carried_a_cursor",
                          all("after_revision" in parse_query(row)
                              for row in server_gets(fx, run, "/history")),
                          [parse_query(row) for row in server_gets(fx, run, "/history")][:4])
            receipt.check("actor.no_unexpected_http_status",
                          not bad_statuses(access_entries(fx.access_log)),
                          bad_statuses(access_entries(fx.access_log))[:5])
            receipt.check("actor.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser) == [], external_hosts(browser))
            receipt.check("actor.no_browser_or_page_errors",
                          not browser.page_errors and not browser.console_errors,
                          {"page": browser.page_errors[:3], "console": browser.console_errors[:3]})
            receipt.evidence.update({"read_counts": {"before_switch": reads_before,
                                                     "after_switch": after_switch,
                                                     "history_before": history_before,
                                                     "history_at_switch": history_at_switch},
                                     "held_first_released": held_first["released"],
                                     "held_second_released": held_second["released"]})
            retain_screenshots(receipt, shots_index)
    return receipt


def scenario_history(shots: Path) -> Receipt:
    """Real cached paging: 61 revisions load to the end, 101 stop at the truthful panel cap."""
    receipt = start_receipt("history")
    with fixture("history", actor_login=MEMBER, receipt=receipt, workspaces=("shared",)) as fx:
        receipt.evidence.update(fx.evidence())
        run61, run100, run101 = fx.add_run("paging61"), fx.add_run("paging100"), fx.add_run("paging101")
        step("history: importing 61 real revisions")
        for index in range(1, 62):
            fx.import_once("paging61", text=f"paged revision {index}")
        step("history: importing 100 real revisions")
        for index in range(1, 101):
            fx.import_once("paging100", text=f"capped-at-one-hundred revision {index}")
        step("history: importing 101 real revisions")
        for index in range(1, 102):
            fx.import_once("paging101", text=f"capped revision {index}")
        step("history: all fixture revisions are in the workspace databases")
        receipt.equal("history.real_revision_count_61", len(fx.revisions("paging61")), 61)
        receipt.equal("history.real_revision_count_100", len(fx.revisions("paging100")), 100)
        receipt.equal("history.real_revision_count_101", len(fx.revisions("paging101")), 101)
        jobs_before = len(fx.notes_jobs())            # the fixture imports already ran
        digest_before = {"paging61": fx.logs_digest("paging61"),
                         "paging101": fx.logs_digest("paging101"),
                         "notes": fx.notes_digest("paging61")}

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = notes_page(browser, 1440, 1000)
            page.set_extra_http_headers({"X-QA-Actor": MEMBER})
            step("history: opening the app on the 61-revision run")
            open_app(page, fx, SHARED[0])
            open_run(page, run61)
            wait_notes(page, "accepted rev #61")
            expand(page)

            # Nothing is fetched until the user opens the disclosure.
            receipt.check("history.nothing_is_fetched_while_collapsed",
                          server_gets(fx, run61, "/history") == [], {})
            collapsed_ui = history_ui(page)
            receipt.check("history.collapsed_default_shows_no_revisions",
                          collapsed_ui["present"] is True and collapsed_ui["open"] is False
                          and collapsed_ui["rows"] == 0, collapsed_ui)
            expand_history(page)
            receipt.check("history.first_page_is_twenty_revisions",
                          len(wait_history_rows(page, 20)) == 20, revision_rows(page)[:2])
            step("history: first page landed, checking next/later wording")
            first_page = history_ui(page)
            receipt.check("history.load_more_says_next_not_older",
                          bool(first_page["button"]) and "next" in first_page["button"].lower()
                          and "older" not in first_page["button"].lower(), first_page["button"])

            # Two clicks in one frame are one request: the guard is synchronous, not a state read.
            step("history: dispatching two load-more clicks in one frame")
            dispatched = load_more_same_frame(page, 2)
            receipt.check("history.same_frame_double_click_was_dispatched", dispatched == 2, dispatched)
            rows_40 = wait_history_rows(page, 40)
            # The single extra GET is counted only once it has really landed, and it must then stay
            # at exactly one: a second GET would be the duplicate this check forbids. Waiting through
            # the page keeps Playwright's own events draining while the count settles.
            settle_end = time.monotonic() + 5
            while time.monotonic() < settle_end and len(server_gets(fx, run61, "/history")) < 2:
                page.wait_for_timeout(150)
            page.wait_for_timeout(1500)
            double_gets = len(server_gets(fx, run61, "/history"))
            receipt.check("history.same_frame_double_load_more_issues_one_request",
                          double_gets == 2, {"requests": double_gets})
            receipt.check("history.same_frame_double_click_did_not_duplicate_revisions",
                          len(rows_40) == 40 and len(set(rows_40)) == 40 and rows_40[-1] == "#40",
                          {"rows": len(rows_40), "unique": len(set(rows_40)), "last": rows_40[-3:]})

            third = click_load_more(page)
            rows_60 = wait_history_rows(page, 60)
            receipt.check("history.third_page_appends",
                          third and len(rows_60) == 60 and rows_60[-1] == "#60", rows_60[-3:])
            fourth = click_load_more(page)
            rows_61 = wait_history_rows(page, 61)
            receipt.check("history.load_more_was_really_available_for_each_page",
                          third and fourth, {"third": third, "fourth": fourth})
            receipt.check("history.paging_reaches_all_61_revisions",
                          len(rows_61) == 61 and rows_61[0] == "#1" and rows_61[-1] == "#61",
                          {"rows": len(rows_61), "first": rows_61[:1], "last": rows_61[-1:]})
            end_ui = history_ui(page)
            receipt.check("history.short_final_page_hides_load_more",
                          end_ui["button"] is None, end_ui["button"])
            receipt.check("history.no_cap_message_below_the_cap",
                          not any("later revisions exist" in note.lower() for note in end_ui["notes"]),
                          end_ui["notes"])
            cursors = [parse_query(row).get("after_revision") for row in server_gets(fx, run61, "/history")]
            receipt.check("history.cursor_walk_is_ascending_and_complete",
                          cursors == ["0", "20", "40", "60"], cursors)
            shots_index = [shot_panel(browser, page, "notes-history-paged-61-1440x1000.png",
                                      width=1440, height=1000, target=f"{REVISIONS}:first-child")]

            # --- the panel cap, at exactly 100 known revisions and at 101
            capped: dict[str, dict] = {}
            for name, run_capped, total in (("exactly_100", run100, 100), ("more_than_100", run101, 101)):
                step(f"history: paging the {name} run")
                open_run(page, run_capped)
                wait_notes(page, f"accepted rev #{total}")
                expand(page)
                expand_history(page)
                receipt.check(f"history.{name}.first_page", len(wait_history_rows(page, 20)) == 20, [])
                dispatches = []
                for expected in (40, 60, 80, 100):
                    dispatches.append(click_load_more(page))
                    wait_history_rows(page, expected)
                rows_capped = revision_rows(page)
                ui_capped = history_ui(page)
                requests = server_gets(fx, run_capped, "/history")
                capped[name] = {"rows": len(rows_capped), "requests": len(requests), "ui": ui_capped,
                                "dispatches": dispatches}
                receipt.check(f"history.{name}.load_more_was_available_for_every_page",
                              all(dispatches), dispatches)
                receipt.check(f"history.{name}.cap_stops_at_one_hundred_revisions",
                              len(rows_capped) == 100 and rows_capped[-1] == "#100" and rows_capped[0] == "#1",
                              {"rows": len(rows_capped), "last": rows_capped[-1:]})
                receipt.check(f"history.{name}.cap_used_exactly_five_bounded_pages",
                              len(requests) == 5,
                              {"requests": len(requests),
                               "cursors": [parse_query(row).get("after_revision") for row in requests]})
                receipt.check(f"history.{name}.cap_hides_load_more", ui_capped["button"] is None,
                              ui_capped["button"])
                cap_copy = [note for note in ui_capped["notes"] if "limited to" in note.lower()]
                receipt.check(f"history.{name}.cap_copy_states_the_limit",
                              bool(cap_copy) and "100" in cap_copy[0], cap_copy)
                receipt.check(f"history.{name}.cap_copy_never_claims_more_revisions_exist",
                              bool(cap_copy) and "may exist" in cap_copy[0].lower()
                              and "later revisions exist" not in cap_copy[0].lower(), cap_copy)
                held = len(server_gets(fx, run_capped, "/history"))
                page.wait_for_timeout(2500)
                receipt.check(f"history.{name}.cap_issues_no_sixth_request",
                              len(server_gets(fx, run_capped, "/history")) == held,
                              {"before": held, "after": len(server_gets(fx, run_capped, "/history"))})
                shot_name = f"notes-history-capped-{name.replace('_', '-')}-1440x1000.png"
                shots_index.append(shot_panel(browser, page, shot_name, width=1440, height=1000,
                                              target=f"{REVISIONS}:first-child"))
            receipt.check("history.exactly_100_known_revisions_leaves_existence_unproven",
                          len(fx.revisions("paging100")) == 100
                          and capped["exactly_100"]["rows"] == 100,
                          {"server_rows": len(fx.revisions("paging100")),
                           "shown": capped["exactly_100"]["rows"]})
            receipt.check("history.101_real_revisions_are_beyond_the_cap_but_say_only_may_exist",
                          len(fx.revisions("paging101")) == 101
                          and capped["more_than_100"]["rows"] == 100
                          and fx.revisions("paging101")[-1]["revision"] == 101,
                          {"server_rows": len(fx.revisions("paging101")),
                           "shown": capped["more_than_100"]["rows"],
                           "unloaded_revision": fx.revisions("paging101")[-1]["revision"]})
            page.close()

            receipt.check("history.every_request_was_a_cached_get",
                          not refresh_posts(access_entries(fx.access_log), run61)
                          and not refresh_posts(access_entries(fx.access_log), run100)
                          and not refresh_posts(access_entries(fx.access_log), run101)
                          and len(fx.notes_jobs()) == jobs_before,
                          {"jobs_before": jobs_before, "jobs_after": len(fx.notes_jobs())})
            receipt.check("history.reading_never_touched_the_run_record",
                          fx.logs_digest("paging61") == digest_before["paging61"]
                          and fx.logs_digest("paging101") == digest_before["paging101"]
                          and fx.notes_digest("paging61") == digest_before["notes"],
                          {"paging61": digest_before["paging61"][:12]})
            receipt.check("history.no_unexpected_http_status",
                          not bad_statuses(access_entries(fx.access_log)),
                          bad_statuses(access_entries(fx.access_log))[:5])
            receipt.check("history.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser) == [], external_hosts(browser))
            receipt.evidence.update({"cursors": cursors,
                                     "capped_requests": {key: value["requests"] for key, value in capped.items()},
                                     "capped_rows": {key: value["rows"] for key, value in capped.items()},
                                     "cap_copy": {key: [note for note in value["ui"]["notes"]
                                                        if "limited to" in note.lower()]
                                                  for key, value in capped.items()}})
            retain_screenshots(receipt, shots_index)
    return receipt


def scenario_budget(shots: Path) -> Receipt:
    """A slow cached read near the deadline: automatic polling stops at the budget, not after it."""
    receipt = start_receipt("budget")
    with fixture("budget", actor_login=COORDINATOR, receipt=receipt, workspaces=("shared",)) as fx:
        receipt.evidence.update(fx.evidence())
        shared = fx.workspaces["shared"]
        run = fx.add_run("budget")
        for value in ("first complete value", "complete value that must survive the budget"):
            fx.import_once("budget", text=value)          # a last complete value exists to preserve

        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = notes_page(browser, 1366, 900)
            page.set_extra_http_headers({"X-QA-Actor": COORDINATOR})
            step("budget: opening the app and queueing one refresh")
            open_app(page, fx, SHARED[0])
            open_run(page, run)
            wait_notes(page, "accepted rev #2")
            expand(page)

            # Scoped, test-only telemetry for the one cached read this scenario holds: Playwright's
            # own public failure event. Nothing is inferred if it does not fire; the recorded string
            # is reported verbatim rather than translated into a claim.
            held_failures: list[dict] = []
            clicked = time.time()
            clicked_monotonic = time.monotonic()

            def note_failure(request) -> None:
                if urlsplit(request.url).path.endswith(f"/runs/{run}/notion/notes"):
                    held_failures.append({"url": request.url.split("?")[0], "method": request.method,
                                          "failure": str(request.failure),
                                          "observed_wall": round(time.time() - clicked, 3),
                                          "observed_monotonic": round(time.monotonic() - clicked_monotonic, 3)})

            page.on("requestfailed", note_failure)

            page.locator(f"{PANEL} .notion-owner-controls button").first.click()
            wait_body_text(page, "Import queued as", timeout=15_000)
            # Every timing claim in this scenario compares the panel's own clock with this runner's,
            # so the two clocks are measured instead of assumed to agree.
            page_ms = bounded_js(page, "() => Date.now()", label="budget.page_clock")
            clock_skew = round(page_ms / 1000 - time.time(), 2)
            receipt.check("budget.page_clock_agrees_with_the_runner_clock", abs(clock_skew) <= 2.0,
                          {"skew_s": clock_skew})
            receipt.check("budget.refresh_queued_one_job",
                          len(fx.queued_notes_jobs(run)) == 1,
                          {"queued": len(fx.queued_notes_jobs(run))})
            # The intentional write is acknowledged first: the durable snapshot below is taken after
            # it, so the later comparison is about reads and never about the job the click queued.
            digest_after_write = fx.notes_digest("budget")
            jobs_after_write = [row["state"] for row in fx.queued_notes_jobs(run)]
            reads_before = len(fx.transport.read_calls)

            # The lane never runs, so the job stays pending for the whole budget. A cached read that
            # is issued near the deadline is held past it: the panel may not wait for it.
            # A raw sleep would stop this process from draining Playwright's events, so the browser
            # log's own timestamps for reads issued during the wait would all be stamped when the
            # driver resumed - measuring that artifact instead of the panel's pacing. Waiting through
            # the page keeps the recorded times the browser's real ones.
            page.wait_for_timeout(52_000)
            held = fx.hold(f"/v1/workspaces/{shared}/runs/{run}/notion/notes", times=1, max_seconds=120)
            in_flight = held["started"].wait(20)
            held_offset = round(time.time() - clicked, 2)
            receipt.check("budget.a_cached_read_was_held_near_the_deadline", in_flight, {"offset": held_offset})

            # The real scoped notice, waited for through Playwright so events keep draining. The
            # budget edge is the notice's own appearance, never a sleep or a text helper's return.
            notice = page.locator(f'{PANEL} p.notion-note[role="status"]',
                                  has_text="Still pending after 60 seconds")
            notice.first.wait_for(state="visible", timeout=NOTICE_WAIT_MS)
            page.wait_for_timeout(500)                     # let the held read's failure event land
            expired_offset = round(time.time() - clicked, 2)
            notice_text = notice.first.inner_text()
            released_before_notice = bool(held.get("released"))
            receipt.check("budget.expiry_notice_is_the_real_scoped_one",
                          notice.first.is_visible() and "neither cancelled nor failed" in notice_text.lower()
                          and "check status" in notice_text.lower(), {"notice": notice_text[:220]})
            receipt.check("budget.expiry_is_after_the_deadline_and_within_tolerance",
                          59.0 <= expired_offset <= 66.0,
                          {"expired_at": expired_offset, "budget_s": 60.0})
            receipt.check("budget.the_notice_shows_while_the_held_read_is_unanswered",
                          not released_before_notice, {"released_before_notice": released_before_notice})
            abort_offsets = [row["observed_wall"] for row in held_failures]
            receipt.check("budget.the_held_read_was_aborted_before_its_response",
                          bool(abort_offsets) and min(abort_offsets) >= 59.0
                          and max(abort_offsets) <= expired_offset + 1.0,
                          {"failures": held_failures[:2],
                           "note": "Playwright requestfailed for the held cached GET, recorded verbatim"})

            # Measured order is part of the claim: the read is still unanswered when the panel shows
            # the local stop, and the response is only released afterwards.
            release_offset = round(time.time() - clicked, 2)
            fx.release(held)

            starts = [round(row["started_wall"] - clicked, 2) for row in browser_notes_gets(browser, run)]
            poll_starts = [start for start in starts if start >= 0]
            poll_origin = poll_starts[0] if poll_starts else 0.0
            gaps = [round(b - a, 2) for a, b in zip(starts, starts[1:])]
            receipt.check("budget.poll_kept_its_three_second_pacing",
                          all(gap >= 2.8 for gap in gaps), gaps)
            # The panel's own deadline starts when its poll loop starts, so the bound is measured from
            # the first poll read, with half a second of timer tolerance.
            receipt.check("budget.no_cached_read_began_at_or_after_the_polls_own_deadline",
                          bool(poll_starts) and max(poll_starts) - poll_origin <= 60.5,
                          {"poll_origin_offset": poll_origin, "last_start": max(poll_starts or [0]),
                           "relative_starts": [round(start - poll_origin, 2) for start in poll_starts][-4:]})
            receipt.check("budget.no_cached_read_began_after_the_expiry_was_shown",
                          bool(poll_starts) and max(poll_starts) < expired_offset,
                          {"last_read_at": max(poll_starts or [0]), "expired_at": expired_offset})
            receipt.check("budget.automatic_work_stopped_within_tolerance_of_the_budget",
                          expired_offset <= 66.0, {"expired_at": expired_offset})
            receipt.check("budget.the_inflight_read_was_still_unanswered_at_expiry",
                          held_offset < expired_offset < release_offset,
                          {"held": held_offset, "expired": expired_offset, "released": release_offset})
            receipt.check("budget.the_current_cached_text_is_preserved_at_expiry",
                          "complete value that must survive the budget" in notes_body(page),
                          notes_body(page)[:160])
            receipt.check("budget.manual_check_status_is_offered_at_expiry",
                          page.locator(f"{PANEL} .notion-owner-controls button",
                                       has_text="Check status").first.is_enabled(), {})

            # The queued import is untouched, the accepted text is intact and the provider is quiet.
            receipt.check("budget.the_queued_job_is_still_pending_and_not_cancelled",
                          [row["state"].lower() for row in fx.queued_notes_jobs(run)] == ["pending"],
                          {"states": [row["state"] for row in fx.queued_notes_jobs(run)],
                           "after_write": jobs_after_write})
            receipt.check("budget.the_cached_record_is_unchanged_since_the_acknowledged_write",
                          fx.notes_digest("budget") == digest_after_write,
                          {"digest_after_write": digest_after_write[:16],
                           "reads": len(server_gets(fx, run))})
            receipt.check("budget.the_last_complete_text_is_still_shown",
                          "complete value that must survive the budget" in notes_body(page),
                          notes_body(page)[:180])
            receipt.check("budget.polling_never_contacted_the_provider",
                          len(fx.transport.read_calls) == reads_before,
                          {"before": reads_before, "after": len(fx.transport.read_calls)})
            shots_index = [shot_panel(browser, page, "notes-slow-get-budget-expired-1366x900.png",
                                      width=1366, height=900)]

            # The manual read still works after the budget, and it is still only a cached GET. The
            # window opens only now: after the real notice, after the held read was aborted and after
            # its response was released.
            reads_stopped = len(server_gets(fx, run))
            page.wait_for_timeout(4000)
            receipt.check("budget.no_automatic_read_after_the_budget",
                          len(server_gets(fx, run)) == reads_stopped,
                          {"before": reads_stopped, "after": len(server_gets(fx, run))})
            posts_before = len(refresh_posts(access_entries(fx.access_log), run))
            page.locator(f"{PANEL} .notion-owner-controls button", has_text="Check status").first.click()
            settle_end = time.monotonic() + 5
            while time.monotonic() < settle_end and len(server_gets(fx, run)) < reads_stopped + 1:
                page.wait_for_timeout(150)
            page.wait_for_timeout(1000)                    # a second manual read would show up here
            manual_gets = len(server_gets(fx, run))
            receipt.check("budget.manual_check_status_reads_the_cache_once",
                          manual_gets == reads_stopped + 1,
                          {"before": reads_stopped, "after": manual_gets})
            receipt.check("budget.manual_check_keeps_the_truthful_pending_state",
                          notice.first.is_visible()
                          and "neither cancelled nor failed" in notice.first.inner_text().lower(),
                          {"notice": notice.first.inner_text()[:160],
                           "job_state": [row["state"] for row in fx.queued_notes_jobs(run)]})
            receipt.check("budget.manual_check_status_never_posts",
                          len(refresh_posts(access_entries(fx.access_log), run)) == posts_before,
                          {"before": posts_before,
                           "after": len(refresh_posts(access_entries(fx.access_log), run))})
            shots_index.append(shot_panel(browser, page, "notes-manual-check-after-budget-1366x900.png",
                                          width=1366, height=900))
            page.close()

            receipt.check("budget.one_post_for_the_whole_scenario",
                          len(refresh_posts(access_entries(fx.access_log), run)) == 1,
                          {"posts": len(refresh_posts(access_entries(fx.access_log), run))})
            receipt.check("budget.no_unexpected_http_status",
                          not bad_statuses(access_entries(fx.access_log)),
                          bad_statuses(access_entries(fx.access_log))[:5])
            receipt.check("budget.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser) == [], external_hosts(browser))
            receipt.evidence.update({"read_starts": starts, "read_gaps": gaps,
                                     "held_offset": held_offset, "expired_at": expired_offset,
                                     "release_offset": release_offset,
                                     "notice_text": notice_text,
                                     "held_read_failures": held_failures,
                                     "held_read_aborted_at": min(abort_offsets) if abort_offsets else None,
                                     "poll_origin_offset": poll_origin})
            retain_screenshots(receipt, shots_index)
    return receipt


SCENARIOS = {"complete": scenario_complete, "attention": scenario_attention,
             "refresh": scenario_refresh, "fences": scenario_fences,
             "actor": scenario_actor, "history": scenario_history, "budget": scenario_budget}


def main(argv=None) -> int:
    global BUNDLE, BACKUPS, VERBOSE
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS))
    parser.add_argument("--bundle", default=None,
                        help="serve this built bundle instead of the repo dist (pre-fix probe runs)")
    parser.add_argument("--backups", default=None,
                        help="retain a real SQLite backup of every fixture database here")
    parser.add_argument("--deadline", type=float, default=600.0,
                        help="abort before starting a scenario once this many seconds have passed")
    parser.add_argument("--verbose", action="store_true",
                        help="print a flushed progress marker at each major step")
    args = parser.parse_args(argv)
    if args.bundle:
        BUNDLE = Path(args.bundle).resolve()
    VERBOSE = bool(args.verbose)
    if args.backups:
        BACKUPS = Path(args.backups).resolve()
        BACKUPS.mkdir(parents=True, exist_ok=True)

    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    sources_before = source_hashes()
    report = {"shots": str(shots_dir), "git": git_head(), "sources_before": sources_before,
              "bundle": str(served_bundle()),
              "bundle_is_repo_dist": served_bundle() == DIST,
              "backups": str(BACKUPS) if BACKUPS else None,
              "dist_index": (served_bundle() / "index.html").is_file(), "scenarios": [],
              "guards": {"own_pid": os.getpid(), "python": sys.executable, "cwd": os.getcwd(),
                         "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                         "deadline_s": args.deadline,
                         "no_process_kill_code": True,
                         "os_exit_code": "recorded by the owned System.Diagnostics.Process guard, "
                                         "not by this process"},
              "fixture_vs_live": {
                  "fixture": ["the provider adapter (FakeNotesTransport): offline, journals every call",
                              "the notion_mirror binding and notion_run_mirrors page maps",
                              "the harness-driven lane (dequeue -> process_job -> ack)"],
                  "real": ["the shipped NotionNotesService and SQLiteNotionNotesStore",
                           "the real notes routes with real catalog authorization",
                           "real per-workspace SQLite files and a real temporary catalog",
                           "the built frontend bundle served by the real app, in real Chromium"],
                  "live_traffic": "none: no Notion, Kaggle, W&B, SDK or network peer is contacted",
                  "identity": "real catalog membership + the shared-mode identity header injected by "
                              "the QA-only loopback shim (localhost auth smoke, not G3)"}}
    try:
        _assert_no_process_kill_code()
        if not (served_bundle() / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(served_bundle())})
        for name in (args.only or list(SCENARIOS)):
            if time.time() - started > args.deadline:
                raise QAError("deadline_exceeded", {"seconds": round(time.time() - started, 1),
                                                    "deadline": args.deadline})
            step(f"scenario {name} starting at {round(time.time() - started, 1)}s")
            began = time.time()
            receipt = SCENARIOS[name](shots_dir)
            entry = receipt.as_dict()
            entry["seconds"] = round(time.time() - began, 1)
            report["scenarios"].append(entry)
            print(f"[{name}] {entry['passed']} passed, {entry['failed']} failed ({entry['seconds']}s)",
                  flush=True)
    except QAError as exc:
        report["qa_error"] = {"category": exc.category, "receipt": exc.receipt}
        if ACTIVE_RECEIPTS:
            entry = ACTIVE_RECEIPTS[-1].as_dict()
            entry["aborted_by_qa_error"] = True
            report["scenarios"].append(entry)
    except Exception as exc:                                     # noqa: BLE001 - report, never swallow
        import traceback
        report["unexpected_error"] = {"type": type(exc).__name__, "message": str(exc),
                                      "traceback": traceback.format_exc()}
        if ACTIVE_RECEIPTS:
            entry = ACTIVE_RECEIPTS[-1].as_dict()
            entry["aborted_by_unexpected_error"] = True
            report["scenarios"].append(entry)

    failures = sum(item["failed"] for item in report["scenarios"])
    sources_after = source_hashes()
    report["sources_after"] = sources_after
    report["sources_unchanged"] = sources_before == sources_after
    report["real_provider_attempts"] = REAL_TRANSPORT_ATTEMPTS
    report["retained_fixtures"] = sorted(
        str(path) for path in (BACKUPS.glob("*") if BACKUPS else []))
    report["screenshots"] = [{"name": item.name, "bytes": item.stat().st_size, "size": png_size(item)}
                             for item in sorted(shots_dir.glob("*.png"))]
    browser_receipts = [item["evidence"]["browser"] for item in report["scenarios"]
                        if item["evidence"].get("browser")]
    profiles_removed = all(item.get("profile_removed") is True for item in browser_receipts)
    shots_all = [shot for item in report["scenarios"]
                 for shot in item["evidence"].get("screenshots", [])]
    unfocused = [shot["path"] for shot in shots_all if shot.get("labels_visible") is not True]
    report["screenshot_focus"] = {"screenshots": len(shots_all),
                                  "labels_visible_in_every_shot": not unfocused,
                                  "not_visible": unfocused}
    ran = list(args.only or SCENARIOS)
    leftovers = sorted(str(path) for path in Path(tempfile.gettempdir()).glob("notion-notes-*"))
    own_leftovers = [path for path in leftovers
                     if any(Path(path).name.startswith(f"notion-notes-{label}-") for label in ran)]
    report["cleanup"] = {"browser_profiles_removed": profiles_removed,
                         "browser_receipts": browser_receipts,
                         "leftover_owned_dirs": own_leftovers,
                         "leftovers_in_temp": leftovers}
    report["failed_checks"] = [{"scenario": item["scenario"], "check": check["name"],
                                "detail": check["detail"]}
                               for item in report["scenarios"] for check in item["checks"]
                               if not check["ok"]]
    report["seconds"] = round(time.time() - started, 1)
    report["result"] = "PASS" if not failures and "qa_error" not in report \
        and "unexpected_error" not in report and len(report["scenarios"]) == len(ran) \
        and profiles_removed and not own_leftovers and report["sources_unchanged"] \
        and not unfocused and not REAL_TRANSPORT_ATTEMPTS else "FAIL"
    report_path = shots_dir / "notion-notes-ui-qa-report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: report[key] for key in
                      ("result", "seconds", "shots", "git", "failed_checks", "cleanup",
                       "screenshot_focus",
                       "sources_unchanged", "qa_error", "unexpected_error") if key in report},
                     indent=2, default=str))
    print(f"report: {report_path}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
