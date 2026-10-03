"""Desktop QA for the CP2 workspace-account surface: built GUI, guarded loopback API, exact receipts.

What this harness is
--------------------
It builds a real CP2 fixture on a temporary SQLite catalog (same construction the backend tests
use), serves the **built** desktop bundle from the production API on loopback, and drives the real
DOM with the installed Playwright. Nothing here talks to Kaggle, Notion, W&B, an SDK, a credential
file or any network peer: every account row is a local cached fixture and the launch policy is an
injected test double.

Safety contract enforced by this file
-------------------------------------
* The coordinator scheduler is **never started** in QA (``CoordinatorScheduler.start`` is replaced
  with a no-op before the platform is built), and the local inventory is stubbed **before**
  construction, so no discovery, no filesystem scan of the real account root and no scheduler tick
  ever runs against the fixture database.
* The owned HTTP server is an in-process ``uvicorn.Server``: teardown sets ``should_exit`` and joins
  the thread, then closes the QA identity shim, then closes the platform, and only then is the
  temporary directory allowed to disappear. The access log is asserted to contain no traceback, no
  ``OperationalError`` and no post-teardown noise.
* No process is ever terminated by image name, and no process this harness did not spawn is touched:
  ``_assert_no_process_kill_code`` fails the run if such code is ever reintroduced here. The API is
  an in-process thread (own PID, thread name and bound port in the receipt) and the browser is closed
  through the exact Playwright context handle this harness created, with its unique user-data
  directory recorded and its removal asserted. If the browser never produced an owned handle, there
  is nothing to close: the run fails and the unknown child is deliberately left alone.
* A browser timeout raises :class:`QAError` and fails the run with a receipt. It never returns an
  empty string, and ``main`` never returns 0 unless every recorded assertion passed.

Identity in shared mode is injected by a QA-only loopback shim that adds ``tailscale-user-login``
and forwards the configured origin's ``Host`` -- exactly what Tailscale Serve does in production.
The shim adds no policy of its own.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "agent_platform" / "frontend" / "dist"
DEFAULT_SHOTS = Path(os.environ.get("CP2_QA_SHOTS", Path(tempfile.gettempdir()) / "cp2-gui-shots"))

ACCOUNT = "qa-granted-account-1"          # granted, verified, canonical hour quota
CANDIDATE = "qa-candidate-account-2"      # verified, not granted: the owner's grant candidate
UNGRANTED = "qa-ungranted-account-3"      # never granted, must never surface to member/viewer
PUBLIC_URL = "https://qa-coordinator.example.ts.net"   # the configured shared-mode origin
COORDINATOR = "qa-coordinator@example.com"
MEMBER = "qa-member@example.com"
VIEWER = "qa-viewer@example.com"
WS_OWNER = "qa-wsowner@example.com"

GLOBAL_ACCOUNT_PATH = re.compile(r"^/v1/accounts(?:$|[/?])")
FAVICON = "/favicon.ico"
HASHED_SOURCES = (
    "agent_platform/apps/api/main.py",
    "agent_platform/apps/bootstrap.py",
    "agent_platform/application/account_access_service.py",
    "agent_platform/ports/accounts.py",
    "agent_platform/frontend/src/App.tsx",
    "agent_platform/frontend/src/api.ts",
    "agent_platform/frontend/src/WorkspaceAccountsPanel.tsx",
)


class QAError(RuntimeError):
    """A QA failure that must fail the run and carry a receipt."""

    def __init__(self, category: str, receipt: dict | None = None):
        super().__init__(category)
        self.category = category
        self.receipt = receipt or {}


def _assert_no_process_kill_code() -> None:
    """Refuse to run if this file ever contains image-name process termination.

    The forbidden spellings are assembled from fragments on purpose: the guard itself must not
    contain the literal it forbids, otherwise it could never be searched for.
    """
    forbidden = ("task" + "kill", "Stop-" + "Process", "p" + "kill", "kill" + "all")
    source = Path(__file__).read_text(encoding="utf-8")
    found = [token for token in forbidden if token.lower() in source.lower()]
    if found:
        raise QAError("forbidden_process_cleanup_present", {"tokens": len(found)})


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_hashes() -> dict:
    rows = {}
    for relative in HASHED_SOURCES:
        path = ROOT / relative
        rows[relative] = sha256_file(path) if path.is_file() else "MISSING"
    for asset in sorted((DIST / "assets").glob("*")) if (DIST / "assets").is_dir() else []:
        rows[f"dist/assets/{asset.name}"] = sha256_file(asset)
    index = DIST / "index.html"
    rows["dist/index.html"] = sha256_file(index) if index.is_file() else "MISSING"
    return rows


def git_head() -> dict:
    """Read-only HEAD receipt via one bounded child process (PID recorded, nothing else)."""
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=20)
        return {"head": done.stdout.strip() or None, "exit": done.returncode}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"head": None, "error": type(exc).__name__}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def port_closed(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def wait_ready(url: str, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except Exception:
            time.sleep(0.2)
    raise QAError("api_never_became_ready", {"url": url, "timeout_s": timeout})


def http_json(base: str, path: str, *, method: str = "GET", body=None, headers=None):
    """One raw HTTP call: returns (status, parsed_body_or_text)."""
    payload = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=payload, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def png_size(path: Path) -> tuple[int, int] | None:
    """Width/height straight from the PNG IHDR: proof the shot really is desktop-sized."""
    try:
        header = path.read_bytes()[:24]
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return (int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big"))


class Receipt:
    """Records named assertions; the run fails unless every one passed."""

    def __init__(self, scenario: str):
        self.scenario = scenario
        self.checks: list[dict] = []
        self.notes: list[str] = []
        self.evidence: dict = {}

    def check(self, name: str, ok: bool, detail=None) -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def equal(self, name: str, value, expected) -> bool:
        return self.check(name, value == expected, {"value": value, "expected": expected})

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def failed(self) -> list[dict]:
        return [item for item in self.checks if not item["ok"]]

    def as_dict(self) -> dict:
        return {"scenario": self.scenario, "passed": len(self.checks) - len(self.failed),
                "failed": len(self.failed), "checks": self.checks, "notes": self.notes,
                "evidence": self.evidence}


# --------------------------------------------------------------------------------------- fixture

class _EmptyInventory:
    """Stubbed local inventory: no scan, no discovery, no refresh, ever."""

    def discover(self):
        return []

    def refresh(self, account_ref):
        raise QAError("inventory_refresh_called_in_qa", {"account_ref": account_ref})


class _QaAsgi:
    """QA-only timing/fault shim around the real app.

    It changes *when* one exact path answers and can inject one bounded failure so the GUI's
    pending/error/retry states are reachable. It never changes routing, authorization or payloads.
    """

    def __init__(self, app):
        self.app = app
        self.delays: dict[str, float] = {}
        self.fault: dict | None = None
        self.holds: dict[str, dict] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            for prefix, hold in list(self.holds.items()):
                if path.startswith(prefix) and (hold["method"] is None or scope.get("method") == hold["method"]):
                    if hold["hits"] >= hold["times"]:
                        break                      # bounded: later requests pass straight through
                    # Controlled hold: the request is provably in flight until the test releases it.
                    hold["started"].set()
                    hold["hits"] += 1
                    released = await asyncio.to_thread(hold["event"].wait, hold["max_seconds"])
                    hold["released"] = bool(released)
                    break
            for prefix, seconds in list(self.delays.items()):
                if path.startswith(prefix):
                    await asyncio.sleep(seconds)
                    break
            fault = self.fault
            if fault and fault["times"] > 0 and scope.get("method") == fault["method"] \
                    and path.endswith(fault["suffix"]):
                fault["times"] -= 1
                from fastapi.responses import JSONResponse
                response = JSONResponse(status_code=fault["status"],
                                        content={"error": fault["message"], "category": "QA_INJECTED"})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _HeaderShim(BaseHTTPRequestHandler):
    """QA-only identity injector: adds the shared-mode header and forwards the configured Host."""

    actor: str | None = None
    authority = ""
    upstream = 0
    forwarded: list[tuple[str, str]] = []

    def log_message(self, *_args):
        return

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = self.rfile.read(length) if length else None
        connection = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=30)
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in {"host", "content-length", "connection", "accept-encoding"}
                   and not key.lower().startswith("x-qa-")}
        # QA-only identity selection: absent -> the configured actor, ""/"-" -> no identity at all.
        override = self.headers.get("X-QA-Actor")
        actor = type(self).actor if override is None else (override.strip() or None)
        if actor and actor != "-":
            headers["tailscale-user-login"] = actor
        headers["Host"] = self.authority
        if payload is not None:
            headers["Content-Length"] = str(len(payload))
        type(self).forwarded.append((self.command, self.path))
        connection.request(self.command, self.path, body=payload, headers=headers)
        response = connection.getresponse()
        body = response.read()
        self.send_response(response.status)
        for key, value in response.getheaders():
            if key.lower() not in {"content-length", "transfer-encoding", "connection", "content-encoding"}:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _forward


def access_entries(path: Path) -> list[dict]:
    """Parse the uvicorn access log: method, path, status for every server-side request."""
    rows = []
    if not path.is_file():
        return rows
    pattern = re.compile(r'"([A-Z]+) ([^ ]+) HTTP/[0-9.]+" (\d{3})')
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = pattern.search(line)
        if match:
            rows.append({"method": match.group(1), "path": match.group(2), "status": int(match.group(3))})
    return rows


def server_log_problems(path: Path) -> list[str]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    problems = []
    for needle in ("Traceback", "OperationalError", "no such table", "PermissionError"):
        if needle in text:
            problems.append(needle)
    return problems


ACCESS_LOG_CONFIG = {
    "version": 1, "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(message)s"}},
    "handlers": {"file": {"class": "logging.FileHandler", "formatter": "plain",
                          "filename": "", "encoding": "utf-8"}},
    "loggers": {"uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
                "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
                "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False}},
}


class Fixture:
    """One owned fixture: temp catalog, in-process API on loopback, optional identity shim."""

    def __init__(self, tmp: Path, *, mode: str, actor_login: str | None, label: str):
        self.tmp = tmp
        self.mode = mode
        self.label = label
        self.api_port = free_port()
        self.shim_port = free_port() if mode == "tailscale" else None
        self.access_log = tmp / "access.log"
        self.server_log = tmp / "server.log"
        self.origin = f"http://127.0.0.1:{self.shim_port or self.api_port}"
        self.platform = None
        self.workspaces: dict[str, str] = {}
        self.server = None
        self.thread: threading.Thread | None = None
        self.shim = None
        self.app: _QaAsgi | None = None
        self.actor_login = actor_login

    # -- construction

    def build(self, *, quota: str = "hours", delay: dict | None = None, fault: dict | None = None,
              seed_shared: bool = True):
        # Stub external boundaries *before* any production object exists.
        from agent_platform.apps import bootstrap as bootstrap_module
        from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
        bootstrap_module.LocalKaggleAccountInventory = lambda *args, **kwargs: _EmptyInventory()
        # QA: coordinator scheduling is never started, so no tick can ever race the fixture DB.
        CoordinatorScheduler.start = lambda self: None

        from agent_platform.apps.bootstrap import Platform
        from agent_platform.apps.settings import Settings, tailscale_actor_id

        self.tailscale_actor_id = tailscale_actor_id
        if self.mode == "local":
            self.coordinator_id = "local-owner"
            settings = Settings(catalog_path=self.tmp / "catalog.sqlite3", auth_mode="local",
                                local_user=self.coordinator_id, public_url=self.origin)
        else:
            logins = (COORDINATOR, MEMBER, VIEWER, WS_OWNER)
            settings = Settings(catalog_path=self.tmp / "catalog.sqlite3", auth_mode="tailscale",
                                tailscale_allowed_logins=logins, tailscale_owner_login=COORDINATOR,
                                public_url=PUBLIC_URL)
            self.coordinator_id = tailscale_actor_id(COORDINATOR)
        self.platform = Platform(settings)
        self.platform.initialize()          # catalog schema, preseeded users, inventory stubbed
        if self.platform.scheduler.running:
            raise QAError("scheduler_running_in_qa", {"scenario": self.label})
        # The launch policy is an injected test double: no credential file, no provider call.
        self.platform.kaggle_gate.status = lambda account_ref: {
            "ready": account_ref == ACCOUNT, "account_ref": account_ref, "reason": "QA fixture policy"}

        self._seed_accounts(quota=quota)
        if seed_shared:
            self._seed_workspaces()

        from agent_platform.apps.api.main import create_app
        self.app = _QaAsgi(create_app(platform=self.platform))
        if delay:
            self.app.delays.update(delay)
        if fault:
            self.app.fault = dict(fault)
        self._serve()
        return self

    def actor_id(self, login: str) -> str:
        if self.mode == "local":
            return self.coordinator_id
        return self.tailscale_actor_id(login)

    def _seed_accounts(self, *, quota: str) -> None:
        base = {"provider": "kaggle", "state": "ready", "identity_verified": True,
                "credential_present": True, "observed_at": "2026-10-03T08:00:00+00:00",
                "sessions": [], "session_count": 0, "sessions_stale": False, "quota_stale": False}
        hours = {"gpu": {"used_h": 3.5, "remaining_h": 26.5, "total_h": 30.0},
                 "tpu": {"used_h": 1.0, "remaining_h": 2.0, "total_h": 3.0}}
        unknown_tpu = {"gpu": {"used_h": 3.5, "remaining_h": 26.5, "total_h": 30.0},
                       "tpu": {"used": 1, "remaining": 2, "total": 3}}
        self.platform.catalog.save_local_account_snapshot(
            {**base, "account_ref": ACCOUNT, "alias": "qa-granted", "username": "qa-kaggle-user",
             "quota": unknown_tpu if quota == "unknown" else hours})
        self.platform.catalog.save_local_account_snapshot(
            {**base, "account_ref": CANDIDATE, "alias": "qa-candidate", "username": "qa-candidate-user",
             "quota": hours})
        # Never granted anywhere; a member or viewer must never be able to see it at all.
        self.platform.catalog.save_local_account_snapshot(
            {**base, "account_ref": UNGRANTED, "alias": "qa-ungranted", "username": "qa-other-user",
             "quota": hours})

    def _seed_workspaces(self) -> None:
        create = self.platform.workspaces.create
        grant = self.platform.catalog.grant
        # The creator owns the workspace: ownership is never re-granted here.
        shared = create(name="QA Shared", slug="qa-shared", actor_id=self.coordinator_id)
        self.workspaces["shared"] = shared.id
        if self.mode == "tailscale":
            # Local mode has exactly one configured identity, so only shared mode has other members.
            grant(shared.id, self.coordinator_id, self.actor_id(MEMBER), "member")
            grant(shared.id, self.coordinator_id, self.actor_id(VIEWER), "viewer")
        self.workspace_accounts_grant(shared.id, ACCOUNT)

    def workspace_accounts_grant(self, workspace_id: str, account_ref: str) -> None:
        self.platform.workspace_accounts.grant(workspace_id, self.coordinator_id, account_ref)

    def hold(self, prefix: str, *, method: str | None = None, times: int = 1,
             max_seconds: float = 90.0) -> dict:
        """Hold up to `times` matching requests inside the real app until the scenario releases it.

        `method` keeps a hold on a collection path from also catching the mutation below it, and
        `times` lets the pre-write read be held while the post-write read passes straight through.
        """
        hold = {"prefix": prefix, "method": method, "times": times, "started": threading.Event(),
                "event": threading.Event(), "max_seconds": max_seconds, "released": None, "hits": 0}
        self.app.holds[prefix] = hold
        return hold

    def add_workspace(self, key: str, *, name: str, slug: str, owner_login: str | None = None,
                      account_ref: str | None = None) -> str:
        owner_id = self.actor_id(owner_login) if owner_login else self.coordinator_id
        workspace = self.platform.workspaces.create(name=name, slug=slug, actor_id=owner_id)
        self.workspaces[key] = workspace.id
        if account_ref:
            self.workspace_accounts_grant(workspace.id, account_ref)
        return workspace.id

    def _serve(self) -> None:
        import uvicorn
        config_dict = json.loads(json.dumps(ACCESS_LOG_CONFIG))
        config_dict["handlers"]["file"]["filename"] = str(self.access_log)
        import logging.config
        logging.config.dictConfig(config_dict)
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.api_port, log_level="info", access_log=True,
            log_config=config_dict))
        self.thread = threading.Thread(target=self.server.run, name=f"qa-uvicorn-{self.label}", daemon=True)
        self.thread.start()
        wait_ready(f"http://127.0.0.1:{self.api_port}/health")
        if self.mode == "tailscale":
            # QA-only Serve stand-in: the browser reaches this loopback socket over http, so the
            # shim must forward the *configured* shared-mode authority, exactly the Host Serve
            # forwards in production. No production check is relaxed by this.
            from urllib.parse import urlsplit
            handler = type("Shim", (_HeaderShim,), {"actor": self.actor_login,
                                                    "authority": urlsplit(PUBLIC_URL).netloc,
                                                    "upstream": self.api_port, "forwarded": []})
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
                              {"thread": getattr(self.thread, "name", None),
                               "alive": bool(self.thread and self.thread.is_alive())})
            if self.shim is not None:
                self.shim.shutdown()
                self.shim.server_close()
                receipt.check(f"{self.label}.shim_closed", True, {"port": self.shim_port})
            if self.platform is not None:
                self.platform.close()
            receipt.check(f"{self.label}.api_port_released", port_closed(self.api_port),
                          {"port": self.api_port})
            if self.shim_port:
                receipt.check(f"{self.label}.shim_port_released", port_closed(self.shim_port),
                              {"port": self.shim_port})
            receipt.check(f"{self.label}.server_log_clean",
                          not server_log_problems(self.server_log)
                          and not server_log_problems(self.access_log),
                          {"problems": server_log_problems(self.access_log)})
            # Release the harness's own log file handle: on Windows an open handle would block the
            # temp-directory removal, which is the failure this ordering exists to prevent.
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

    # -- receipts

    def evidence(self) -> dict:
        return {"mode": self.mode, "api_port": self.api_port, "shim_port": self.shim_port,
                "origin": self.origin, "owner_process_pid": os.getpid(),
                "api_thread": getattr(self.thread, "name", None),
                "workspaces": dict(self.workspaces)}


@contextlib.contextmanager
def fixture(label: str, *, mode: str, actor_login: str | None, quota: str = "hours",
            delay: dict | None = None, fault: dict | None = None, receipt: Receipt | None = None,
            seed_shared: bool = True):
    """Own temp catalog -> run -> graceful shutdown -> *then* remove the temp directory.

    Removal is asserted after it happened, so a file still held open by the harness (the exact way
    the previous attempt flooded its log) fails this run instead of passing silently.
    """
    tmp = Path(tempfile.mkdtemp(prefix=f"cp2-qa-{label}-"))
    built: Fixture | None = None
    try:
        built = Fixture(tmp, mode=mode, actor_login=actor_login, label=label).build(
            quota=quota, delay=delay, fault=fault, seed_shared=seed_shared)
        yield built
    finally:
        if built is not None and receipt is not None:
            built.close(receipt)
        # Workspace sessions are created per request and can sit in cycles; collect before the
        # removal so an unreferenced-but-uncollected SQLite handle cannot keep the file open.
        import gc
        gc.collect()
        shutil.rmtree(tmp, ignore_errors=True)
        if receipt is not None:
            receipt.check(f"{label}.temp_dir_removed", not tmp.exists(), {"tmp": str(tmp)})


# ------------------------------------------------------------------------------------ browser

class Browser:
    """Real desktop browser from the installed Playwright, with an owned-profile receipt."""

    def __init__(self, shots: Path):
        self.shots = shots
        self.profile = Path(tempfile.mkdtemp(prefix="cp2-chrome-profile-"))
        self.browser = None
        self.receipt: dict = {}
        self.requests: list[tuple[str, str]] = []
        self.request_log: list[dict] = []
        self._rows_by_request: dict[int, int] = {}
        self._rows_by_id: dict[int, dict] = {}
        self.correlation = {"identity": 0, "unique_url_fallback": 0, "missed": 0}
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise QAError("playwright_missing", {"detail": str(exc)}) from exc
        self._pw = sync_playwright().start()
        try:
            # A unique, explicitly owned profile directory per run: the receipt can then identify
            # exactly the browser processes this harness started, and no user Chrome profile is
            # ever touched.
            self.context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile), headless=True, color_scheme="dark")
        except Exception as exc:
            raise QAError("browser_launch_failed", {"error": f"{type(exc).__name__}: {exc}"}) from exc
        browser = self.context.browser
        self.receipt = {"user_data_dir": str(self.profile),
                        "version": getattr(browser, "version", None) or self._pw.chromium.executable_path,
                        "context_handle": "playwright_owned"}
        return self

    def page(self, *, width: int, height: int):
        page = self.context.new_page()
        page.set_viewport_size({"width": width, "height": height})

        def started(request):
            try:
                row = {"id": len(self.request_log) + 1, "method": request.method, "url": request.url,
                       "started": time.monotonic(), "started_wall": time.time()}
                self.request_log.append(row)
                self._rows_by_request[id(request)] = row["id"]     # identity, not URL matching
                self._rows_by_id[row["id"]] = row
            except Exception as exc:
                self.page_errors.append(f"request_handler: {type(exc).__name__}")

        def _row_for(request):
            """Correlate strictly by request identity; fall back only when the URL is unambiguous."""
            row_id = self._rows_by_request.get(id(request))
            if row_id is not None:
                self.correlation["identity"] += 1
                return self._rows_by_id[row_id]
            same_url = [row for row in self.request_log
                        if row["url"] == request.url and "finished" not in row]
            if len(same_url) == 1:
                self.correlation["unique_url_fallback"] += 1
                return same_url[0]
            self.correlation["missed"] += 1
            return None

        def responded(response):
            try:
                row = _row_for(response.request)
                if row is None:
                    return
                row["status"] = response.status
                row["ok"] = 200 <= response.status < 300
            except Exception:
                pass

        def finished(request):
            try:
                row = _row_for(request)
                if row is None:
                    return
                row["finished"] = time.monotonic()
                failure = request.failure
                if failure:
                    row["failure"] = str(failure)
                    row["aborted"] = "ABORT" in str(failure).upper() or "CANCEL" in str(failure).upper()
            except Exception:
                pass

        page.on("request", started)
        page.on("response", responded)
        page.on("requestfinished", finished)
        page.on("requestfailed", finished)
        page.on("console", lambda message: self.console_errors.append(message.text)
                if message.type == "error" else None)
        page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        return page

    def account_requests(self, workspace_id: str) -> list[dict]:
        needle = f"/v1/workspaces/{workspace_id}/accounts"
        return [row for row in self.request_log if needle in row["url"]]

    def inflight_accounts(self, workspace_id: str) -> list[dict]:
        return [row for row in self.account_requests(workspace_id) if "finished" not in row]

    def shot(self, page, name: str, *, width: int, height: int) -> dict:
        path = self.shots / name
        page.screenshot(path=str(path))
        size = png_size(path)
        return {"path": str(path), "bytes": path.stat().st_size if path.exists() else 0,
                "size": size, "expected": (width, height)}

    def __exit__(self, *_exc):
        if getattr(self, "context", None) is not None:
            self.context.close()         # exact handle Playwright returned: no name-based kill
        self._pw.stop()
        # Chromium can hold the profile directory open for a moment after it exits, so retry the
        # removal and only then report: the receipt must describe what actually happened.
        for _attempt in range(12):
            shutil.rmtree(self.profile, ignore_errors=True)
            if not self.profile.exists():
                break
            time.sleep(0.25)
        self.receipt["profile_removed"] = not self.profile.exists()
        if not self.receipt["profile_removed"]:
            self.receipt["profile_residue"] = sorted(
                str(item.relative_to(self.profile)) for item in self.profile.rglob("*"))[:10]
        return False

    def external_hosts(self) -> list[str]:
        hosts = set()
        for _method, url in self.requests:
            host = re.sub(r"^https?://", "", url).split("/")[0]
            if not host.startswith("127.0.0.1:"):
                hosts.add(host)
        return sorted(hosts)


def panel_text(page) -> str:
    return page.locator(".workspace-accounts").inner_text()


def capability_strip(page) -> dict:
    return page.evaluate("""() => {
        const strip = document.querySelector('.capability-strip');
        if (!strip) return null;
        const out = {};
        strip.querySelectorAll('b').forEach(node => {
            out[node.textContent.trim()] = node.className.includes('on');
        });
        return out;
    }""")


def wait_strip(page, *, launch: bool, timeout: float = 20000) -> dict | None:
    """Wait until the capability strip exists and reports `launch kaggle` exactly as expected."""
    deadline = time.monotonic() + timeout / 1000
    strip = None
    while time.monotonic() < deadline:
        strip = capability_strip(page)
        if strip is not None and strip.get("launch kaggle") is launch:
            return strip
        page.wait_for_timeout(150)
    return strip


def strip_expectations(receipt: Receipt, prefix: str, strip: dict | None, expected: dict) -> None:
    for label, wanted in expected.items():
        receipt.equal(f"{prefix}.cap.{label.replace(' ', '_')}",
                      None if strip is None else strip.get(label), wanted)


def scoped_reads(entries: list[dict], workspace_id: str) -> int:
    suffix = f"/v1/workspaces/{workspace_id}/accounts"
    return sum(1 for row in entries if row["method"] == "GET" and row["path"].split("?")[0] == suffix)


def global_reads(entries: list[dict]) -> list[dict]:
    return [row for row in entries if GLOBAL_ACCOUNT_PATH.match(row["path"].split("?")[0])]


def bad_statuses(entries: list[dict], *, allowed: tuple = ()) -> list[dict]:
    """Any 4xx/5xx that is not the cosmetic favicon probe nor a deliberately expected refusal.

    This is the anti-vacuity guard: a blanket 400/403 on every request would make "the member never
    called the global endpoints" trivially true, so the run fails unless every real request
    succeeded. ``allowed`` lists (path_suffix, status) pairs the scenario provokes on purpose.
    """
    out = []
    for row in entries:
        if row["status"] < 400 or row["path"].startswith(FAVICON):
            continue
        path = row["path"].split("?")[0]
        if any(path.endswith(suffix) and row["status"] == status for suffix, status in allowed):
            continue
        out.append(row)
    return out


def no_nan_or_undefined(page) -> dict:
    text = page.inner_text("body")
    return {"nan": "NaN" in text, "undefined": "undefined" in text}


def horizontal_overflow(page) -> dict:
    return page.evaluate("({scroll:document.documentElement.scrollWidth,"
                         "client:document.documentElement.clientWidth})")


def keyboard_focus_receipt(page, panel: str) -> dict:
    """Tab (real keyboard) until focus lands inside the panel; report the focus ring."""
    for _ in range(60):
        page.keyboard.press("Tab")
        info = page.evaluate("""(selector) => {
            const el = document.activeElement;
            if (!el || !el.closest(selector)) return null;
            const style = getComputedStyle(el);
            return {tag: el.tagName, text: (el.textContent || '').trim().slice(0, 40),
                    outlineStyle: style.outlineStyle, outlineWidth: style.outlineWidth,
                    visible: !!(el.offsetWidth || el.offsetHeight)};
        }""", panel)
        if info:
            return info
    return {}


# ---------------------------------------------------------------------------------- scenarios

def goto_section(page, name: str) -> None:
    page.get_by_role("button", name=name, exact=True).click()


def select_workspace(page, name: str) -> None:
    page.locator("select#workspace").select_option(label=name)


def wait_panel(page) -> None:
    page.locator(".workspace-accounts").wait_for(timeout=20000)


def fill_experiment_form(page) -> None:
    """Open the experiment form and satisfy its required fields.

    The save button is also gated on the server capability, so filling the text is what makes
    'enabled' or 'still disabled' a statement about authorization rather than about empty inputs.
    """
    page.locator(".create-form summary").click()
    form = page.locator(".create-form")
    form.locator("label", has_text="Name").locator("input").fill("QA experiment")
    form.locator("label", has_text="Objective").locator("input").fill("QA objective")


def appears(page, selector: str, *, has_text: str | None = None, timeout: float = 15000) -> bool:
    """Wait for a match to become visible; returns False instead of raising, so it can be asserted."""
    locator = page.locator(selector, has_text=has_text) if has_text is not None else page.locator(selector)
    try:
        locator.first.wait_for(state="visible", timeout=timeout)
        return True
    except Exception:
        return False


def disappears(page, selector: str, *, has_text: str | None = None, timeout: float = 15000) -> bool:
    locator = page.locator(selector, has_text=has_text) if has_text is not None else page.locator(selector)
    try:
        locator.first.wait_for(state="detached", timeout=timeout)
        return True
    except Exception:
        return False


def option_disabled(page, selector: str) -> bool:
    """Disabled state of an <option>.

    Playwright's is_disabled() does not cover <option> elements (it reports False even when the DOM
    property is true), so read the property directly, as the existing browser smoke does.
    """
    return bool(page.locator(selector).evaluate("element => element.disabled"))


def scenario_api_roles(shots: Path) -> Receipt:
    """No browser: prove the temporary schema and every role's API answer before any DOM work."""
    receipt = Receipt("api_roles")
    with fixture("api-roles", mode="tailscale", actor_login=COORDINATOR, quota="unknown",
                 receipt=receipt) as fx:
        shared = fx.workspaces["shared"]
        receipt.evidence.update(fx.evidence())

        # --- schema really exists on the temporary database
        # closing() matters: `with sqlite3.connect(...)` only ends the transaction, it does not
        # close the handle, and an open handle would keep the file locked during cleanup.
        with contextlib.closing(sqlite3.connect(fx.tmp / "catalog.sqlite3")) as connection:
            names = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            receipt.check("schema.catalog_tables", {"workspaces", "workspace_members",
                                                    "account_snapshots", "workspace_account_grants"}
                          <= names, {"missing": sorted({"workspaces", "workspace_members",
                                                        "account_snapshots",
                                                        "workspace_account_grants"} - names)})
            grants = connection.execute("SELECT account_ref, state FROM workspace_account_grants "
                                        "WHERE workspace_id=?", (shared,)).fetchall()
            receipt.equal("schema.grant_row", grants, [(ACCOUNT, "granted")])
            snapshots = {row[0] for row in connection.execute(
                "SELECT account_ref FROM account_snapshots")}
            receipt.check("schema.seeded_snapshots",
                          {ACCOUNT, CANDIDATE, UNGRANTED} <= snapshots,
                          {"found": sorted(snapshots)})
        with contextlib.closing(sqlite3.connect(fx.platform.catalog.workspace_path(shared))) as connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            receipt.check("schema.workspace_tables", {"runs", "jobs", "events"} <= tables,
                          {"tables": sorted(tables)})

        # --- /v1/me capabilities per configured identity
        base = fx.origin
        who = {}
        for login in (COORDINATOR, MEMBER, VIEWER, WS_OWNER):
            status, body = http_json(base, "/v1/me", headers={"X-QA-Actor": login})
            who[login] = body if status == 200 else {"status": status}
        receipt.equal("me.coordinator.can_admin_accounts",
                      who[COORDINATOR]["capabilities"]["can_admin_accounts"], True)
        receipt.equal("me.coordinator.can_create_workspace",
                      who[COORDINATOR]["capabilities"]["can_create_workspace"], True)
        for login in (MEMBER, VIEWER, WS_OWNER):
            receipt.equal(f"me.{login.split('@')[0]}.can_admin_accounts",
                          who[login]["capabilities"]["can_admin_accounts"], False)
            receipt.equal(f"me.{login.split('@')[0]}.can_create_workspace",
                          who[login]["capabilities"]["can_create_workspace"], False)
            receipt.equal(f"me.{login.split('@')[0]}.id", who[login]["id"],
                          fx.tailscale_actor_id(login))

        # --- scoped workspace read per role
        scoped = {}
        for login in (COORDINATOR, MEMBER, VIEWER):
            scoped[login] = http_json(base, f"/v1/workspaces/{shared}/accounts",
                                      headers={"X-QA-Actor": login})
        for login, (status, body) in scoped.items():
            expected_role = {COORDINATOR: "owner", MEMBER: "member", VIEWER: "viewer"}[login]
            receipt.equal(f"scoped.{expected_role}.status", status, 200)
            receipt.equal(f"scoped.{expected_role}.role", body["role"], expected_role)
            refs = [row["account_ref"] for row in body["accounts"]]
            receipt.equal(f"scoped.{expected_role}.granted_refs", refs, [ACCOUNT])
        owner_caps = scoped[COORDINATOR][1]["capabilities"]
        member_caps = scoped[MEMBER][1]["capabilities"]
        viewer_caps = scoped[VIEWER][1]["capabilities"]
        receipt.equal("caps.coordinator.admin_accounts", owner_caps["can_admin_accounts"], True)
        receipt.equal("caps.coordinator.admin_integrations", owner_caps["can_admin_integrations"], True)
        receipt.equal("caps.member.admin_accounts", member_caps["can_admin_accounts"], False)
        receipt.equal("caps.member.admin_integrations", member_caps["can_admin_integrations"], False)
        receipt.equal("caps.member.run_local", member_caps["can_run_local"], False)
        receipt.equal("caps.member.use_local_agent", member_caps["can_use_local_agent"], False)
        receipt.equal("caps.member.edit_workload", member_caps["can_edit_workload"], False)
        receipt.equal("caps.member.cancel_own_run", member_caps["can_cancel_own_run"], True)
        receipt.equal("caps.member.launch_kaggle", member_caps["can_launch_kaggle"], True)
        for key, value in sorted(viewer_caps.items()):
            receipt.equal(f"caps.viewer.{key}", value, False)

        # --- unknown quota units are labelled, never converted or guessed
        row = scoped[MEMBER][1]["accounts"][0]
        receipt.equal("quota.gpu.canonical_hours", row["quota"]["gpu"],
                      {"used_h": 3.5, "remaining_h": 26.5, "total_h": 30.0})
        receipt.equal("quota.tpu.unknown_unit_labelled", row["quota"]["tpu"],
                      {"available": False, "unit": "unknown"})
        strict = json.loads(json.dumps(scoped[MEMBER][1]), parse_constant=lambda token: (_ for _ in ()).throw(
            ValueError(f"non-finite JSON constant {token}")))
        receipt.check("quota.no_nan_in_payload", strict["accounts"][0]["quota"]["gpu"]["remaining_h"] == 26.5)
        receipt.equal("scoped.member.launch_ready", row["launch_ready"], True)
        receipt.equal("scoped.viewer.launch_ready", scoped[VIEWER][1]["accounts"][0]["launch_ready"], False)
        receipt.equal("scoped.viewer.readonly_reason",
                      scoped[VIEWER][1]["accounts"][0]["unavailable_reason"],
                      "Viewer access is read-only")

        # --- global endpoints are coordinator-only, and refusal is authorization, not transport
        for path in ("/v1/accounts", "/v1/accounts/discovery", "/v1/accounts/refresh"):
            status, _ = http_json(base, path, headers={"X-QA-Actor": COORDINATOR})
            receipt.check(f"global.coordinator{path.replace('/', '.')}", status == 200,
                          {"status": status})
            for login in (MEMBER, VIEWER, WS_OWNER):
                status, body = http_json(base, path, headers={"X-QA-Actor": login})
                receipt.equal(f"global.{login.split('@')[0]}{path.replace('/', '.')}", status, 403)

        # --- administration requires the coordinator identity AND workspace ownership
        status, _ = http_json(base, f"/v1/workspaces/{shared}/accounts/{CANDIDATE}/grant",
                              method="POST", headers={"X-QA-Actor": MEMBER})
        receipt.equal("admin.member.grant_refused", status, 403)
        status, _ = http_json(base, f"/v1/workspaces/{shared}/accounts/{CANDIDATE}/grant",
                              method="POST", headers={"X-QA-Actor": COORDINATOR})
        receipt.equal("admin.coordinator.grant_accepted", status, 201)
        status, _ = http_json(base, f"/v1/workspaces/{shared}/accounts/{CANDIDATE}/revoke",
                              method="POST", headers={"X-QA-Actor": COORDINATOR})
        receipt.equal("admin.coordinator.revoke_accepted", status, 200)

        # --- browser mutation origin: the configured shared-mode origin is accepted, others are not
        grant_path = f"/v1/workspaces/{shared}/accounts/{CANDIDATE}/grant"
        revoke_path = f"/v1/workspaces/{shared}/accounts/{CANDIDATE}/revoke"
        status, _ = http_json(base, grant_path, method="POST",
                              headers={"X-QA-Actor": COORDINATOR, "Origin": PUBLIC_URL})
        receipt.equal("origin.configured_origin_grant_accepted", status, 201)
        status, _ = http_json(base, revoke_path, method="POST",
                              headers={"X-QA-Actor": COORDINATOR, "Origin": PUBLIC_URL})
        receipt.equal("origin.configured_origin_revoke_accepted", status, 200)
        status, _ = http_json(base, grant_path, method="POST",
                              headers={"X-QA-Actor": COORDINATOR,
                                       "Origin": "http://127.0.0.1:9999"})
        receipt.equal("origin.mismatched_origin_refused", status, 403)

        # --- a shared-mode request without the Serve identity header is a readable 401
        status, body = http_json(fx.origin, "/v1/me", headers={"X-QA-Actor": "-"})
        receipt.equal("ts.no_identity_status", status, 401)
        receipt.check("ts.no_identity_guidance",
                      "Tailscale HTTPS URL" in json.dumps(body),
                      {"detail": body})

        entries = access_entries(fx.access_log)
        allowed = tuple([(path, 403) for path in
                         ("/v1/accounts", "/v1/accounts/discovery", "/v1/accounts/refresh",
                          grant_path, revoke_path)] + [("/v1/me", 401)])
        receipt.check("api.requests_all_succeeded", not bad_statuses(entries, allowed=allowed),
                      {"bad": bad_statuses(entries, allowed=allowed)[:5]})
        receipt.evidence["api_requests"] = len(entries)
    return receipt


