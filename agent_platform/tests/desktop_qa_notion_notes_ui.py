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
         "wsowner": "1bd281b5-5ea0-8196-b28e-f480fc93c926"}
NOW = "2026-10-05T00:00:00.000000+00:00"
NOTES_KIND = "notion.notes.sync"
PAGE_EDITOR = "qa-page-editor-9f2c"
TOKEN = "fixture-notion-token-not-real-000000"
MAX_NOTES_CHARS = 8000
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


def start_receipt(name: str) -> Receipt:
    receipt = Receipt(name)
    ACTIVE_RECEIPTS.append(receipt)
    return receipt


def source_hashes() -> dict:
    rows = {relative: (sha256_file(ROOT / relative) if (ROOT / relative).is_file() else "MISSING")
            for relative in HASHED_SOURCES}
    assets = sorted((DIST / "assets").glob("*")) if (DIST / "assets").is_dir() else []
    rows.update({f"dist/assets/{asset.name}": sha256_file(asset) for asset in assets})
    index = DIST / "index.html"
    rows["dist/index.html"] = sha256_file(index) if index.is_file() else "MISSING"
    return rows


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
                            tailscale_allowed_logins=(COORDINATOR, MEMBER, VIEWER, WS_OWNER),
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
        handler = type("Shim", (_ServeShim,), {"actor": self.actor_login,
                                               "authority": urlsplit(PUBLIC_URL).netloc,
                                               "upstream": self.api_port, "forwarded": []})
        from http.server import ThreadingHTTPServer
        self.shim = ThreadingHTTPServer(("127.0.0.1", self.shim_port), handler)
        threading.Thread(target=self.shim.serve_forever, daemon=True).start()

    # -- teardown with proof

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
    return page.evaluate("""(selector) => Array.from(
        document.querySelectorAll(selector + ' .alert')).map(alert => {
        const box = alert.getBoundingClientRect();
        const spans = Array.from(alert.children).filter(node => node.tagName === 'SPAN');
        return {className: alert.className, width: Math.round(box.width),
                height: Math.round(box.height), spans: spans.length,
                span_widths: spans.map(span => Math.round(span.getBoundingClientRect().width)),
                text: (alert.textContent || '').slice(0, 400)};
    })""", PANEL)


def alerts_are_readable(layouts: list[dict]) -> bool:
    """No alert message may be squeezed into a sliver of its own box."""
    return all(alert["width"] > 0 and alert["height"] <= 160
               and alert["span_widths"]
               and min(alert["span_widths"]) >= 0.3 * alert["width"] for alert in layouts) \
        if layouts else False


def notes_layout(page) -> dict:
    """Where the notes panel actually sits, and whether the collapse contract holds."""
    return page.evaluate("""(selector) => {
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
    }""", INSPECTOR)


def text_layout(page) -> dict:
    """Rendered geometry of the accepted text: it must wrap, never widen the layout."""
    return page.evaluate("""(selector) => {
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
    }""", ACCEPTED)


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
                          page.locator(f"{HISTORY} .notion-actions button", has_text="Load older revisions")
                          .count() == 1, {})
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


SCENARIOS = {"complete": scenario_complete, "attention": scenario_attention,
             "refresh": scenario_refresh, "fences": scenario_fences}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS))
    args = parser.parse_args(argv)

    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    sources_before = source_hashes()
    report = {"shots": str(shots_dir), "git": git_head(), "sources_before": sources_before,
              "dist_index": (DIST / "index.html").is_file(), "scenarios": [],
              "guards": {"own_pid": os.getpid(), "python": sys.executable, "cwd": os.getcwd(),
                         "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "deadline_s": 600,
                         "no_process_kill_code": True},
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
        if not (DIST / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(DIST)})
        for name in (args.only or list(SCENARIOS)):
            if time.time() - started > 600:
                raise QAError("deadline_exceeded", {"seconds": round(time.time() - started, 1)})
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
    report["exit_code_expected"] = 0 if not failures else 1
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
