"""N2 WIRING integration QA: the log panel inside the real dashboard, not in isolation.

What this proves
----------------
The isolated component run (``desktop_qa_notion_logs.py``) mounts the panel against a stub
API. This harness instead serves the **actual built frontend** (the normal ``index.html``
entry and ``App``) from the **actual FastAPI app** on loopback, over a real temporary SQLite
catalog plus real per-workspace SQLite files, and drives the real DOM with the installed
Playwright. Every assertion below is therefore about composition: that ``App`` navigates to a
run inspector, that ``NotionRunMirrorPanel`` renders ``NotionLogMirrorPanel`` inside it for
the *selected* run, that the owner's click on the panel's own control reaches the real route
and leaves a real durable job for that exact run, and that member/viewer/owner-without-the-
capability identities see cached state and can neither see nor use a write control.

Safety contract enforced by this file
-------------------------------------
* No vendor is contacted and no credential exists: ``notion_api_token`` is deliberately left
  unset, the transport is a deterministic fixture adapter (``FakeNotion``, which records every
  call), the coordinator scheduler is replaced with a no-op **before** the platform is built
  so the Notion worker can never dispatch, and the local Kaggle inventory is stubbed before
  construction, so no discovery, filesystem scan of a real account root or scheduler tick can
  run. ``transport.calls == []`` is asserted at the end: "held" here means provably never run.
* Fixture-only seeding writes Notion binding / run page / log status rows straight into the
  temporary workspace SQLite files. No route response is invented for the UI: every byte the
  browser renders came from the real app reading those files.
* Identity is the real catalog membership plus the shared-mode header, injected by the same
  QA-only loopback shim the full-app account QA uses (it adds ``tailscale-user-login`` and
  forwards the configured origin's ``Host``, exactly what Tailscale Serve does in production).
  No real login, no Tailscale, no ACL change.
* The API is an in-process ``uvicorn.Server`` thread; teardown stops it, joins the thread,
  closes the shim, closes the platform, proves both ports are released and only then removes
  the verified owned temp directory. No process is terminated by image name; the browser is
  closed through the exact handle Playwright returned. ``main`` never returns 0 unless every
  recorded check passed and the cleanup was verified.
* Nothing here is G3 multi-device evidence, and no narrow/mobile/touch claim is made.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

# Reused, unmodified, from the proven full-app QA harness: the lifecycle-safe API pattern
# (in-process uvicorn + access log), the identity shim, the browser wrapper and its cleanup
# proofs, and the receipt/naive-JSON helpers. Importing it changes no CP2 file.
from agent_platform.tests.desktop_qa_workspace_accounts import (
    ACCESS_LOG_CONFIG,
    Browser,
    QAError,
    Receipt,
    _EmptyInventory,
    _HeaderShim,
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
DEFAULT_SHOTS = Path(os.environ.get("N2_INTEGRATION_SHOTS", Path(tempfile.gettempdir()) / "n2-integration-shots"))

PUBLIC_URL = "https://qa-coordinator.example.ts.net"    # the configured shared-mode origin
COORDINATOR = "qa-coordinator@example.com"              # fixture identities, never real users
MEMBER = "qa-member@example.com"
VIEWER = "qa-viewer@example.com"
WS_OWNER = "qa-wsowner@example.com"

SHARED = ("QA Shared", "qa-shared")
OTHER = ("QA Other", "qa-other")
OWNER_ONLY = ("QA Ws Owner", "qa-ws-owner")

PARENT = "3ed281b5-5ea0-8196-b28e-f480fc93c926"
DATA_SOURCE = "5ed281b5-5ea0-8196-b28e-f480fc93c926"
PAGE = {"ack": "4ed281b5-5ea0-8196-b28e-f480fc93c926",
        "pin": "6ed281b5-5ea0-8196-b28e-f480fc93c926",
        "other": "7ed281b5-5ea0-8196-b28e-f480fc93c926",
        "owner": "8ed281b5-5ea0-8196-b28e-f480fc93c926"}
NOW = "2026-10-05T00:00:00.000000+00:00"
LOG_KIND = "notion.logs.sync"
OTHER_NOTION_KINDS = ("notion.collection.initialize", "notion.runs.sync")
EXECUTION = {
    "notebook_type": "Processing", "source_sha256": "a" * 64, "data_path_sha256": "b" * 64,
    "evaluation": {"metric": "processed_value", "synthetic_data_policy": "fixture-generated"},
}
HASHED_SOURCES = (
    "agent_platform/apps/api/main.py",
    "agent_platform/apps/bootstrap.py",
    "agent_platform/apps/cli/__main__.py",
    "agent_platform/frontend/src/App.tsx",
    "agent_platform/frontend/src/NotionRunMirrorPanel.tsx",
    "agent_platform/frontend/src/NotionLogMirrorPanel.tsx",
    "agent_platform/frontend/src/notion-logs.css",
)


def source_hashes() -> dict:
    rows = {relative: (sha256_file(ROOT / relative) if (ROOT / relative).is_file() else "MISSING")
            for relative in HASHED_SOURCES}
    assets = sorted((DIST / "assets").glob("*")) if (DIST / "assets").is_dir() else []
    rows.update({f"dist/assets/{asset.name}": sha256_file(asset) for asset in assets})
    index = DIST / "index.html"
    rows["dist/index.html"] = sha256_file(index) if index.is_file() else "MISSING"
    return rows


# --------------------------------------------------------------------------------------- fixture

class _ServeShim(_HeaderShim):
    """The proven identity shim plus Serve's origin.

    Production serves this app *from* the configured shared-mode origin, so a browser mutation
    carries that origin and the app's origin guard accepts it. This QA page is served from
    loopback http instead, so the shim rewrites exactly the loopback origin of its own page to
    the configured authority before forwarding. Nothing else changes: any other origin is
    forwarded untouched and the app still refuses it, which the owner scenario asserts.
    """

    def _forward(self):
        loopback = f"http://127.0.0.1:{self.server.server_port}"
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if value and value.startswith(loopback):
                self.headers.replace_header(header, f"https://{self.authority}{value[len(loopback):]}")
        super()._forward()

    # The base class binds its own `_forward` to these names in its class body, so the override
    # above is only reachable when the same binding is repeated here.
    do_GET = do_POST = do_PUT = do_DELETE = _forward


class NotionFixture:
    """Owned temp catalog + real app on loopback + fixture Notion rows + identity shim."""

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
        self.pages: dict[str, str] = {}          # run id -> fixture remote page id
        self.server = None
        self.thread: threading.Thread | None = None
        self.shim = None

    # -- construction

    def build(self):
        # External boundaries are stubbed *before* any production object exists.
        from agent_platform.apps import bootstrap as bootstrap_module
        from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
        bootstrap_module.LocalKaggleAccountInventory = lambda *args, **kwargs: _EmptyInventory()
        # The deterministic hold on the Notion worker: the coordinator loop never starts, so
        # no lane tick can dispatch a job. The durable job is left for the database to prove.
        CoordinatorScheduler.start = lambda self: None

        from agent_platform.apps.bootstrap import Platform
        from agent_platform.apps.settings import Settings, tailscale_actor_id
        from agent_platform.tests.test_notion_logs import FakeNotion

        self.tailscale_actor_id = tailscale_actor_id
        settings = Settings(catalog_path=self.tmp / "catalog.sqlite3", auth_mode="tailscale",
                            tailscale_allowed_logins=(COORDINATOR, MEMBER, VIEWER, WS_OWNER),
                            tailscale_owner_login=COORDINATOR, public_url=PUBLIC_URL)
        self.platform = Platform(settings)
        self.platform.initialize()
        try:
            if self.platform.scheduler.running:
                raise QAError("scheduler_running_in_qa", {"scenario": self.label})
            # No token is configured anywhere: this adapter is the only transport, it is offline,
            # and it records every call, so "no provider traffic" is a measurable fact.
            self.transport = FakeNotion(page=PAGE["ack"], data_source=DATA_SOURCE)
            self.platform.notion_transport = self.transport
            self._seed()
        except BaseException:
            # A fixture that cannot finish must still release its own files: on Windows the temp
            # directory is only removable once the platform's SQLite handles are closed.
            with contextlib.suppress(Exception):
                self.platform.close()
                self._close_log_handlers()
            raise

        from agent_platform.apps.api.main import create_app
        self.app = create_app(platform=self.platform)
        self._serve()
        return self

    def actor(self, login: str) -> str:
        return self.tailscale_actor_id(login)

    def _seed(self) -> None:
        coordinator = self.actor(COORDINATOR)
        for key, (name, slug), owner in (("shared", SHARED, coordinator),
                                         ("other", OTHER, coordinator),
                                         ("owner", OWNER_ONLY, self.actor(WS_OWNER))):
            self.workspaces[key] = self.platform.workspaces.create(
                name=name, slug=slug, actor_id=owner).id
        # Real catalog memberships: the only identity source for every role below.
        self.platform.catalog.grant(self.workspaces["shared"], coordinator, self.actor(MEMBER), "member")
        self.platform.catalog.grant(self.workspaces["shared"], coordinator, self.actor(VIEWER), "viewer")
        # Launching the local provider is coordinator-only, so the ws-owner adds the coordinator
        # as a *member* purely so this fixture can create its run. The ws-owner stays an owner who
        # is not the configured coordinator: that is the identity the scenario asserts on.
        self.platform.catalog.grant(self.workspaces["owner"], self.actor(WS_OWNER), coordinator, "member")

        self.runs["ack"] = self._run("shared", coordinator, "ack")
        self.runs["pin"] = self._run("shared", coordinator, "pin")
        self.runs["other"] = self._run("other", coordinator, "other")
        self.runs["owner"] = self._run("owner", coordinator, "owner")

        for key in ("shared", "other", "owner"):
            self._bind(self.workspaces[key])
        for key in ("ack", "pin", "other", "owner"):
            self._page_row(self.workspaces["shared" if key in ("ack", "pin") else key],
                           self.runs[key], PAGE[key])
        # Cached log state per run: a settled acknowledgement, one unresolved pinned batch,
        # and two plain settled rows, all fixture rows inside the temporary workspace files.
        self._log_row(self.workspaces["shared"], self.runs["ack"], acknowledged=1, retained=3,
                      state="SYNCED")
        self._log_row(self.workspaces["shared"], self.runs["pin"], acknowledged=1, retained=3,
                      state="PENDING", pending=(2, 3), pending_phase="PREPARED")
        self._log_row(self.workspaces["other"], self.runs["other"], acknowledged=2, retained=2,
                      state="SYNCED")
        self._log_row(self.workspaces["owner"], self.runs["owner"], acknowledged=1, retained=2,
                      state="SYNCED")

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

    def _bind(self, workspace_id: str) -> None:
        self.sql(workspace_id, "DELETE FROM notion_mirror")
        self.sql(workspace_id,
                 "INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,"
                 "collection_state,data_source_id) VALUES(1,1,1,?,'READY',?)",
                 (PARENT, DATA_SOURCE))

    def _page_row(self, workspace_id: str, run_id: str, page: str) -> None:
        self.pages[run_id] = page
        self.sql(workspace_id,
                 "INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,"
                 "create_marker,create_state,desired_version,desired_hash,desired_snapshot,"
                 "acknowledged_version,acknowledged_hash,state,updated_at)"
                 " VALUES(1,?,?,?,'ACK',1,?,?,1,?,'SYNCED',?)",
                 (run_id, page, f"ailab:run:{workspace_id}:{run_id}", "a" * 64, "{}", "a" * 64, NOW))

    def _log_row(self, workspace_id: str, run_id: str, *, acknowledged: int, retained: int,
                 state: str, pending=None, pending_phase=None) -> None:
        for sequence in range(1, retained + 1):
            self.sql(workspace_id,
                     "INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",
                     (run_id, sequence, NOW, "INFO", f"fixture line {sequence}"))
        first, last = pending if pending else (None, None)
        self.sql(workspace_id,
                 "INSERT INTO notion_log_syncs(binding_version,local_run_id,remote_page_id,"
                 "toggle_block_id,toggle_marker,toggle_phase,acknowledged_through,"
                 "pending_first_sequence,pending_last_sequence,pending_sha256,pending_marker,"
                 "pending_payload,pending_phase,job_id,recovery_reason,state,error_category,"
                 "required_action,updated_at)"
                 " VALUES(1,?,?,?,?,'READY',?,?,?,?,?,?,?,NULL,NULL,?,NULL,NULL,?)",
                 (run_id, self.pages[run_id], f"toggle-{run_id[:8]}",
                  f"ailab:logs:{workspace_id}:{run_id}:v1", acknowledged, first, last,
                  "c" * 64 if pending else None, "qa-pin-marker" if pending else None,
                  "[]" if pending else None, pending_phase, state, NOW))

    # -- requests and durable reads

    def jobs(self) -> list[dict]:
        rows = []
        for workspace_id in self.workspaces.values():
            rows += self.read(workspace_id,
                              "SELECT id,kind,state,payload FROM jobs ORDER BY id")
        return rows

    def log_status(self, workspace_key: str, run_key: str) -> dict:
        rows = self.read(self.workspaces[workspace_key],
                         "SELECT * FROM notion_log_syncs WHERE local_run_id=?",
                         (self.runs[run_key],))
        return rows[0] if rows else {}

    def _serve(self) -> None:
        import uvicorn
        config_dict = json.loads(json.dumps(ACCESS_LOG_CONFIG))
        config_dict["handlers"]["file"]["filename"] = str(self.access_log)
        import logging.config
        logging.config.dictConfig(config_dict)
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.api_port, log_level="info", access_log=True,
            log_config=config_dict))
        self.thread = threading.Thread(target=self.server.run, name=f"n2-int-uvicorn-{self.label}",
                                       daemon=True)
        self.thread.start()
        wait_ready(f"http://127.0.0.1:{self.api_port}/health")
        # QA-only Serve stand-in: the browser reaches the loopback socket over http, so the
        # shim forwards the *configured* shared-mode authority and the identity header.
        from urllib.parse import urlsplit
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
            receipt.check(f"{self.label}.no_provider_call",
                          self.transport is not None and self.transport.calls == [],
                          {"calls": len(self.transport.calls) if self.transport else None})
            self._close_log_handlers()
        except Exception as exc:                                     # never mask the real failure
            receipt.check(f"{self.label}.teardown", False, {"error": f"{type(exc).__name__}: {exc}"})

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
        return {"mode": "tailscale-shimmed-loopback", "api_port": self.api_port,
                "shim_port": self.shim_port, "origin": self.origin, "owner_process_pid": os.getpid(),
                "api_thread": getattr(self.thread, "name", None), "access_log": str(self.access_log),
                "workspaces": dict(self.workspaces), "runs": dict(self.runs),
                "transport": "fixture adapter (FakeNotion); notion_api_token unset"}


# --------------------------------------------------------------------------- owned lifecycle

@contextlib.contextmanager
def fixture(label: str, *, actor_login: str, receipt: Receipt | None = None):
    """Own temp catalog -> run -> graceful shutdown -> *then* remove the owned directory."""
    tmp = Path(tempfile.mkdtemp(prefix=f"n2-int-{label}-"))
    built: NotionFixture | None = None
    try:
        built = NotionFixture(tmp, actor_login=actor_login, label=label).build()
        yield built
    finally:
        if built is not None and receipt is not None:
            built.close(receipt)
        import gc
        gc.collect()          # release unreferenced SQLite handles before the removal
        shutil.rmtree(tmp, ignore_errors=True)
        if receipt is not None:
            receipt.check(f"{label}.temp_dir_removed", not tmp.exists(), {"tmp": str(tmp)})


# -------------------------------------------------------------------------------- browser work

INSPECTOR = ".panel.inspector"


def open_app(page, fx: NotionFixture, workspace_name: str) -> None:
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


def nest_report(page) -> dict:
    """Where the log panel actually sits in the rendered document."""
    return page.evaluate("""(selector) => {
        const inspector = document.querySelector(selector);
        const mirror = inspector ? inspector.querySelector('section.notion-panel') : null;
        const details = inspector ? inspector.querySelector('details.notion-logs') : null;
        return {mirror_panels: inspector ? inspector.querySelectorAll('section.notion-panel').length : 0,
                log_panels: inspector ? inspector.querySelectorAll('details.notion-logs').length : 0,
                document_log_panels: document.querySelectorAll('details.notion-logs').length,
                inside_mirror: Boolean(mirror && details && mirror.contains(details)),
                open: details ? details.open : null};
    }""", INSPECTOR)


def expand(page) -> None:
    page.locator(f"{INSPECTOR} details.notion-logs").evaluate("node => { node.open = true; }")


def focus_panel(page) -> None:
    """Put the composed Notion panels in the viewport, so a screenshot can prove the nesting."""
    page.locator(f"{INSPECTOR} section.notion-panel").scroll_into_view_if_needed()
    page.wait_for_timeout(250)


def wait_log_panel(page, needle: str = "", timeout: float = 25000) -> str:
    """Wait for the inspector's log panel and the cached state it renders.

    The panel mounts with the mirror panel's own async read, so every assertion about it waits
    for the settled text instead of sampling the DOM once and hoping.
    """
    deadline = time.monotonic() + timeout / 1000
    summary = ""
    while time.monotonic() < deadline:
        summary_locator = page.locator(f"{INSPECTOR} details.notion-logs summary")
        if summary_locator.count():
            summary = summary_locator.inner_text()
            if not needle or needle.lower() in summary.lower():
                break
        page.wait_for_timeout(150)
    return summary


def summary_text(page) -> str:
    return page.locator(f"{INSPECTOR} details.notion-logs summary").inner_text()


def log_body(page, timeout: float = 15000) -> str:
    """Expand the collapsed section and return its text once the cached grid is rendered.

    Reading a just-opened ``<details>`` can return the part of the body that was already laid
    out, so every read waits for the status grid it is about to assert on.
    """
    expand(page)
    deadline = time.monotonic() + timeout / 1000
    text = ""
    while time.monotonic() < deadline:
        text = page.locator(f"{INSPECTOR} details.notion-logs .notion-logs-body").inner_text()
        if "log mirror" in text.lower():
            return text
        page.wait_for_timeout(100)
    return text


def read_status_gets(entries: list[dict], pattern: str) -> list[dict]:
    return [row for row in entries if row["method"] == "GET" and re.match(pattern, row["path"].split("?")[0])]


def app_reads(entries: list[dict], run_id: str) -> list[dict]:
    return [row for row in entries
            if row["method"] == "GET" and row["path"].split("?")[0].endswith(f"/runs/{run_id}/notion/logs")]


def external_hosts(browser: Browser) -> list[str]:
    hosts = set()
    for row in browser.request_log:
        host = re.sub(r"^https?://", "", row["url"]).split("/")[0]
        if not host.startswith("127.0.0.1:"):
            hosts.add(host)
    return sorted(hosts)


def scoped_caps(fx: NotionFixture, workspace_key: str, login: str) -> dict:
    status, body = http_json(fx.origin, f"/v1/workspaces/{fx.workspaces[workspace_key]}/accounts",
                             headers={"X-QA-Actor": login})
    return {"status": status, **(body if isinstance(body, dict) else {})}


# ---------------------------------------------------------------------------------- scenarios

class InstalledBrowser(Browser):
    """The proven owned-profile browser, launched from the Chromium installed on this host.

    Playwright 1.63 resolves a pinned revision this machine does not have, and a QA run may not
    download a browser, so the already-installed build is used and the receipt names the exact
    binary that ran. Everything else (owned profile, request correlation, cleanup proof) is the
    unmodified behaviour of the imported class.
    """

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


def scenario_owner(shots: Path) -> Receipt:
    """Coordinator owner: real navigation, nested panel, real sync POST, durable job."""
    receipt = Receipt("owner")
    with fixture("owner", actor_login=COORDINATOR, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        ack_run, pin_run = fx.runs["ack"], fx.runs["pin"]
        shared = fx.workspaces["shared"]
        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            open_app(page, fx, SHARED[0])
            receipt.equal("owner.workspace_selected",
                          page.locator("select#workspace").input_value(), shared)
            receipt.check("owner.run_rows_for_every_fixture_run",
                          all(page.locator("button.run-row", has_text=run[:16]).count() == 1
                              for run in (ack_run, pin_run)), {})
            open_run(page, ack_run)
            wait_log_panel(page, "acknowledged through #1")

            eyebrow = page.locator(f"{INSPECTOR} .panel-head .eyebrow").inner_text()
            receipt.check("owner.inspector_identity",
                          eyebrow.startswith("RUN INSPECTOR") and eyebrow.endswith(ack_run),
                          {"eyebrow": eyebrow})
            receipt.check("owner.mirror_panel_present",
                          page.locator(f"{INSPECTOR} section.notion-panel h3").inner_text() == "Notion run mirror", {})
            nest = nest_report(page)
            receipt.evidence["nest"] = nest
            receipt.check("owner.log_panel_nested_inside_mirror_panel",
                          nest["log_panels"] == 1 and nest["mirror_panels"] == 1
                          and nest["inside_mirror"] and nest["document_log_panels"] == 1, nest)
            receipt.check("owner.log_section_initially_collapsed", nest["open"] is False, nest)

            collapsed = summary_text(page)
            receipt.check("owner.collapsed_summary_shows_cached_state",
                          "acknowledged through #1" in collapsed and "retained #1-#3" in collapsed,
                          collapsed[:160])
            body = log_body(page).lower()
            receipt.check("owner.expanded_shows_ack_pin_and_range",
                          "acknowledged cursor" in body and "#1 of #1-#3" in body
                          and "pending batch" in body and "none pinned" in body
                          and "does not contact notion" in body, body[:200])

            receipt.check("owner.write_controls_visible",
                          page.locator(f"{INSPECTOR} details.notion-logs .notion-actions button",
                                       has_text="Sync this run's logs").is_enabled()
                          and page.locator(f"{INSPECTOR} section.notion-panel .notion-actions button",
                                           has_text="Sync workspace runs").count() == 1, {})
            overflow = horizontal_overflow(page)
            receipt.check("owner.no_horizontal_overflow_1440",
                          overflow["scroll"] <= overflow["client"], overflow)
            focus_panel(page)
            shots_index = [browser.shot(page, "n2-int-owner-inspector-1440x1000.png",
                                        width=1440, height=1000)]
            page.set_viewport_size({"width": 1366, "height": 900})
            page.wait_for_timeout(300)
            overflow_1366 = horizontal_overflow(page)
            receipt.check("owner.no_horizontal_overflow_1366",
                          overflow_1366["scroll"] <= overflow_1366["client"], overflow_1366)
            receipt.check("owner.no_nan_or_undefined", no_nan_or_undefined(page) == {"nan": False, "undefined": False},
                          no_nan_or_undefined(page))
            focus_panel(page)
            shots_index.append(browser.shot(page, "n2-int-owner-inspector-1366x900.png",
                                            width=1366, height=900))

            jobs_before = [row for row in fx.jobs() if row["kind"] == LOG_KIND]
            path = f"/v1/workspaces/{shared}/runs/{ack_run}/notion/logs/sync"
            page.locator(f"{INSPECTOR} details.notion-logs .notion-actions button",
                         has_text="Sync this run's logs").click()
            posted = False
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not posted:
                posted = any(row["method"] == "POST" and row["path"] == path
                             for row in access_entries(fx.access_log))
                page.wait_for_timeout(200)
            entries = access_entries(fx.access_log)
            receipt.check("owner.sync_post_202",
                          [row["status"] for row in entries
                           if row["method"] == "POST" and row["path"] == path] == [202],
                          [row for row in entries if row["method"] == "POST" and row["path"] == path][:2])
            jobs_after = [row for row in fx.jobs() if row["kind"] == LOG_KIND]
            receipt.equal("owner.durable_job_created_for_selected_run", len(jobs_after), len(jobs_before) + 1)
            if jobs_after:
                payload = json.loads(jobs_after[-1]["payload"])
                receipt.equal("owner.durable_job_payload_run", payload.get("run_id"), ack_run)
                receipt.equal("owner.durable_job_kind", jobs_after[-1]["kind"], LOG_KIND)
            receipt.check("owner.no_other_notion_job_queued",
                          not [row for row in fx.jobs() if row["kind"] in OTHER_NOTION_KINDS], {})
            # The origin guard itself is untouched by the Serve shim: a foreign origin is refused.
            mismatched, _ = http_json(fx.origin, path, method="POST",
                                      headers={"X-QA-Actor": COORDINATOR,
                                               "Origin": "http://127.0.0.1:9999"})
            receipt.equal("owner.mismatched_origin_still_refused", mismatched, 403)
            row = fx.log_status("shared", "ack")
            receipt.check("owner.sqlite_row_is_pending_with_the_job",
                          row.get("state") == "PENDING" and bool(row.get("job_id")), 
                          {key: row.get(key) for key in ("state", "job_id", "acknowledged_through")})

            # The post-write read must recover the *new* cached state from SQLite, not a
            # fabricated success: the panel shows the queued attempt it just created.
            recovered = ""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                recovered = log_body(page).lower()
                if "queued" in recovered and "pending" in recovered:
                    break
                page.wait_for_timeout(200)
            receipt.check("owner.post_write_read_recovers_cached_state",
                          "queued" in recovered and "pending" in recovered, recovered[:200])
            after = access_entries(fx.access_log)
            receipt.check("owner.post_write_read_called_the_real_route",
                          len(app_reads(after, ack_run)) >= 2, {"reads": len(app_reads(after, ack_run))})
            receipt.check("owner.no_unexpected_http_status",
                          not bad_statuses(after, allowed=(("/favicon.ico", 404), (path, 403))),
                          bad_statuses(after, allowed=(("/favicon.ico", 404), (path, 403)))[:5])
            receipt.equal("owner.browser_talked_only_to_the_owned_loopback_origin",
                          external_hosts(browser), [])
            receipt.evidence["app_reads_for_selected_run"] = len(app_reads(after, ack_run))
            receipt.evidence["screenshots"] = shots_index
            receipt.note("Provider traffic: none. The fixture adapter recorded 0 calls and the "
                         "coordinator scheduler never started, so the queued job remains durable "
                         "and undispatched by design.")
    return receipt


def scenario_roles(shots: Path) -> Receipt:
    """Member, viewer and an owner without the capability: cached state, no write path."""
    receipt = Receipt("roles")
    with fixture("roles", actor_login=COORDINATOR, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shared, owner_ws = fx.workspaces["shared"], fx.workspaces["owner"]
        ack_run = fx.runs["ack"]

        caps = {"coordinator": scoped_caps(fx, "shared", COORDINATOR),
                "member": scoped_caps(fx, "shared", MEMBER),
                "viewer": scoped_caps(fx, "shared", VIEWER),
                "wsowner": scoped_caps(fx, "owner", WS_OWNER)}
        receipt.evidence["scoped_capabilities"] = caps
        receipt.equal("roles.member.role", caps["member"].get("role"), "member")
        receipt.equal("roles.viewer.role", caps["viewer"].get("role"), "viewer")
        receipt.equal("roles.wsowner.role", caps["wsowner"].get("role"), "owner")
        receipt.equal("roles.coordinator.admin_integrations",
                      caps["coordinator"]["capabilities"]["can_admin_integrations"], True)
        for name in ("member", "viewer", "wsowner"):
            receipt.equal(f"roles.{name}.admin_integrations",
                          caps[name]["capabilities"]["can_admin_integrations"], False)

        jobs_before = fx.jobs()
        cases = (("member", MEMBER, SHARED[0], ack_run, "#1 of #1-#3",
                  "n2-int-member-inspector-1366x900.png"),
                 ("viewer", VIEWER, SHARED[0], ack_run, "#1 of #1-#3", None),
                 ("wsowner", WS_OWNER, OWNER_ONLY[0], fx.runs["owner"], "#1 of #1-#2",
                  "n2-int-wsowner-inspector-1366x900.png"))
        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            for name, login, workspace_name, run_id, cursor_range, shot in cases:
                page = browser.page(width=1366, height=900)
                page.set_extra_http_headers({"X-QA-Actor": login})
                open_app(page, fx, workspace_name)
                open_run(page, run_id)
                summary = wait_log_panel(page, "acknowledged through #1")
                body = log_body(page)
                lowered = body.lower()
                receipt.check(f"{name}.cached_state_visible",
                              "log mirror" in lowered and "acknowledged cursor" in lowered
                              and cursor_range in body and "cached freshness" in lowered
                              and "acknowledged through #1" in summary,
                              {"summary": summary, "body": body[:240]})
                receipt.check(f"{name}.no_write_controls",
                              page.locator(f"{INSPECTOR} details.notion-logs .notion-actions button").count() == 0
                              and page.locator(
                                  f"{INSPECTOR} details.notion-logs .notion-actions").count() == 0
                              and "confirm batch absent" not in lowered, {})
                receipt.check(f"{name}.capability_note_shown",
                              "only workspace owners with the integration capability" in lowered, {})
                receipt.check(f"{name}.mirror_panel_read_only",
                              page.locator(
                                  f"{INSPECTOR} section.notion-panel .notion-actions button").count() == 0
                              and "only workspace owners can change the notion binding"
                              in page.locator(f"{INSPECTOR} section.notion-panel").inner_text().lower(), {})
                if shot:
                    focus_panel(page)
                    browser.shot(page, shot, width=1366, height=900)
                page.close()
                receipt.equal(f"{name}.browser_talked_only_to_the_owned_loopback_origin",
                              external_hosts(browser), [])

        # Direct, real-identity writes: refused by authorization, and nothing durable changed.
        workspace_for = {"member": shared, "viewer": shared, "wsowner": owner_ws}
        run_for = {"member": ack_run, "viewer": ack_run, "wsowner": fx.runs["owner"]}
        for name, login in (("member", MEMBER), ("viewer", VIEWER), ("wsowner", WS_OWNER)):
            path = f"/v1/workspaces/{workspace_for[name]}/runs/{run_for[name]}/notion/logs/sync"
            status, _ = http_json(fx.origin, path, method="POST", headers={"X-QA-Actor": login})
            receipt.equal(f"{name}.direct_sync_post_refused", status, 403)
            status_with_origin, _ = http_json(fx.origin, path, method="POST",
                                              headers={"X-QA-Actor": login, "Origin": PUBLIC_URL})
            receipt.equal(f"{name}.direct_sync_post_refused_with_configured_origin",
                          status_with_origin, 403)
            status_confirm, _ = http_json(
                fx.origin, path.replace("/sync", "/confirm-absent"), method="POST",
                body={"reason": "qa fixture checked the page"}, headers={"X-QA-Actor": login})
            receipt.equal(f"{name}.direct_confirm_absent_refused", status_confirm, 403)
            # The same bounded write WITH the configured origin: this is the shape a real
            # browser sends, so the refusal above cannot be an origin-guard artefact.
            status_confirm_origin, _ = http_json(
                fx.origin, path.replace("/sync", "/confirm-absent"), method="POST",
                body={"reason": "qa fixture checked the page"},
                headers={"X-QA-Actor": login, "Origin": PUBLIC_URL})
            receipt.equal(f"{name}.direct_confirm_absent_refused_with_configured_origin",
                          status_confirm_origin, 403)
        receipt.equal("roles.no_job_created_by_any_refused_write", len(fx.jobs()), len(jobs_before))
        receipt.check("roles.cached_state_unchanged_by_refused_writes",
                      all(fx.log_status("shared", key).get("state") == "SYNCED" for key in ("ack",))
                      and fx.log_status("owner", "owner").get("state") == "SYNCED",
                      {"shared": fx.log_status("shared", "ack"),
                       "owner": fx.log_status("owner", "owner")})
        entries = access_entries(fx.access_log)
        receipt.check("roles.member_read_was_authorized",
                      bool([row for row in entries if row["method"] == "GET"
                            and row["path"].endswith(f"runs/{ack_run}/notion/logs")
                            and row["status"] == 200]), {})
        receipt.check("roles.no_unexpected_http_status",
                      not bad_statuses(entries, allowed=(("/favicon.ico", 404),
                                                         *[(f"/v1/workspaces/{workspace_for[name]}/runs/"
                                                            f"{run_for[name]}/notion/logs/sync", 403)
                                                           for name in ("member", "viewer", "wsowner")],
                                                         *[(f"/v1/workspaces/{workspace_for[name]}/runs/"
                                                            f"{run_for[name]}/notion/logs/confirm-absent", 403)
                                                           for name in ("member", "viewer", "wsowner")])),
                      bad_statuses(entries)[:5])
        receipt.note("These are local auth smoke checks against the real catalog membership and "
                     "the shared-mode identity shim. They are not G3 multi-device evidence.")
    return receipt


def scenario_switch(shots: Path) -> Receipt:
    """Real App navigation across two runs and two workspaces moves the panel with it."""
    receipt = Receipt("switch")
    with fixture("switch", actor_login=COORDINATOR, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shared, other = fx.workspaces["shared"], fx.workspaces["other"]
        ack_run, pin_run, other_run = fx.runs["ack"], fx.runs["pin"], fx.runs["other"]
        with InstalledBrowser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            open_app(page, fx, SHARED[0])

            open_run(page, ack_run)
            wait_log_panel(page, "acknowledged through #1")
            first_summary = summary_text(page)
            receipt.check("switch.first_run_state",
                          "acknowledged through #1" in first_summary and "Synced" in first_summary,
                          first_summary[:160])
            receipt.check("switch.first_run_has_no_pinned_batch",
                          "none pinned" in log_body(page).lower(), {})

            open_run(page, pin_run)
            wait_log_panel(page, "batch #2-#3")
            second_summary = summary_text(page)
            receipt.check("switch.second_run_state_follows_selection",
                          "batch #2-#3" in second_summary and "Queued" in second_summary
                          and "acknowledged through #1" in second_summary, second_summary[:160])
            pin_nest = nest_report(page)
            receipt.check("switch.panel_remounted_collapsed_for_the_new_run",
                          pin_nest["open"] is False and pin_nest["inside_mirror"] is True, pin_nest)
            receipt.check("switch.previous_run_state_gone",
                          "none pinned" not in log_body(page).lower(), {})

            select_workspace(page, OTHER[0])
            before_other = len(access_entries(fx.access_log))
            open_run(page, other_run)
            wait_log_panel(page, "retained #1-#2")
            third_summary = summary_text(page)
            receipt.check("switch.other_workspace_run_state",
                          "acknowledged through #2" in third_summary
                          and "retained #1-#2" in third_summary, third_summary[:160])
            receipt.check("switch.other_workspace_has_no_shared_run_state",
                          "batch #2-#3" not in third_summary, {})
            entries = access_entries(fx.access_log)
            new_reads = [row for row in entries[before_other:]
                         if row["method"] == "GET" and row["path"].endswith("/notion/logs")]
            receipt.check("switch.no_reads_for_the_abandoned_workspace",
                          bool(new_reads) and all(f"/runs/{other_run}/notion/logs" in row["path"]
                                                  for row in new_reads),
                          [row["path"] for row in new_reads][:4])
            receipt.check("switch.only_the_selected_run_is_rendered",
                          page.locator(f"{INSPECTOR} .panel-head .eyebrow",
                                       has_text=other_run).count() == 1
                          and page.locator(f"{INSPECTOR} details.notion-logs").count() == 1, {})
            receipt.check("switch.no_nan_or_undefined",
                          no_nan_or_undefined(page) == {"nan": False, "undefined": False}, {})
            receipt.check("switch.no_horizontal_overflow",
                          horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"], {})
            focus_panel(page)
            receipt.evidence["screenshots"] = [browser.shot(page, "n2-int-switch-other-1366x900.png",
                                                            width=1366, height=900)]
            receipt.equal("switch.reads_stayed_on_the_owned_origin", external_hosts(browser), [])
            receipt.evidence["log_reads_per_workspace"] = {
                "shared": len(read_status_gets(entries, rf"^/v1/workspaces/{shared}/runs/.*/notion/logs$")),
                "other": len(read_status_gets(entries, rf"^/v1/workspaces/{other}/runs/.*/notion/logs$"))}
    return receipt


SCENARIOS = {"owner": scenario_owner, "roles": scenario_roles, "switch": scenario_switch}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS))
    args = parser.parse_args(argv)

    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    report = {"shots": str(shots_dir), "git": git_head(), "sources": source_hashes(),
              "dist_index": (DIST / "index.html").is_file(), "scenarios": [],
              "fixture_vs_live": {
                  "fixture": ["workspace/run rows, notion_mirror binding, notion_run_mirrors page "
                              "maps, notion_log_syncs status rows and run_logs in the temporary "
                              "workspace SQLite files",
                              "the provider adapter (FakeNotion): offline and never called"],
                  "real": ["the built frontend bundle served by the real app",
                           "the real FastAPI routes with real authorization and catalog membership",
                           "a real Chromium rendering and requesting the real DOM",
                           "real per-workspace SQLite files and a real temporary catalog"],
                  "live_traffic": "none: no Kaggle, Notion, W&B, SDK or network peer is contacted",
                  "identity": "real catalog membership + the shared-mode identity header injected by "
                              "the QA-only loopback shim (localhost auth smoke, not G3)",
                  "not_covered": ["multi-device Tailscale G3 (deferred by the requester)",
                                  "narrow or mobile layout", "live provider round trips"]}}
    try:
        _assert_no_process_kill_code()
        if not (DIST / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(DIST)})
        for name in (args.only or list(SCENARIOS)):
            began = time.time()
            receipt = SCENARIOS[name](shots_dir)
            entry = receipt.as_dict()
            entry["seconds"] = round(time.time() - began, 1)
            report["scenarios"].append(entry)
            print(f"[{name}] {entry['passed']} passed, {entry['failed']} failed ({entry['seconds']}s)",
                  flush=True)
    except QAError as exc:
        report["qa_error"] = {"category": exc.category, "receipt": exc.receipt}
    except Exception as exc:                                     # noqa: BLE001 - report, never swallow
        import traceback
        report["unexpected_error"] = {"type": type(exc).__name__, "message": str(exc),
                                      "traceback": traceback.format_exc()}

    failures = sum(item["failed"] for item in report["scenarios"])
    report["screenshots"] = [{"name": item.name, "bytes": item.stat().st_size, "size": png_size(item)}
                             for item in sorted(shots_dir.glob("*.png"))]
    browser_receipts = [item["evidence"]["browser"] for item in report["scenarios"]
                        if item["evidence"].get("browser")]
    profiles_removed = all(item.get("profile_removed") is True for item in browser_receipts)
    ran = list(args.only or SCENARIOS)
    leftovers = sorted(str(path) for path in Path(tempfile.gettempdir()).glob("n2-int-*"))
    # Only this run's own directories are a cleanup failure; anything else found there is
    # reported as evidence, never attributed to this run.
    own_leftovers = [path for path in leftovers
                     if any(Path(path).name.startswith(f"n2-int-{label}-") for label in ran)]
    report["cleanup"] = {"browser_profiles_removed": profiles_removed,
                         "browser_receipts": browser_receipts,
                         "leftover_n2_int_dirs": leftovers,
                         "leftover_owned_by_this_run": own_leftovers}
    report["failed_checks"] = [{"scenario": item["scenario"], "check": check["name"],
                                "detail": check["detail"]}
                               for item in report["scenarios"] for check in item["checks"]
                               if not check["ok"]]
    report["result"] = "PASS" if not failures and "qa_error" not in report \
        and "unexpected_error" not in report and len(report["scenarios"]) == len(ran) \
        and profiles_removed and not own_leftovers else "FAIL"
    report_path = shots_dir / "n2-integration-qa-report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: report[key] for key in
                      ("result", "shots", "git", "failed_checks", "cleanup", "qa_error",
                       "unexpected_error") if key in report}, indent=2, default=str))
    print(f"report: {report_path}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