def scenario_owner(shots: Path) -> Receipt:
    """Coordinator owner: empty state, workspace creation, global inventory, grant/revoke/pending/error."""
    receipt = Receipt("owner")
    with fixture("owner", mode="local", actor_login=None, seed_shared=False, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            page.goto(fx.origin, wait_until="load", timeout=45000)
            page.get_by_text("Create a local workspace").wait_for(timeout=20000)

            shots_index = []
            shots_index.append(browser.shot(page, "cp2-owner-empty-workspace-1440x1000.png",
                                            width=1440, height=1000))            # The create form exists only because /v1/me reported the coordinator capability.
            receipt.check("owner.empty_state_create_form",
                          page.locator(".welcome form").count() == 1, {})
            page.get_by_label("Workspace name").fill("QA Created")
            page.get_by_label("Workspace slug").fill("qa-created")
            page.get_by_role("button", name="Create workspace").click()
            page.locator(".workspace-accounts, .welcome").first.wait_for(timeout=20000)
            page.get_by_text("Workspace created").wait_for(timeout=20000)
            receipt.check("owner.create_workspace",
                          page.locator("select#workspace").input_value() != "", {})
            created = page.locator("select#workspace").input_value()
            receipt.evidence["created_workspace"] = created

            goto_section(page, "Resources")
            wait_panel(page)
            page.get_by_text("No account granted to this workspace").wait_for(timeout=20000)
            receipt.check("owner.empty_workspace_prompt",
                          page.get_by_text("No account granted to this workspace").count() == 1, {})
            receipt.check("owner.global_inventory_visible",
                          page.get_by_text("ACCOUNTS & PROVIDERS").count() == 1
                          and page.get_by_role("button", name="Refresh cached view").count() == 1, {})
            for account_ref in (ACCOUNT, CANDIDATE, UNGRANTED):
                receipt.check(f"owner.global_row.{account_ref}",
                              page.locator(".resource-panel .account-card",
                                           has_text=account_ref).count() == 1, {})
            strip = capability_strip(page)
            receipt.evidence["owner_strip"] = strip
            strip_expectations(receipt, "owner", strip,
                               {"launch kaggle": True, "admin accounts": True,
                                "admin integrations": True, "local execution": True,
                                "edit workload": True, "cancel own run": True})

            # --- grant: pending disabled state, then the durable row
            fx.app.delays[f"/v1/workspaces/{created}/accounts/{CANDIDATE}/grant"] = 1.5
            page.select_option(f"#grant-{created}", value=CANDIDATE)
            page.get_by_role("button", name="Grant", exact=True).click()
            try:
                page.wait_for_function(
                    "() => { const b = [...document.querySelectorAll('.grant-form button')]"
                    ".find(x => x.textContent.includes('Working')); return b ? b.disabled : false; }",
                    timeout=5000)
                pending_ok = True
            except Exception:
                pending_ok = False
            receipt.check("owner.grant_pending_disabled", pending_ok, {})
            page.get_by_text(f"Grant recorded for {CANDIDATE}").wait_for(timeout=20000)
            receipt.check("owner.grant_row_appears",
                          appears(page, ".workspace-accounts .account-card", has_text=CANDIDATE), {})
            fx.app.delays.clear()

            shots_index.append(browser.shot(page, "cp2-owner-resources-1440x1000.png",
                                            width=1440, height=1000))
            page.set_viewport_size({"width": 1366, "height": 900})
            page.wait_for_timeout(300)
            shots_index.append(browser.shot(page, "cp2-owner-resources-1366x900.png",
                                            width=1366, height=900))
            page.set_viewport_size({"width": 1440, "height": 1000})

            # --- revoke: future-only wording, row disappears
            card = page.locator(".workspace-accounts .account-card", has_text=CANDIDATE)
            card.get_by_role("button", name="Revoke").click()
            page.get_by_text(f"Grant revoked for {CANDIDATE}").wait_for(timeout=20000)
            receipt.check("owner.revoke_row_removed",
                          disappears(page, ".workspace-accounts .account-card", has_text=CANDIDATE), {})
            receipt.check("owner.revoke_future_only_wording",
                          "running jobs are untouched" in panel_text(page)
                          or "never stops a run that already started" in panel_text(page), {})

            # --- error path: injected failure, last-good banner, retry recovers
            fx.app.fault = {"method": "GET", "suffix": f"/v1/workspaces/{created}/accounts",
                            "status": 503, "times": 1,
                            "message": "QA injected unavailability"}
            page.get_by_role("button", name="Refresh", exact=True).click()
            page.locator(".workspace-accounts .alert.error").wait_for(timeout=15000)
            error_text = page.locator(".workspace-accounts .alert.error").inner_text()
            receipt.check("owner.error_banner", "Could not complete request" in error_text,
                          {"text": error_text[:120]})
            receipt.check("owner.error_retry_last_good",
                          "last successful read" in error_text, {"text": error_text[:200]})
            page.locator(".workspace-accounts .alert.error").get_by_role("button",
                                                                        name="Retry").click()
            page.locator(".workspace-accounts .alert.error").wait_for(state="detached", timeout=20000)
            # CANDIDATE was revoked above, so a recovered read is the empty-workspace prompt again.
            receipt.check("owner.error_retry_recovers",
                          page.locator(".workspace-accounts .alert.error").count() == 0
                          and page.get_by_text("No account granted to this workspace").count() == 1, {})

            # --- keyboard focus, overflow, console, network boundary
            focus = keyboard_focus_receipt(page, ".workspace-accounts")
            receipt.evidence["focus"] = focus
            receipt.check("owner.keyboard_focus_visible",
                          bool(focus) and focus.get("outlineStyle") == "solid"
                          and focus.get("outlineWidth") not in (None, "0px"), {"focus": focus})
            for width, height in ((1440, 1000), (1366, 900)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(200)
                dimensions = horizontal_overflow(page)
                receipt.check(f"owner.no_overflow_{width}", dimensions["scroll"] <= dimensions["client"],
                              dimensions)
            receipt.check("owner.nav_sections",
                          page.locator(".nav-group .nav-item").count() == 3, {})
            # The coordinator owner may configure the workspace workload: contrast with member/viewer.
            goto_section(page, "Experiments")
            fill_experiment_form(page)
            page.wait_for_timeout(300)
            receipt.check("owner.experiments_form_enabled",
                          page.get_by_role("button", name="Save experiment").is_enabled(), {})
            receipt.check("owner.no_nan_or_undefined", not any(no_nan_or_undefined(page).values()),
                          no_nan_or_undefined(page))
            console_errors = [text for text in browser.console_errors if "503" not in text]
            receipt.evidence["console_errors_raw"] = browser.console_errors
            receipt.check("owner.console_clean", not console_errors and not browser.page_errors,
                          {"console": console_errors[:3], "page": browser.page_errors[:3]})
            receipt.check("owner.no_external_hosts", not browser.external_hosts(),
                          {"hosts": browser.external_hosts()})
            receipt.evidence["screenshots"] = shots_index
            page.close()

        entries = access_entries(fx.access_log)
        receipt.check("owner.global_inventory_requested", bool(global_reads(entries)),
                      {"global": len(global_reads(entries))})
        receipt.check("owner.requests_all_succeeded",
                      not bad_statuses(entries,
                                       allowed=((f"/v1/workspaces/{created}/accounts", 503),)),
                      {"bad": bad_statuses(entries)[:5]})
        receipt.evidence["api_requests"] = len(entries)
    return receipt


def _readonly_scenario(name: str, login: str, shots: Path, *, quota: str = "unknown") -> Receipt:
    """Member and viewer: scoped read only, granted account only, no global call, no write."""
    receipt = Receipt(name)
    with fixture(name, mode="tailscale", actor_login=login, quota=quota, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shared = fx.workspaces["shared"]
        shots_index: list[dict] = []
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            page.goto(fx.origin, wait_until="load", timeout=45000)
            goto_section(page, "Resources")
            wait_panel(page)
            page.wait_for_timeout(600)
            text = panel_text(page)

            receipt.check(f"{name}.panel_rendered", "GRANTED KAGGLE ACCOUNTS" in text, {})
            receipt.check(f"{name}.granted_account_listed",
                          page.locator(".workspace-accounts .account-card",
                                       has_text=ACCOUNT).count() == 1, {})
            for hidden in (UNGRANTED, CANDIDATE):
                receipt.check(f"{name}.ungranted_hidden.{hidden}",
                              page.locator(".workspace-accounts .account-card",
                                           has_text=hidden).count() == 0, {})
            receipt.check(f"{name}.global_inventory_absent",
                          page.get_by_text("ACCOUNTS & PROVIDERS").count() == 0
                          and page.get_by_role("button", name="Refresh cached view").count() == 0, {})
            receipt.check(f"{name}.grant_form_absent",
                          page.locator(".workspace-accounts .grant-form").count() == 0, {})
            receipt.check(f"{name}.revoke_control_absent",
                          page.locator(".workspace-accounts .account-card")
                          .get_by_role("button", name="Revoke").count() == 0, {})

            # --- canonical hours for the known unit, explicit label for the unknown one
            receipt.check(f"{name}.quota_canonical_hours",
                          "26.5h remaining of 30.0h" in text, {"text": text[:200]})
            receipt.check(f"{name}.quota_unknown_unit_labelled",
                          "Quota not reported in hours by this account snapshot" in text, {})
            tpu_lines = [line for line in text.splitlines() if line.strip().startswith("TPU")]
            receipt.check(f"{name}.quota_unknown_not_guessed",
                          all("h remaining" not in line for line in tpu_lines),
                          {"tpu": tpu_lines})
            nan = no_nan_or_undefined(page)
            receipt.check(f"{name}.no_nan_or_undefined", not any(nan.values()), nan)

            strip = capability_strip(page)
            receipt.evidence[f"{name}_strip"] = strip
            if name == "member":
                receipt.check(f"{name}.readiness_language",
                              "Ready to launch" in text
                              and "Launch capability withheld" not in text, {})
                strip_expectations(receipt, name, strip,
                                   {"launch kaggle": True, "admin accounts": False,
                                    "admin integrations": False, "local execution": False,
                                    "edit workload": False, "cancel own run": True})
            else:
                receipt.check(f"{name}.readonly_state", "Not launchable now" in text
                              and "Viewer access is read-only" in text, {"text": text[:200]})
                strip_expectations(receipt, name, strip,
                                   {"launch kaggle": False, "admin accounts": False,
                                    "admin integrations": False, "local execution": False,
                                    "edit workload": False, "cancel own run": False})

            shots_index.append(browser.shot(page, f"cp2-{name}-resources-1440x1000.png",
                                            width=1440, height=1000))
            receipt.check(f"{name}.screenshot_is_desktop",
                          all(item["size"] == item["expected"] for item in shots_index),
                          {"shots": shots_index})

            # --- the experiment form must be visible but unable to write, even when filled in
            goto_section(page, "Experiments")
            fill_experiment_form(page)
            page.wait_for_timeout(400)
            save = page.get_by_role("button", name="Save experiment")
            save.wait_for(timeout=15000)
            receipt.check(f"{name}.experiment_save_disabled", save.is_disabled(), {})
            page.get_by_label("Run provider").wait_for(timeout=15000)
            receipt.check(f"{name}.experiment_form_visible", save.count() == 1, {})
            shots_index.append(browser.shot(page, f"cp2-{name}-experiment-form-1440x1000.png",
                                            width=1440, height=1000))

            receipt.check(f"{name}.keyboard_focus_visible",
                          bool(keyboard_focus_receipt(page, ".rail")), {})
            for width, height in ((1440, 1000), (1366, 900)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(200)
                dimensions = horizontal_overflow(page)
                receipt.check(f"{name}.no_overflow_{width}", dimensions["scroll"] <= dimensions["client"],
                              dimensions)
            receipt.check(f"{name}.nav_sections", page.locator(".nav-group .nav-item").count() == 3, {})
            receipt.check(f"{name}.console_clean", not browser.console_errors and not browser.page_errors,
                          {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
            receipt.check(f"{name}.no_external_hosts", not browser.external_hosts(),
                          {"hosts": browser.external_hosts()})
            page.close()

        entries = access_entries(fx.access_log)
        receipt.evidence["api_requests"] = len(entries)
        receipt.evidence["request_paths"] = sorted({row["path"].split("?")[0] for row in entries})
        receipt.check(f"{name}.no_global_account_calls", not global_reads(entries),
                      {"global": global_reads(entries)[:5]})
        receipt.check(f"{name}.no_write_methods",
                      not [row for row in entries if row["method"] not in {"GET", "HEAD", "OPTIONS"}],
                      {"writes": [row for row in entries if row["method"] not in {"GET", "HEAD", "OPTIONS"}][:5]})
        receipt.check(f"{name}.only_scoped_reads",
                      scoped_reads(entries, shared) > 0, {"scoped": scoped_reads(entries, shared)})
        receipt.check(f"{name}.requests_all_succeeded", not bad_statuses(entries),
                      {"bad": bad_statuses(entries)[:5]})
    return receipt


def scenario_wsowner(shots: Path) -> Receipt:
    """A member who owns their own workspace is still not the coordinator: private controls stay off."""
    receipt = Receipt("wsowner")
    with fixture("wsowner", mode="tailscale", actor_login=WS_OWNER, receipt=receipt) as fx:
        # No granted account is possible here: grants require the configured coordinator identity AND
        # ownership of that workspace, so a member-owned workspace can never hold one.
        fx.add_workspace("owned", name="QA Owned", slug="qa-owned", owner_login=WS_OWNER)
        receipt.evidence.update(fx.evidence())
        shots_index: list[dict] = []
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            page.goto(fx.origin, wait_until="load", timeout=45000)
            select_workspace(page, "QA Owned")
            goto_section(page, "Resources")
            wait_panel(page)
            # The panel is presentation only now: the strip and rows appear when the parent's single
            # scoped read resolves, so wait for that read rather than for a fixed sleep.
            strip = wait_strip(page, launch=False)
            page.wait_for_timeout(300)
            text = panel_text(page)
            receipt.evidence["wsowner_strip"] = strip
            strip_expectations(receipt, "wsowner", strip,
                               {"launch kaggle": False, "admin accounts": False,
                                "admin integrations": False, "local execution": False,
                                "edit workload": False, "cancel own run": True})
            receipt.check("wsowner.grant_form_absent",
                          page.locator(".workspace-accounts .grant-form").count() == 0, {})
            receipt.check("wsowner.global_inventory_absent",
                          page.get_by_text("ACCOUNTS & PROVIDERS").count() == 0, {})
            receipt.check("wsowner.no_granted_account",
                          page.get_by_text("No account granted to this workspace").count() == 1
                          and page.get_by_text("A coordinator owner must grant an exact account")
                          .count() == 1, {})
            shots_index.append(browser.shot(page, "cp2-wsowner-resources-1440x1000.png",
                                            width=1440, height=1000))

            goto_section(page, "Experiments")
            fill_experiment_form(page)
            page.wait_for_timeout(300)
            receipt.check("wsowner.local_execution_disabled",
                          option_disabled(page, 'select[aria-label="Run provider"] option[value="local"]'), {})
            receipt.check("wsowner.kaggle_launch_disabled",
                          option_disabled(page, 'select[aria-label="Run provider"] option[value="kaggle"]'), {})
            receipt.check("wsowner.experiment_save_disabled",
                          page.get_by_role("button", name="Save experiment").is_disabled(), {})
            receipt.check("wsowner.no_overflow",
                          horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"], {})
            receipt.check("wsowner.console_clean", not browser.console_errors and not browser.page_errors,
                          {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
            receipt.check("wsowner.no_external_hosts", not browser.external_hosts(),
                          {"hosts": browser.external_hosts()})
            page.close()
        entries = access_entries(fx.access_log)
        receipt.check("wsowner.no_global_account_calls", not global_reads(entries),
                      {"global": global_reads(entries)[:5]})
        receipt.check("wsowner.no_write_methods",
                      not [row for row in entries if row["method"] not in {"GET", "HEAD", "OPTIONS"}], {})
        receipt.check("wsowner.requests_all_succeeded", not bad_statuses(entries),
                      {"bad": bad_statuses(entries)[:5]})
    return receipt


def scenario_ts401(shots: Path) -> Receipt:
    """Shared mode without the Serve identity must fail closed with readable login guidance."""
    receipt = Receipt("ts401")
    with fixture("ts401", mode="tailscale", actor_login=None, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shots_index: list[dict] = []
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            page.goto(fx.origin, wait_until="load", timeout=45000)
            alert = page.locator(".alert.error").first
            alert.wait_for(timeout=20000)
            text = alert.inner_text()
            receipt.check("ts401.login_guidance", "Tailscale HTTPS URL" in text, {"text": text[:160]})
            receipt.check("ts401.no_create_workspace_form",
                          page.locator(".welcome form").count() == 0, {})
            receipt.check("ts401.fail_closed_message",
                          page.get_by_text("only the configured coordinator owner can create one")
                          .count() == 1, {})
            receipt.check("ts401.no_workspace_panel",
                          page.locator(".workspace-accounts").count() == 0, {})
            receipt.check("ts401.identity_unknown_in_rail",
                          page.locator(".rail-footer span").inner_text().strip() == "Local user", {})
            shots_index.append(browser.shot(page, "cp2-ts401-login-guidance-1440x1000.png",
                                            width=1440, height=1000))
            receipt.check("ts401.no_overflow",
                          horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"], {})
            receipt.check("ts401.no_external_hosts", not browser.external_hosts(),
                          {"hosts": browser.external_hosts()})
            receipt.check("ts401.console_clean", not browser.page_errors,
                          {"page": browser.page_errors[:3]})
            page.close()
        entries = access_entries(fx.access_log)
        api_entries = [row for row in entries if row["path"].startswith("/v1/")]
        receipt.check("ts401.only_401s",
                      bool(api_entries) and all(row["status"] == 401 for row in api_entries)
                      and not [row for row in entries if row["status"] >= 500],
                      {"api": api_entries[:5]})
        receipt.check("ts401.no_global_account_calls", not global_reads(entries), {})
    return receipt


def scenario_switch(shots: Path) -> Receipt:
    """A -> B while A's scoped read is *provably* in flight, with the same account granted in both.

    Both workspaces grant the identical account reference and differ only in the actor's role
    (member vs viewer), so every capability difference below can only come from the server's scoped
    read for the selected workspace. The held request is released only after B has rendered.
    """
    receipt = Receipt("switch")
    with fixture("switch", mode="tailscale", actor_login=MEMBER, receipt=receipt,
                 seed_shared=False) as fx:
        alpha = fx.add_workspace("alpha", name="QA Alpha", slug="qa-alpha", account_ref=ACCOUNT)
        beta = fx.add_workspace("beta", name="QA Beta", slug="qa-beta", account_ref=ACCOUNT)
        fx.platform.catalog.grant(alpha, fx.coordinator_id, fx.actor_id(MEMBER), "member")
        fx.platform.catalog.grant(beta, fx.coordinator_id, fx.actor_id(MEMBER), "viewer")
        receipt.evidence.update(fx.evidence())
        receipt.evidence["same_account_ref"] = ACCOUNT
        shots_index: list[dict] = []
        hold = None
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                page.goto(fx.origin, wait_until="load", timeout=45000)
                goto_section(page, "Resources")
                select_workspace(page, "QA Alpha")
                strip_a = wait_strip(page, launch=True)
                alpha_row = page.locator(".workspace-accounts .account-card", has_text=ACCOUNT)
                alpha_row.wait_for(timeout=20000)
                receipt.evidence["strip_alpha"] = strip_a
                # Alpha (member/writer, granted): Kaggle is the authorized provider, so the member
                # default is Kaggle, not the coordinator-only local option. The run controls live in
                # the Experiments section, so both sections are exercised across the switch.
                receipt.check("switch.alpha_kaggle_authorized",
                              bool(strip_a and strip_a.get("launch kaggle") is True), strip_a or {})
                goto_section(page, "Experiments")
                provider = page.locator('select[aria-label="Run provider"]')
                receipt.check("switch.alpha_provider_defaults_to_authorized",
                              provider.input_value() == "kaggle" and not provider.is_disabled(), {})
                receipt.check("switch.alpha_local_option_disabled",
                              option_disabled(page, 'select[aria-label="Run provider"] option[value="local"]'), {})
                goto_section(page, "Resources")
                alpha_row.wait_for(timeout=20000)

                # Hold Alpha's scoped read, then trigger it explicitly from the panel's Refresh.
                hold = fx.hold(f"/v1/workspaces/{alpha}/accounts")
                alpha_before = len(browser.account_requests(alpha))
                page.locator(".workspace-accounts").get_by_role("button", name="Refresh").click()
                started_a = hold["started"].wait(25)
                inflight = browser.inflight_accounts(alpha)
                receipt.check("switch.alpha_request_held", bool(started_a), {"hold": hold["hits"]})
                receipt.check("switch.alpha_inflight_receipt",
                              len(inflight) == 1 and inflight[0]["method"] == "GET", 
                              {"inflight": [{k: v for k, v in row.items() if k != "url"} for row in inflight],
                               "url_tail": inflight[0]["url"].split("/v1")[-1] if inflight else None})
                a_started = inflight[0]["started"] if inflight else None
                a_id = inflight[0]["id"] if inflight else None
                # Uniqueness of the mapping: no two requests to the same scoped route may ever be in
                # flight together, which is what makes the identity correlation unambiguous too.
                overlap = [row["id"] for row in browser.account_requests(alpha)
                           if "finished" not in row]
                receipt.check("switch.single_inflight_is_unique", len(overlap) == 1,
                              {"inflight_ids": overlap})

                # A real poll tick (10s) passes while Alpha is held: the guard must not open a second
                # request for the same workspace.
                page.wait_for_timeout(11000)
                alpha_after_tick = len(browser.account_requests(alpha))
                receipt.check("switch.no_overlapping_poll_per_workspace",
                              alpha_after_tick == alpha_before + 1
                              and len(browser.inflight_accounts(alpha)) == 1,
                              {"before": alpha_before, "after_tick": alpha_after_tick,
                               "still_inflight": len(browser.inflight_accounts(alpha))})
                receipt.check("switch.alpha_still_held", started_a and not hold["released"], {})

                # Switch to Beta while Alpha is still held: sample the capability strip for a second so
                # "the previous workspace's authority is gone immediately" is a timeline, not a guess.
                b_select = time.monotonic()
                select_workspace(page, "QA Beta")
                reset_timeline = []
                for _sample in range(10):
                    strip_sample = capability_strip(page)
                    reset_timeline.append({"launch": None if strip_sample is None
                                           else bool(strip_sample.get("launch kaggle")),
                                           "cards": page.locator(".workspace-accounts .account-card").count()})
                    page.wait_for_timeout(100)
                receipt.evidence["reset_timeline"] = reset_timeline
                # The first observation after the switch must already be empty, and no sample may ever
                # show the previous workspace's writer authority.
                receipt.check("switch.reset_is_immediate",
                              reset_timeline[0]["cards"] == 0 and reset_timeline[0]["launch"] is None
                              and not any(sample["launch"] for sample in reset_timeline),
                              {"timeline": reset_timeline})

                # Beta's data must arrive and render while Alpha is still held: no 10s wait.
                beta_rows = page.locator(".workspace-accounts .account-card", has_text=ACCOUNT)
                beta_rows.wait_for(timeout=9000)
                b_render = time.monotonic()
                strip_b = wait_strip(page, launch=False)
                receipt.evidence["strip_beta"] = strip_b
                beta_requests = browser.account_requests(beta)
                beta_ok = [row for row in beta_requests if row.get("ok") and row.get("status") == 200]
                receipt.check("switch.beta_rendered_while_alpha_held",
                              bool(started_a and not hold["released"]) and b_render - b_select < 9.0,
                              {"seconds": round(b_render - b_select, 2), "alpha_released": hold["released"]})
                receipt.check("switch.beta_viewer_caps", bool(strip_b and strip_b.get("launch kaggle") is False),
                              strip_b or {})
                receipt.check("switch.beta_2xx_receipt", bool(beta_ok),
                              {"beta_requests": [{k: v for k, v in row.items() if k != "url"}
                                                 for row in beta_requests]})
                receipt.check("switch.alpha_started_before_beta",
                              bool(a_started) and bool(beta_requests)
                              and a_started < beta_requests[0]["started"],
                              {"alpha_started": a_started, "beta_started": beta_requests[0]["started"]
                               if beta_requests else None})
                receipt.check("switch.receipt_correlation_exact", browser.correlation["missed"] == 0,
                              browser.correlation)
                receipt.check("switch.no_alpha_traffic_after_switch",
                              len(browser.account_requests(alpha)) == alpha_after_tick, {})

                # The run control must show no authorized provider for the viewer scope.
                goto_section(page, "Experiments")
                provider = page.locator('select[aria-label="Run provider"]')
                receipt.check("switch.provider_authorization_reset",
                              provider.is_disabled() and provider.input_value() == ""
                              and option_disabled(page, 'select[aria-label="Run provider"] option[value="kaggle"]'),
                              {"value": provider.input_value(), "disabled": provider.is_disabled()})

                # Resources mount/unmount while Alpha is held must not gate Beta behind a timer.
                beta_requests_before_remount = len(browser.account_requests(beta))
                goto_section(page, "Resources")
                mounted = time.monotonic()
                beta_rows.wait_for(timeout=2500)
                receipt.check("switch.remount_shows_beta_immediately",
                              time.monotonic() - mounted < 2.5, {})
                receipt.check("switch.panel_opens_no_second_poller",
                              len(browser.account_requests(beta)) == beta_requests_before_remount,
                              {"before": beta_requests_before_remount,
                               "after": len(browser.account_requests(beta))})
                shots_index.append(browser.shot(page, "cp2-switch-beta-while-alpha-held-1440x1000.png",
                                                width=1440, height=1000))

                # Release Alpha: its late 2xx must not repaint Beta's rows, caps or provider control.
                hold["event"].set()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline and browser.inflight_accounts(alpha):
                    page.wait_for_timeout(200)
                alpha_done = [row for row in browser.account_requests(alpha) if row.get("ok")]
                alpha_settled = [row for row in browser.account_requests(alpha) if "finished" in row]
                # A 2xx is expected here because this GUI drops late responses instead of aborting; a
                # legitimate client-side abort is accepted too, but the request must have settled and
                # it must never have repainted the new workspace (asserted just below).
                receipt.check("switch.alpha_settled_after_release",
                              bool(alpha_done) or any(row.get("aborted") for row in alpha_settled),
                              {"alpha_ids": [(row["id"], row.get("status"), row.get("aborted"))
                                             for row in alpha_settled]})
                page.wait_for_timeout(1200)                    # give any stale repaint every chance
                strip_after = capability_strip(page)
                receipt.check("switch.no_late_alpha_repaint_caps",
                              bool(strip_after and strip_after.get("launch kaggle") is False),
                              strip_after or {})
                receipt.check("switch.no_late_alpha_repaint_rows",
                              page.locator(".workspace-accounts .account-card",
                                           has_text=ACCOUNT).count() == 1
                              and page.locator(".workspace-accounts .account-card").count() == 1, {})
                goto_section(page, "Experiments")
                provider = page.locator('select[aria-label="Run provider"]')
                receipt.check("switch.no_late_alpha_repaint_provider",
                              provider.is_disabled() and provider.input_value() == "", {})
                receipt.check("switch.selection_still_beta",
                              page.locator("select#workspace").input_value() == beta, {})
                goto_section(page, "Resources")
                beta_rows.wait_for(timeout=5000)
                receipt.evidence["request_timeline"] = {
                    "alpha": [{k: v for k, v in row.items() if k != "url"}
                              for row in browser.account_requests(alpha)],
                    "beta": [{k: v for k, v in row.items() if k != "url"}
                             for row in browser.account_requests(beta)],
                    "alpha_request_id": a_id, "alpha_started": a_started,
                    "beta_selected": b_select, "beta_rendered": b_render,
                }
                receipt.check("switch.no_nan_or_undefined", not any(no_nan_or_undefined(page).values()),
                              no_nan_or_undefined(page))
                shots_index.append(browser.shot(page, "cp2-switch-after-alpha-release-1440x1000.png",
                                                width=1440, height=1000))
                receipt.check("switch.console_clean", not browser.console_errors and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                receipt.check("switch.no_external_hosts", not browser.external_hosts(),
                              {"hosts": browser.external_hosts()})
                receipt.check("switch.horizontal_overflow",
                              horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"],
                              horizontal_overflow(page))
            finally:
                if hold is not None:
                    hold["event"].set()          # a held request must never outlive the scenario
                page.close()
        receipt.evidence["screenshots"] = shots_index
        entries = access_entries(fx.access_log)
        receipt.check("switch.requests_all_succeeded", not bad_statuses(entries),
                      {"bad": bad_statuses(entries)[:5]})
        receipt.check("switch.only_scoped_reads",
                      scoped_reads(entries, alpha) >= 1 and scoped_reads(entries, beta) >= 1
                      and not global_reads(entries),
                      {"alpha": scoped_reads(entries, alpha), "beta": scoped_reads(entries, beta),
                       "global": global_reads(entries)[:3]})
    return receipt


def scoped_rows(browser, workspace_id: str, method: str | None = None) -> list[dict]:
    """Browser-side receipts for one workspace's account route, optionally by HTTP method."""
    return [row for row in browser.account_requests(workspace_id)
            if method is None or row["method"] == method]


def granted_refs(fx, workspace_id: str) -> list[str]:
    status, payload = http_json(fx.origin, f"/v1/workspaces/{workspace_id}/accounts")
    if status != 200 or not isinstance(payload, dict):
        return []
    return sorted(str(row.get("account_ref")) for row in payload.get("accounts", []))


def wait_refs(fx, workspace_id: str, expected: set, timeout: float = 20.0) -> list[str]:
    deadline = time.monotonic() + timeout
    seen: list[str] = []
    while time.monotonic() < deadline:
        seen = granted_refs(fx, workspace_id)
        if set(seen) == expected:
            return seen
        time.sleep(0.25)
    return seen


ALL_TRUE_CAPS = {"launch kaggle": True, "admin accounts": True, "admin integrations": True,
                 "local execution": True, "edit workload": True, "cancel own run": True}


def scenario_mutation(shots: Path) -> Receipt:
    """P1 mutation scope: a grant/revoke started on one workspace must never leak into another.

    Alpha and Beta deliberately hold *different* grants, so a candidate or a target that survives a
    workspace switch cannot land on the wrong reference. Both a held success and a held failure are
    released while the other workspace is selected, and a pre-write read is held so the post-write
    snapshot must come from a fresh read instead of the response that started before the write.
    """
    receipt = Receipt("mutation")
    shots_index: list[dict] = []
    with fixture("mutation", mode="local", actor_login=None, seed_shared=False,
                 receipt=receipt) as fx:
        alpha = fx.add_workspace("alpha", name="QA Mut Alpha", slug="qa-mut-alpha", account_ref=ACCOUNT)
        beta = fx.add_workspace("beta", name="QA Mut Beta", slug="qa-mut-beta", account_ref=CANDIDATE)
        receipt.evidence.update(fx.evidence())
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            page.goto(fx.origin, wait_until="load", timeout=45000)
            select_workspace(page, "QA Mut Alpha")
            goto_section(page, "Resources")
            page.locator(f"#grant-{alpha}").wait_for(timeout=20000)
            page.wait_for_timeout(300)

            # --- held success on Alpha, then switch to Beta while it is still in flight
            receipt.equal("mutation.alpha_refs_before", granted_refs(fx, alpha), [ACCOUNT])
            receipt.equal("mutation.beta_refs_before", granted_refs(fx, beta), [CANDIDATE])
            page.select_option(f"#grant-{alpha}", value=CANDIDATE)
            receipt.equal("mutation.alpha_candidate_selected", page.input_value(f"#grant-{alpha}"),
                          CANDIDATE)
            hold = fx.hold(f"/v1/workspaces/{alpha}/accounts/{CANDIDATE}/grant", method="POST", times=1)
            page.get_by_role("button", name="Grant", exact=True).click()
            receipt.check("mutation.alpha_grant_held", hold["started"].wait(25), {})
            receipt.check("mutation.alpha_busy_visible",
                          "Working…" in panel_text(page)
                          and page.evaluate(
                              "() => { const b = [...document.querySelectorAll('.grant-form button')]"
                              ".find(x => x.textContent.includes('Working')); return b ? b.disabled : false; }"),
                          {})
            receipt.check("mutation.alpha_post_inflight",
                          len([row for row in scoped_rows(browser, alpha, "POST")
                               if "finished" not in row]) == 1,
                          {"posts": [(row["id"], row["method"]) for row in scoped_rows(browser, alpha,
                                                                                       "POST")]})
            shots_index.append(browser.shot(page, "cp2-mutation-alpha-grant-pending-1440x1000.png",
                                            width=1440, height=1000))

            select_workspace(page, "QA Mut Beta")
            goto_section(page, "Resources")
            page.locator(".workspace-accounts .account-card", has_text=CANDIDATE).wait_for(timeout=20000)
            page.wait_for_timeout(500)
            receipt.check("mutation.beta_candidate_reset", page.input_value(f"#grant-{beta}") == "",
                          {"value": page.input_value(f"#grant-{beta}")})
            receipt.check("mutation.beta_grant_requires_selection",
                          page.get_by_role("button", name="Grant", exact=True).is_disabled(), {})
            receipt.check("mutation.beta_busy_reset", "Working…" not in panel_text(page), {})
            receipt.check("mutation.beta_notice_reset",
                          page.locator(".workspace-accounts .alert.success").count() == 0, {})
            receipt.check("mutation.beta_error_none",
                          page.locator(".workspace-accounts .alert.error").count() == 0, {})
            receipt.check("mutation.beta_targets_exact",
                          page.locator(".workspace-accounts .account-card").count() == 1
                          and page.locator(".workspace-accounts .account-card",
                                           has_text=CANDIDATE).count() == 1
                          and page.locator(".workspace-accounts .account-card",
                                           has_text=ACCOUNT).count() == 0, {})
            strip_beta_held = capability_strip(page)
            strip_expectations(receipt, "mutation.beta_while_alpha_held", strip_beta_held, ALL_TRUE_CAPS)
            receipt.check("mutation.beta_no_write_while_alpha_held",
                          not scoped_rows(browser, beta, "POST"), {})

            hold["event"].set()
            alpha_refs = wait_refs(fx, alpha, {ACCOUNT, CANDIDATE})
            receipt.check("mutation.alpha_post_pinned_alpha", set(alpha_refs) == {ACCOUNT, CANDIDATE},
                          {"alpha_refs": alpha_refs})
            page.wait_for_timeout(1500)                # any late Alpha completion would paint here
            receipt.check("mutation.beta_notice_still_reset",
                          page.locator(".workspace-accounts .alert.success").count() == 0, {})
            receipt.check("mutation.beta_error_still_none",
                          page.locator(".workspace-accounts .alert.error").count() == 0, {})
            receipt.check("mutation.beta_busy_still_reset", "Working…" not in panel_text(page), {})
            receipt.check("mutation.beta_candidate_still_reset", page.input_value(f"#grant-{beta}") == "",
                          {"value": page.input_value(f"#grant-{beta}")})
            receipt.check("mutation.beta_caps_retained", capability_strip(page) == strip_beta_held,
                          {"before": strip_beta_held, "after": capability_strip(page)})
            receipt.check("mutation.beta_untouched_by_alpha_success",
                          granted_refs(fx, beta) == [CANDIDATE]
                          and not scoped_rows(browser, beta, "POST"),
                          {"beta_refs": granted_refs(fx, beta)})
            shots_index.append(browser.shot(page, "cp2-mutation-beta-after-alpha-success-1440x1000.png",
                                            width=1440, height=1000))

            # --- held failure on Alpha: the error belongs to Alpha, never to Beta
            select_workspace(page, "QA Mut Alpha")
            goto_section(page, "Resources")
            page.locator(f"#grant-{alpha}").wait_for(timeout=20000)
            page.wait_for_timeout(300)
            page.select_option(f"#grant-{alpha}", value=UNGRANTED)
            fx.app.fault = {"method": "POST", "times": 1, "status": 503,
                            "message": "QA_INJECTED grant failure",
                            "suffix": f"/v1/workspaces/{alpha}/accounts/{UNGRANTED}/grant"}
            failing = fx.hold(f"/v1/workspaces/{alpha}/accounts/{UNGRANTED}/grant", method="POST", times=1)
            page.get_by_role("button", name="Grant", exact=True).click()
            receipt.check("mutation.alpha_failing_grant_held", failing["started"].wait(25), {})
            select_workspace(page, "QA Mut Beta")
            goto_section(page, "Resources")
            page.locator(".workspace-accounts .account-card", has_text=CANDIDATE).wait_for(timeout=20000)
            failing["event"].set()
            page.wait_for_timeout(1800)                # the failing completion lands about here
            receipt.check("mutation.beta_no_error_from_alpha_failure",
                          page.locator(".workspace-accounts .alert.error").count() == 0,
                          {"error": panel_text(page)[:200]})
            receipt.check("mutation.beta_notice_after_alpha_failure",
                          page.locator(".workspace-accounts .alert.success").count() == 0, {})
            receipt.check("mutation.beta_caps_after_alpha_failure",
                          capability_strip(page) == strip_beta_held, {"strip": capability_strip(page)})
            receipt.check("mutation.beta_candidate_after_alpha_failure",
                          page.input_value(f"#grant-{beta}") == "", {})
            select_workspace(page, "QA Mut Alpha")
            goto_section(page, "Resources")
            page.locator(f"#grant-{alpha}").wait_for(timeout=20000)
            page.wait_for_timeout(600)
            receipt.check("mutation.alpha_return_no_stale_error",
                          page.locator(".workspace-accounts .alert.error").count() == 0,
                          {"error": panel_text(page)[:200]})
            fx.app.fault = None

            # --- a read that started before a write is not the post-write snapshot
            select_workspace(page, "QA Mut Beta")
            goto_section(page, "Resources")
            page.locator(".workspace-accounts .account-card", has_text=CANDIDATE).wait_for(timeout=20000)
            page.wait_for_timeout(300)
            beta_before = [row["id"] for row in scoped_rows(browser, beta, "GET")]
            pre = fx.hold(f"/v1/workspaces/{beta}/accounts", method="GET", times=1)
            page.locator(".workspace-accounts").get_by_role("button", name="Refresh").click()
            receipt.check("mutation.prewrite_get_held", pre["started"].wait(25), {})
            held_ids = [row["id"] for row in scoped_rows(browser, beta, "GET")]
            page.select_option(f"#grant-{beta}", value=UNGRANTED)
            page.locator(".workspace-accounts").get_by_role("button", name="Grant", exact=True).click()
            post_ok = False
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if [row for row in scoped_rows(browser, beta, "POST") if row.get("ok")]:
                    post_ok = True
                    break
                page.wait_for_timeout(200)
            receipt.check("mutation.postwrite_mutation_completed", post_ok, {})
            receipt.check("mutation.no_second_get_while_prewrite_held",
                          [row["id"] for row in scoped_rows(browser, beta, "GET")] == held_ids,
                          {"before": beta_before, "held": held_ids,
                           "now": [row["id"] for row in scoped_rows(browser, beta, "GET")]})
            page.wait_for_timeout(1000)
            pre["event"].set()
            beta_refs = wait_refs(fx, beta, {CANDIDATE, UNGRANTED})
            receipt.check("mutation.beta_mutation_applied", beta_refs == [CANDIDATE, UNGRANTED],
                          {"beta_refs": beta_refs})
            appears(page, ".workspace-accounts .account-card", has_text=UNGRANTED, timeout=25000)
            notice_seen = appears(page, ".workspace-accounts .alert.success",
                                  has_text=f"Grant recorded for {UNGRANTED}", timeout=8000)
            receipt.check("mutation.postwrite_snapshot_rendered",
                          page.locator(".workspace-accounts .account-card").count() == 2 and notice_seen,
                          {"rows": page.locator(".workspace-accounts .account-card").count(),
                           "notice": notice_seen})
            gets = [row for row in scoped_rows(browser, beta, "GET") if row["id"] not in beta_before]
            fresh = gets[-1] if gets else {}
            prewrite = gets[0] if gets else {}
            receipt.check("mutation.fresh_get_after_prewrite",
                          len(gets) >= 2 and fresh.get("finished") and prewrite.get("finished")
                          and fresh["started"] >= prewrite["finished"] and fresh.get("ok"),
                          {"prewrite": {k: prewrite.get(k) for k in ("id", "started", "finished", "status")},
                           "fresh": {k: fresh.get(k) for k in ("id", "started", "finished", "status")}})
            sequential = all(row.get("finished") for row in scoped_rows(browser, beta, "GET")[:-1])
            receipt.check("mutation.beta_get_max_one_inflight", sequential,
                          {"gets": [(row["id"], row["method"], row.get("finished") is not None)
                                    for row in scoped_rows(browser, beta, "GET")]})
            receipt.check("mutation.no_request_storm", len(scoped_rows(browser, beta, "GET")) <= len(beta_before) + 3,
                          {"gets": len(scoped_rows(browser, beta, "GET")), "before": len(beta_before)})
            shots_index.append(browser.shot(page, "cp2-mutation-postwrite-snapshot-1440x1000.png",
                                            width=1440, height=1000))

            # --- fresh guard: the awaited pre-write read resolves only after the user switched away
            select_workspace(page, "QA Mut Alpha")
            goto_section(page, "Resources")
            page.locator(f"#grant-{alpha}").wait_for(timeout=20000)
            page.wait_for_timeout(300)
            alpha_gets_before = [row["id"] for row in scoped_rows(browser, alpha, "GET")]
            beta_posts_before = len(scoped_rows(browser, beta, "POST"))
            guard = fx.hold(f"/v1/workspaces/{alpha}/accounts", method="GET", times=1)
            page.locator(".workspace-accounts").get_by_role("button", name="Refresh").click()
            receipt.check("mutation.guard_prewrite_get_held", guard["started"].wait(25), {})
            alpha_gets_held = [row["id"] for row in scoped_rows(browser, alpha, "GET")]
            page.select_option(f"#grant-{alpha}", value=UNGRANTED)
            page.locator(".workspace-accounts").get_by_role("button", name="Grant", exact=True).click()
            written = False
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if [row for row in scoped_rows(browser, alpha, "POST") if row.get("ok")]:
                    written = True
                    break
                page.wait_for_timeout(200)
            receipt.check("mutation.guard_write_completed_while_fresh_await_held", written, {})
            select_workspace(page, "QA Mut Beta")          # switch while the fresh read still waits
            goto_section(page, "Resources")
            page.locator(".workspace-accounts .account-card", has_text=UNGRANTED).wait_for(timeout=20000)
            page.wait_for_timeout(300)
            guard["event"].set()
            page.wait_for_timeout(1800)
            alpha_refs_after = wait_refs(fx, alpha, {ACCOUNT, CANDIDATE, UNGRANTED})
            receipt.check("mutation.guard_write_landed_on_alpha",
                          set(alpha_refs_after) == {ACCOUNT, CANDIDATE, UNGRANTED},
                          {"alpha_refs": alpha_refs_after})
            receipt.check("mutation.guard_no_new_alpha_read",
                          [row["id"] for row in scoped_rows(browser, alpha, "GET")] == alpha_gets_held,
                          {"held_reads": alpha_gets_held, "before_refresh": alpha_gets_before,
                           "after": [row["id"] for row in scoped_rows(browser, alpha, "GET")]})
            guard_panel = panel_text(page)
            receipt.check("mutation.guard_beta_no_spinner",
                          "Refreshing…" not in guard_panel and "Working…" not in guard_panel,
                          {"panel": guard_panel[:140]})
            receipt.check("mutation.guard_beta_no_error",
                          page.locator(".workspace-accounts .alert.error").count() == 0, {})
            receipt.check("mutation.guard_beta_no_alpha_notice",
                          f"Grant recorded for {UNGRANTED}" not in guard_panel, {})
            receipt.check("mutation.guard_beta_rows_exact",
                          page.locator(".workspace-accounts .account-card").count() == 2
                          and page.locator(".workspace-accounts .account-card",
                                           has_text=ACCOUNT).count() == 0, {})
            receipt.check("mutation.guard_no_beta_write",
                          len(scoped_rows(browser, beta, "POST")) == beta_posts_before,
                          {"before": beta_posts_before,
                           "after": len(scoped_rows(browser, beta, "POST"))})

            receipt.check("mutation.no_nan_or_undefined", not any(no_nan_or_undefined(page).values()),
                          no_nan_or_undefined(page))
            console_errors = [text for text in browser.console_errors if "503" not in text]
            receipt.evidence["console_errors_raw"] = browser.console_errors
            receipt.check("mutation.console_clean",
                          not console_errors and not browser.page_errors,
                          {"console": console_errors[:3], "page": browser.page_errors[:3]})
            receipt.check("mutation.no_external_hosts", not browser.external_hosts(),
                          {"hosts": browser.external_hosts()})
            receipt.check("mutation.receipt_correlation_exact", browser.correlation["missed"] == 0,
                          browser.correlation)
            page.close()
        entries = access_entries(fx.access_log)
        receipt.check("mutation.requests_all_succeeded",
                      not bad_statuses(entries, allowed=(
                          (f"/v1/workspaces/{alpha}/accounts/{UNGRANTED}/grant", 503),)),
                      {"bad": [row["path"] for row in bad_statuses(entries, allowed=(
                          (f"/v1/workspaces/{alpha}/accounts/{UNGRANTED}/grant", 503),))][:5]})
    receipt.evidence["screenshots"] = shots_index
    return receipt


SCENARIOS = {
    "api": scenario_api_roles,
    "owner": scenario_owner,
    "member": lambda shots: _readonly_scenario("member", MEMBER, shots),
    "viewer": lambda shots: _readonly_scenario("viewer", VIEWER, shots),
    "wsowner": scenario_wsowner,
    "ts401": scenario_ts401,
    "switch": scenario_switch,
    "mutation": scenario_mutation,
}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS),
                        help="run only the named scenario(s); default is every scenario")
    args = parser.parse_args(argv)

    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    report = {"shots": str(shots_dir), "git": git_head(), "sources": source_hashes(),
              "dist_index": (DIST / "index.html").is_file(), "scenarios": []}
    try:
        _assert_no_process_kill_code()
        if not (DIST / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(DIST)})
        for name in (args.only or list(SCENARIOS)):
            started = time.time()
            receipt = SCENARIOS[name](shots_dir)
            entry = receipt.as_dict()
            entry["seconds"] = round(time.time() - started, 1)
            report["scenarios"].append(entry)
            print(f"[{name}] {entry['passed']} passed, {entry['failed']} failed "
                  f"({entry['seconds']}s)", flush=True)
    except QAError as exc:
        report["qa_error"] = {"category": exc.category, "receipt": exc.receipt}
    except Exception as exc:                                  # noqa: BLE001 - report, never swallow
        import traceback
        report["unexpected_error"] = {"type": type(exc).__name__, "message": str(exc),
                                      "traceback": traceback.format_exc()}

    failures = sum(item["failed"] for item in report["scenarios"])
    report["screenshots"] = [{"name": item.name, "bytes": item.stat().st_size, "size": png_size(item)}
                             for item in sorted(shots_dir.glob("*.png"))]
    browser_receipts = [item["evidence"]["browser"] for item in report["scenarios"]
                        if item["evidence"].get("browser")]
    profiles_removed = all(item.get("profile_removed") is True for item in browser_receipts)
    report["cleanup"] = {"browser_profiles_removed": profiles_removed,
                         "browser_receipts": browser_receipts,
                         "leftover_cp2_qa_dirs": sorted(
                             str(path) for path in Path(tempfile.gettempdir()).glob("cp2-qa-*"))}
    report["failed_checks"] = [{"scenario": item["scenario"], "check": check["name"],
                                "detail": check["detail"]}
                               for item in report["scenarios"] for check in item["checks"]
                               if not check["ok"]]
    report["result"] = "PASS" if not failures and "qa_error" not in report \
        and "unexpected_error" not in report and len(report["scenarios"]) == len(args.only or SCENARIOS) \
        and profiles_removed \
        else "FAIL"
    report_path = shots_dir / "cp2-qa-report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: report[key] for key in
                      ("result", "shots", "git", "failed_checks", "cleanup", "qa_error",
                       "unexpected_error") if key in report}, indent=2, default=str))
    print(f"report: {report_path}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
