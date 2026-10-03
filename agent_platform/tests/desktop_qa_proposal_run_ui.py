"""Desktop QA: request -> saved proposal -> owner-approved run -> visible measured result.

This drives the REAL built React bundle against a REAL in-process API over real per-workspace
SQLite files. The proposal under approval is produced by the same deterministic fixture agent
runtime the accepted proposal tests use, and the approved run is executed by the genuine local
CPU lane, so the terminal metrics are measured, not invented. Fixtures appear only here: no
production mock success is installed and no route response is fabricated for the UI.

What this harness proves, per named check:

* the eligible owner action, exactly one launch intent per approval, and the durable run it creates;
* same-frame double dispatch while the first POST is provably held (one POST, one key, one run,
  one submit job and one queued event, read from the workspace SQLite file);
* held success and held failure across workspace changes, where the fresh DOM of the scope that is
  on screen after the release is compared with the snapshot taken before it;
* the ask-request key scope: a held POST keeps its key for an unchanged retry, a changed body mints
  a new one, and a same-actor refresh does not invalidate a legitimate in-flight intent;
* every refusal path the UI advertises: role, coordinator-owner, request-owner, waiting request and
  unsupported proposal states, each with a direct API probe that must be refused;
* the local approval store failing closed on unreadable, corrupt or mismatched state, and the
  authoritative own-run reconciliation that still adopts a run whose key this browser lost;
* the injected transport failure after a genuine upstream 202, with the raw upstream answer, the
  replayed key and the SQLite job/event counts as evidence.

Bounded throughout: one browser, an explicit deadline, a per-invocation receipt, and teardown
that always releases the server, the platform and the browser it started.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import re
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from agent_platform.tests.desktop_qa_workspace_accounts import (
    Browser,
    QAError,
    Receipt,
    _EmptyInventory,
    _QaAsgi,
    _assert_no_process_kill_code,
    free_port,
    git_head,
    http_json,
    png_size,
    port_closed,
    server_log_problems,
    sha256_file,
    wait_ready,
)
from agent_platform.tests.test_proposal_runs import _create_proposal
from agent_platform.tests.test_proposal_training_runs import (
    SYNTHETIC_DATA,
    SYNTHETIC_EVALUATION,
    TrainingFixtureRuntime,
)

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "agent_platform" / "frontend" / "dist"
ASSETS = ("agent_platform/frontend/src/App.tsx", "agent_platform/frontend/src/api.ts",
          "agent_platform/frontend/src/styles.css")

PUBLIC_URL = "https://qa-coordinator.example.ts.net"
IDENTITY_HEADER = "Tailscale-User-Login"      # production header, injected only by the bridge
ACTOR_HEADER = "X-QA-Actor"                   # QA-only selector, stripped before the app runs
COORDINATOR = "qa-coordinator@example.com"
MEMBER = "qa-member@example.com"
VIEWER = "qa-viewer@example.com"
WS_OWNER = "qa-wsowner@example.com"
HEADLESS_BUDGET_SECONDS = 540
# Mirrors the persisted-approval store name in App.tsx; only fixtures ever write it directly.
APPROVAL_STORE_KEY = "ailab.proposal-approvals.v1"


class OwnedBrowser(Browser):
    """The shared harness browser, pinned to the installed chromium build.

    The bundled Playwright expects a newer chromium build than this machine has, so the harness
    derives the executable from the installed ``ms-playwright`` root instead of a fixed path.
    """

    def __enter__(self):
        self.exited = False
        executable = installed_chromium()
        if executable is None:
            return super().__enter__()
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile), headless=True, color_scheme="dark",
            executable_path=str(executable))
        browser = self.context.browser
        self.receipt = {"user_data_dir": str(self.profile),
                        "version": getattr(browser, "version", None) or str(executable),
                        "context_handle": "playwright_owned"}
        return self

    def __exit__(self, *exc):
        self.exited = True
        return super().__exit__(*exc)


def installed_chromium() -> Path | None:
    """The installed chromium headless shell, derived from this machine (never hardcoded)."""
    import os
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        return None
    base = Path(root) / "ms-playwright"
    if not base.is_dir():
        return None
    for candidate in sorted(base.glob("chromium_headless_shell-*/chrome-headless-shell-win64/"
                                      "chrome-headless-shell.exe"), reverse=True):
        if candidate.is_file():
            return candidate
    return None


class _Bridge:
    """QA-only header bridge, the in-process equivalent of the proven Serve shim.

    Production serves this app from the configured shared origin, so a browser mutation carries
    that origin *and* that Host, and the app's origin/host guard accepts it. This page is served
    from loopback, so the bridge rewrites exactly the loopback origin and Host to the configured
    authority and injects the fixture identity. Authorization is untouched: a refusal below is a
    real role decision, not an origin or host rejection.

    Identity selection is explicit and QA-only: a page states ``X-QA-Actor`` and the bridge maps
    that to one allowlisted fixture login. The selector header is stripped before the production
    ASGI app ever sees it, so production auth is unchanged and no page can name an arbitrary
    actor. Without a selector the default fixture login is used.
    """

    def __init__(self, app, *, login: str, authority: str, allowlist: tuple[str, ...]):
        self.app = app
        self.login = login
        self.authority = authority
        self.allowlist = allowlist
        self.seen: list[dict] = []          # exact pre-rewrite headers, for failure evidence

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            inbound = {name.decode("latin-1").lower(): value.decode("latin-1")
                       for name, value in scope.get("headers", [])}
            actor = inbound.get("x-qa-actor") or self.login
            if actor not in self.allowlist:
                actor = self.login
            self.seen.append({"method": scope.get("method"), "path": scope.get("path"),
                              "host_in": inbound.get("host"), "origin_in": inbound.get("origin"),
                              "qa_actor": inbound.get("x-qa-actor"), "actor": actor,
                              "idempotency_key_in": inbound.get("idempotency-key")})
            headers = []
            for name, value in scope.get("headers", []):
                low = name.decode("latin-1").lower()
                if low in ("origin", "referer"):
                    value = PUBLIC_URL.encode()
                elif low == "host":
                    value = self.authority.encode()
                elif low in ("x-qa-actor", IDENTITY_HEADER.lower()):
                    continue
                headers.append((name, value))
            if not any(name.decode("latin-1").lower() == "host" for name, _ in headers):
                headers.append((b"host", self.authority.encode()))
            headers.append((IDENTITY_HEADER.lower().encode(), actor.encode()))
            scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


class _BodyTap:
    """Records the exact bytes of each POST before anything downstream can block them.

    The body is read here and replayed downward, so a POST that a later wrapper holds open is
    still recorded while it is genuinely in flight. Only a bounded, redacted summary is kept.
    """

    def __init__(self, app, *, limit: int = 200):
        self.app = app
        self.limit = limit
        self.bodies: list[dict] = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        body = b""
        with contextlib.suppress(Exception):
            more = True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    break
                body += message.get("body", b"")
                more = message.get("more_body", False)
        if len(self.bodies) < self.limit:
            inbound = {name.decode("latin-1").lower(): value.decode("latin-1")
                       for name, value in scope.get("headers", [])}
            try:
                parsed = json.loads(body.decode("utf-8")) if body else None
            except (ValueError, UnicodeDecodeError):
                parsed = None
            self.bodies.append({"path": scope.get("path"), "body": parsed,
                                "bytes": len(body),
                                "idempotency_key": inbound.get("idempotency-key")})
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    def last(self, suffix: str) -> dict | None:
        for row in reversed(self.bodies):
            if (row["path"] or "").endswith(suffix):
                return row
        return None

    def for_path(self, path: str) -> list[dict]:
        return [row for row in self.bodies if row["path"] == path]


class _Hold:
    """A bounded, provable hold on one exact request.

    "In flight" is otherwise an assumption: a click returns immediately and the test cannot know
    whether the request was still open when the workspace changed. This holds the request inside
    the server until the test releases it (or the bound expires), so the held-response cases test
    a state that genuinely existed.
    """

    def __init__(self, app, *, suffix: str = "/run", method: str = "POST",
                 max_seconds: float = 30.0):
        self.app = app
        self.suffix = suffix
        self.method = method
        self.max_seconds = max_seconds
        self.armed = False
        self.started = threading.Event()
        self.release = threading.Event()
        self.released: bool | None = None
        self.holds = 0
        self.abandoned = 0

    def arm(self) -> None:
        self.started.clear()
        self.release.clear()
        self.released = None
        self.armed = True

    def wait_started(self, timeout: float = 15.0) -> bool:
        return self.started.wait(timeout)

    def wait_released(self, timeout: float = 20.0) -> bool | None:
        deadline = time.monotonic() + timeout
        while self.released is None and time.monotonic() < deadline:
            time.sleep(0.1)
        return self.released

    async def __call__(self, scope, receive, send):
        if (self.armed and scope["type"] == "http" and scope.get("method") == self.method
                and scope.get("path", "").endswith(self.suffix)):
            self.armed = False
            self.holds += 1
            self.started.set()
            self.released = await asyncio.to_thread(self.release.wait, self.max_seconds)
            if not self.released:
                # The bounded wait expired without a release: the request is deliberately let
                # through, but the fact is counted so teardown can report it.
                self.abandoned += 1
        await self.app(scope, receive, send)


class _AcceptThenFail:
    """One bounded transport failure that is honestly ambiguous.

    The exact approval POST reaches the app and is fully processed first. The 503 is injected
    ONLY when upstream genuinely accepted the intent (202) and returned a run id. Any other
    upstream answer is forwarded untouched, so a real application error can never be disguised
    as an ambiguous transport failure, and no retry can be blamed on a failure that did not
    happen. The genuine 202 and its run id are kept separately as evidence.
    """

    def __init__(self, app, *, suffix: str = "/run"):
        self.app = app
        self.suffix = suffix
        self.armed = 0
        self.accepted: dict | None = None      # genuine upstream 202 + run id
        self.forwarded: dict | None = None     # untouched upstream answer when not accepted

    async def __call__(self, scope, receive, send):
        if not (scope["type"] == "http" and self.armed > 0 and scope.get("method") == "POST"
                and scope.get("path", "").endswith(self.suffix)):
            await self.app(scope, receive, send)
            return
        self.armed -= 1
        captured: dict = {"status": None, "body": b""}

        async def capture(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
            elif message["type"] == "http.response.body":
                captured["body"] += message.get("body", b"")

        await self.app(scope, receive, capture)
        body = captured["body"]
        run_id = ""
        with contextlib.suppress(Exception):
            run_id = json.loads(body).get("id", "")
        inbound = {name.decode("latin-1").lower(): value.decode("latin-1")
                   for name, value in scope.get("headers", [])}
        answer = {"status": captured["status"], "run_id": run_id,
                  "path": scope.get("path"), "idempotency_key": inbound.get("idempotency-key"),
                  "body": body.decode("utf-8", "replace")[:600]}
        if captured["status"] != 202 or not run_id:
            # Not an accepted intent: forward the real answer instead of inventing a 503.
            self.forwarded = answer
            from starlette.responses import Response
            await Response(content=body, status_code=captured["status"] or 500,
                           media_type="application/json")(scope, receive, send)
            return
        self.accepted = answer
        from fastapi.responses import JSONResponse
        await JSONResponse(status_code=503, content={
            "error": "QA injected transport failure after upstream acceptance",
            "category": "QA_AMBIGUOUS"})(scope, receive, send)


class _ConsoleTap:
    """Console, page and network failures with the resource URL, for exact classification.

    A blanket "ignore every 403" cannot tell an expected refusal from a regression, so every
    failure captured here is matched by exact path AND status against an expectation registered by
    the test that provoked it. Anything unmatched fails the run.
    """

    ABORT_MARKERS = ("ERR_ABORTED",)

    def __init__(self):
        self.console: list[dict] = []
        self.page_errors: list[str] = []
        self.request_failures: list[dict] = []
        self.expected: list[dict] = []

    def attach(self, page, label: str) -> None:
        def on_console(message):
            if message.type != "error":
                return
            location: dict = {}
            with contextlib.suppress(Exception):
                location = message.location or {}
            self.console.append({"page": label, "text": message.text,
                                 "url": str(location.get("url") or "")})
        page.on("console", on_console)
        page.on("pageerror", lambda error: self.page_errors.append(f"{label}: {error}"))

        def on_failed(request):
            self.request_failures.append({"page": label, "method": request.method,
                                          "url": request.url,
                                          "failure": str(request.failure or "")})
        page.on("requestfailed", on_failed)

    def provoked(self, *, status: int, path: str, test: str, actor: str, count: int = 1) -> None:
        """Register one failure this test deliberately provoked, with its exact route and count."""
        self.expected.append({"status": status, "path": path, "test": test, "actor": actor,
                              "count": count})

    @staticmethod
    def _status_of(text: str) -> int | None:
        found = re.search(r"status of (\d{3})", text or "")
        return int(found.group(1)) if found else None

    def observed(self) -> dict:
        rows: dict[tuple[str, int | None], int] = {}
        for item in self.console:
            key = (urlsplit(item["url"]).path or "", self._status_of(item["text"]))
            rows[key] = rows.get(key, 0) + 1
        return rows

    def match_report(self) -> dict:
        observed = self.observed()
        wanted: dict[tuple[str, int | None], int] = {}
        for item in self.expected:
            key = (item["path"], item["status"])
            wanted[key] = wanted.get(key, 0) + item["count"]
        unmatched = [{"path": path, "status": status, "count": count}
                     for (path, status), count in observed.items() if (path, status) not in wanted]
        missing = [{"path": path, "status": status, "expected": count,
                    "observed": observed.get((path, status), 0)}
                   for (path, status), count in wanted.items() if observed.get((path, status), 0) != count]
        return {"observed": {f"{p} {s}": c for (p, s), c in sorted(observed.items())},
                "expected": {f"{p} {s}": c for (p, s), c in sorted(wanted.items())},
                "unmatched": unmatched, "count_mismatch": missing,
                "registered_actors": sorted({item["actor"] for item in self.expected})}

    def abort_only(self) -> tuple[bool, list[dict]]:
        real = [row for row in self.request_failures
                if not any(marker in row["failure"].upper() for marker in self.ABORT_MARKERS)]
        return (not real), real[:4]


# --------------------------------------------------------------------------- App.tsx mirrors
# These mirror the pure helpers in App.tsx so a test can seed a *specific* store state (a corrupt
# version, a mis-keyed entry, a mismatched pin). They are fixtures: no production code calls them.

def stable_digest(value: str) -> str:
    """FNV-1a, exactly as ``stableDigest`` computes it."""
    digest = 0x811C9DC5
    for char in value:
        digest ^= ord(char)
        digest = (digest * 0x01000193) & 0xFFFFFFFF
    return f"{digest:08x}"


def approval_body_hash() -> str:
    return stable_digest(json.dumps({"confirm": True}, separators=(",", ":")))


def proposal_identity(task_kind: str, baseline_id: str, diff_sha256: str,
                      metrics_allowed: bool) -> str:
    return f"{task_kind}|{baseline_id or ''}|{diff_sha256 or ''}|{str(metrics_allowed).lower()}"


def store_record_id(workspace_id: str, request_id: str, actor_id: str) -> str:
    return f"{workspace_id}\u0000{request_id}\u0000{actor_id}"


class Fixture:
    """A real platform, real workspace SQLite files, and a real served app."""

    def __init__(self, tmp: Path, *, login: str, label: str):
        self.tmp = tmp
        self.login = login
        self.label = label
        self.workspaces: dict[str, str] = {}
        self.workspace_objs: dict[str, object] = {}
        self.thread: threading.Thread | None = None

    def build(self):
        from agent_platform.apps import bootstrap as bootstrap_module
        bootstrap_module.LocalKaggleAccountInventory = lambda *a, **k: _EmptyInventory()
        from agent_platform.apps.bootstrap import Platform
        from agent_platform.apps.settings import Settings, tailscale_actor_id

        self.actor_id = tailscale_actor_id
        # AGENT_CODEX_CLI_ENABLED stays at its default (off), so no native agent CLI exists in this
        # fixture and every ask submitted by the page is resolved to WAITING_USER by the real service.
        settings = Settings(catalog_path=self.tmp / "catalog.sqlite3", auth_mode="tailscale",
                            tailscale_allowed_logins=(COORDINATOR, MEMBER, VIEWER, WS_OWNER),
                            tailscale_owner_login=COORDINATOR, public_url=PUBLIC_URL)
        self.platform = Platform(settings)
        self.platform.initialize()
        # Deterministic lane: the coordinator loop is stopped so every approved run is executed by
        # this test on the same real local CPU runner, instead of racing a background scheduler.
        self.platform.scheduler.stop()
        try:
            self._seed()
        except BaseException:
            with contextlib.suppress(Exception):
                self.platform.close()
            raise
        from agent_platform.apps.api.main import create_app
        app = _QaAsgi(create_app(platform=self.platform))
        # The wrappers nest outward-in: the tap records the exact body, the ask hold blocks a
        # `/requests` POST, the approval hold blocks a `/run` POST, and the failure injector answers
        # the innermost request only after the app itself accepted it.
        self.gate = _AcceptThenFail(app)
        self.hold = _Hold(self.gate)                       # POST .../requests/<id>/run
        self.hold_ask = _Hold(self.hold, suffix="/requests")
        self.tap = _BodyTap(self.hold_ask)
        self.bridge = _Bridge(self.tap, login=self.login,
                              authority=PUBLIC_URL.split("://", 1)[1],
                              allowlist=(COORDINATOR, MEMBER, VIEWER, WS_OWNER))
        self._serve()
        return self

    def actor(self, login: str) -> str:
        return self.actor_id(login)

    def _seed(self) -> None:
        coordinator = self.actor(COORDINATOR)
        created = {
            "A": ("QA Proposal A", "qa-proposal-a", coordinator),
            "B": ("QA Proposal B", "qa-proposal-b", coordinator),
            # The Processing fixture pins a different data/evaluation contract, and those pins are
            # workspace-level, so it needs its own workspace: sharing one would overwrite the
            # Training proposal's pinned context and invalidate its approval.
            "P": ("QA Proposal Processing", "qa-proposal-processing", coordinator),
            "owned": ("QA Proposal Owner", "qa-proposal-owner", self.actor(WS_OWNER)),
        }
        for key, (name, slug, owner) in created.items():
            workspace = self.platform.workspaces.create(name=name, slug=slug, actor_id=owner)
            self.workspaces[key] = workspace.id
            self.workspace_objs[key] = workspace
        for key in ("A", "B"):
            self.platform.catalog.grant(self.workspaces[key], coordinator,
                                        self.actor(MEMBER), "member")
            self.platform.catalog.grant(self.workspaces[key], coordinator,
                                        self.actor(VIEWER), "viewer")
        # The coordinator joins a workspace it does not own, as a member: the coordinator keeps its
        # machine powers but is not that workspace's owner, which the approval route requires.
        self.platform.catalog.grant(self.workspaces["owned"], self.actor(WS_OWNER),
                                    coordinator, "member")

    def proposal(self, key: str, *, task_kind: str, actor_login: str, text: str | None = None):
        """A genuine SUCCEEDED proposal.

        Training is driven through the real proposal pipeline with the deterministic fixture
        runtime. Processing is created by the accepted Processing fixture, which pins the ETC
        data contract and the accepted ``workload.py`` source, so the approved run really writes
        its declared outputs instead of inheriting a training source.
        """
        workspace_id = self.workspaces[key]
        runtime = self.platform.workspace(workspace_id)
        actor = self.actor(actor_login)
        experiment = runtime.experiments.create(
            workspace_id=workspace_id, name=f"{task_kind} baseline",
            objective="Explicitly synthetic local CPU work", actor_id=actor,
            config={"recipe": "training.linear_synthetic",
                    "run_config": {"steps": 40, "seed": 17}})
        experiment = runtime.experiments.attach_code(
            experiment.id, code_ref="baseline:verified", notebook_path="baseline.ipynb",
            actor_id=actor)
        if task_kind == "Processing":
            created = _create_proposal(self.platform, actor_id=actor,
                                       workspace=self.workspace_objs[key],
                                       experiment=experiment, task_kind="Processing")
            return SimpleNamespace(workspace_id=workspace_id, experiment=created[2],
                                   request_id=created[3], runtime=runtime, task_kind=task_kind)
        runtime.workbench.save_config({"baseline": {}, "data": dict(SYNTHETIC_DATA),
                                       "evaluation": dict(SYNTHETIC_EVALUATION)})
        from uuid import uuid4

        from agent_platform.application.research_service import ResearchService
        service = ResearchService(workspace_id, runtime.workbench,
                                  self.platform.catalog.data_dir / "research",
                                  TrainingFixtureRuntime(), authorized_profile="fixture-acp")
        request = service.submit(actor, text or f"Propose a bounded synthetic {task_kind} change",
                                 task_kind, "fixture-acp", runtime_kind="cli",
                                 budget={"max_minutes": 5, "max_repair_attempts": 0},
                                 autonomy="propose_only", baseline_id=experiment.id,
                                 idempotency_key=f"qa-{task_kind}-{uuid4().hex}")
        assert request["status"] == "PENDING", request
        done = service.run_fixture_or_authorized(request["id"])
        assert done["status"] == "SUCCEEDED", done
        return SimpleNamespace(workspace_id=workspace_id, experiment=experiment,
                               request_id=request["id"], runtime=runtime, task_kind=task_kind)

    def seed_unsupported_proposal(self, key: str, *, task_kind: str, text: str,
                                  baseline_id: str = "", evaluation=None,
                                  metrics_allowed: bool = True, diff_sha256: str = "0" * 64,
                                  actor_login: str = COORDINATOR) -> str:
        """QA-only row: a completed proposal in a shape the UI must refuse to approve.

        This is a labelled fixture for the refusal paths only (unsupported task kind, missing
        baseline, or a Training proposal with no evaluation contract). It fabricates no execution:
        the report it carries keeps ``source_executed=False`` and ``runtime_verified=False``,
        exactly like a real propose-only report, and no run/job is created for it.
        """
        runtime = self.platform.workspace(self.workspaces[key])
        actor = self.actor(actor_login)
        request = runtime.workbench.create_request(
            self.workspaces[key], actor, text, task_kind, "codex-local",
            [("validate_request", "SUCCEEDED", "valid"), ("pin_context", "SUCCEEDED", "pinned"),
             ("prepare_code", "SUCCEEDED", "saved"), ("analysis", "SUCCEEDED", "proposed")],
            details={"runtime_kind": "cli", "budget": {"max_minutes": 5, "max_repair_attempts": 0},
                     "autonomy": "propose_only", "baseline_id": baseline_id,
                     "evaluation": evaluation, "metrics_allowed": metrics_allowed,
                     "files": ["workload.py"], "diff_sha256": diff_sha256})
        report = {
            "evidence": {"code_check": "passed", "source_validation": "static_syntax_and_ast_only",
                         "source_executed": False, "runtime_verified": False,
                         "measured_run_id": None, "metrics_available": False},
            "comparability": "UNVERIFIED", "measured_run_id": None, "diff_sha256": diff_sha256,
        }
        runtime.workbench.update_request_progress(
            self.workspaces[key], request["id"], status="SUCCEEDED", stage="analysis",
            state="SUCCEEDED", detail="QA-only refusal fixture; nothing was executed.",
            fields={"report": report, "comparability": "UNVERIFIED", "files": ["workload.py"],
                    "diff_sha256": diff_sha256})
        return request["id"]

    def waiting_request(self, key: str, *, actor_login: str, text: str) -> dict:
        """A real WAITING_USER request, created through the real route with the native profile off.

        The platform has no authorized agent runtime, so the service itself resolves the request to
        WAITING_USER with the owner action that is missing. No agent CLI is started for it.
        """
        import uuid
        path = f"/v1/workspaces/{self.workspaces[key]}/requests"
        status, body = http_json(self.base, path, method="POST",
                                 body={"text": text, "task_kind": "TRAINING",
                                       "agent_profile": "codex-local", "runtime_kind": "cli",
                                       "budget": {"max_minutes": 5, "max_repair_attempts": 0},
                                       "autonomy": "propose_only"},
                                 headers={ACTOR_HEADER: actor_login,
                                          "Idempotency-Key": f"qa-waiting-{uuid.uuid4().hex}"})
        assert status == 202 and isinstance(body, dict), (status, body)
        return body

    def _serve(self) -> None:
        import logging

        import uvicorn
        self.port = free_port()
        self.log = self.tmp / "server.log"
        config = uvicorn.Config(self.bridge, host="127.0.0.1",
                                port=self.port, log_level="info", access_log=True,
                                log_config=None)
        self.server = uvicorn.Server(config)
        handler = logging.FileHandler(self.log, encoding="utf-8")
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            logger.handlers = [handler]
            logger.propagate = False
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        wait_ready(f"http://127.0.0.1:{self.port}/health")

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def pump(self, workspace_id: str, run_id: str) -> None:
        """Execute one queued run on the genuine local CPU lane.

        This is the same submission path the accepted proposal-run tests use; nothing about the
        execution is stubbed, only its timing is made deterministic.
        """
        from agent_platform.tests.test_proposal_training_runs import _run_queued
        _run_queued(self.platform, self.platform.workspace(workspace_id), run_id)

    def rows(self, workspace_id: str, query: str, params: tuple = ()) -> list[dict]:
        """One bounded read-only SQLite query against a real workspace database file."""
        path = Path(self.platform.workspace(workspace_id).workbench.session.path)
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, params)]

    def job_rows(self, workspace_id: str) -> list[dict]:
        return self.rows(workspace_id, "SELECT id,kind,state,payload FROM jobs ORDER BY rowid")

    def launch_counts(self, workspace_id: str, run_id: str) -> dict:
        """Durable proof that one approval opened exactly one intent."""
        jobs = self.rows(workspace_id,
                         "SELECT COUNT(*) AS n FROM jobs WHERE kind='run.submit' "
                         "AND json_extract(payload,'$.run_id')=?", (run_id,))
        events = self.rows(workspace_id,
                           "SELECT COUNT(*) AS n FROM events WHERE event_type='run.queued' "
                           "AND aggregate_id=?", (run_id,))
        return {"submit_jobs": jobs[0]["n"] if jobs else -1,
                "queued_events": events[0]["n"] if events else -1}

    def close(self, receipt: Receipt) -> None:
        # Nothing may still be waiting on a hold while the server shuts down: the releases are set
        # before the join, and every hold that expired on its own bounded wait is reported instead
        # of being silently tolerated.
        self.hold.release.set()
        self.hold_ask.release.set()
        receipt.note(json.dumps({"holds_at_teardown": {
            "run": self.hold.holds, "ask": self.hold_ask.holds,
            "abandoned_run": self.hold.abandoned, "abandoned_ask": self.hold_ask.abandoned}}))
        with contextlib.suppress(Exception):
            if self.thread is not None:
                self.server.should_exit = True
                self.thread.join(timeout=45)
                stopped = not self.thread.is_alive()
                receipt.check("server_thread_stopped", stopped)
                if not stopped:
                    # A teardown that does not finish must explain itself: the stack of the thread
                    # that is still running is evidence, not a flake to retry away.
                    receipt.note(json.dumps({"server_thread_stack": thread_stack(self.thread)}))
                receipt.check("port_released", port_closed(self.port))
        with contextlib.suppress(Exception):
            self.platform.close()


# --------------------------------------------------------------------------- GUI helpers

def open_workspace(page, base: str, workspace_id: str) -> None:
    page.goto(base, wait_until="networkidle", timeout=45000)
    page.wait_for_timeout(600)
    page.locator("select").first.select_option(workspace_id)
    page.wait_for_timeout(1200)


def select_workspace(page, workspace_id: str, *, settle_ms: int = 900) -> None:
    page.locator("select").first.select_option(workspace_id)
    page.wait_for_timeout(settle_ms)


def open_requests(page) -> None:
    """Expand the requests panel and leave it expanded.

    ``open`` is a boolean attribute, so ``get_attribute("open")`` returns "" once the panel is
    open -- falsy. Testing that for truthiness clicks the summary of an already-open panel and
    shuts it, which hides every row and makes its text and buttons unreadable. Read the DOM
    property instead.
    """
    if not page.locator("details.requests-box").count():
        return
    if not page.evaluate("() => {const d=document.querySelector('details.requests-box');"
                         " return d ? d.open : false;}"):
        page.locator("details.requests-box").first.locator("summary").click()
        page.wait_for_timeout(300)
    page.evaluate("() => {const d=document.querySelector('details.requests-box');"
                  " if(d) d.open=true;}")


def request_row(page, request_id: str):
    open_requests(page)
    return page.locator(f".request-row:has-text('{request_id[:12]}')").first


def settle(page, timeout: float = 20000) -> None:
    page.wait_for_timeout(400)
    deadline = time.monotonic() + timeout / 1000
    while time.monotonic() < deadline:
        if page.locator(".request-row").count():
            return
        page.wait_for_timeout(200)


SNAPSHOT_JS = """() => {
  const q = s => document.querySelector(s);
  const inspector = q('.inspector');
  const eyebrow = inspector ? (inspector.querySelector('.eyebrow')?.textContent || '') : '';
  const match = eyebrow.match(/RUN INSPECTOR\\s*[·:]\\s*(\\S+)/);
  return {
    inspector_present: !!inspector,
    selected_run: match ? match[1] : '',
    draft: q('#ask') ? q('#ask').value : null,
    notice: (q('main.main > .alert.success')?.innerText || '').trim(),
    error: (q('main.main > .alert.error')?.innerText || '').trim(),
  };
}"""


def dom_snapshot(page) -> dict:
    """The four pieces of on-screen state a late response must never repaint.

    ``draft`` is the ask textarea, ``selected_run`` the run open in the inspector, and the notice
    and error are read from the two top-level alert bars only (the inspector and the accounts panel
    have their own alerts, which belong to other flows).
    """
    return page.evaluate(SNAPSHOT_JS)


def set_actor(browser: Browser, login: str) -> None:
    """Select the fixture identity used by pages created after this call.

    The QA bridge maps ``X-QA-Actor`` onto one allowlisted fixture login and strips it before the
    production app runs, so a page can never name an arbitrary actor and production identity
    handling is untouched.
    """
    browser.context.set_extra_http_headers({ACTOR_HEADER: login})


def idle_pages(browser: Browser, keep=()) -> int:
    """Take every other open page off the app before the actor changes.

    The QA bridge reads the actor from a context-level header, so a page left open keeps polling
    under the *next* actor's identity. For the cases that switch identity that produces requests
    (and failures) belonging to no scenario at all -- a non-member polling a workspace it cannot
    see answers 404 on every scoped route. Pages are navigated away instead of closed, so the
    handle stays valid for a later goto.
    """
    parked = 0
    for open_page in list(browser.context.pages):
        if open_page in keep or open_page.is_closed():
            continue
        with contextlib.suppress(Exception):
            open_page.goto("about:blank", wait_until="commit", timeout=15000)
            parked += 1
    return parked


def pages_on_app(browser: Browser) -> list[str]:
    """Open pages that are still served by the local app (and therefore still poll it)."""
    urls = []
    for open_page in browser.context.pages:
        if open_page.is_closed():
            continue
        url = open_page.url or ""
        if url.startswith(("http://127.0.0.1", "http://localhost")):
            urls.append(url)
    return urls


def thread_stack(thread: threading.Thread) -> list[str]:
    """The frames a still-running thread is sitting in, for evidence rather than guesswork."""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return []
    return [f"{Path(item.filename).name}:{item.lineno} {item.name}"
            for item in traceback.extract_stack(frame)]


def prove_identity(page, fixture: "Fixture", workspace_id: str, login: str) -> dict:
    """Prove the page is really that actor, with that workspace role, before asserting on it."""
    expected = fixture.actor(login)
    me = api_get(page, "/v1/me")
    actor = (me["body"] or {}).get("id", "") if isinstance(me["body"], dict) else ""
    role = ""
    listing = api_get(page, "/v1/workspaces")
    if isinstance(listing["body"], list):
        for row in listing["body"]:
            if row.get("id") == workspace_id:
                role = row.get("role", "")
    return {"actor": actor, "expected": expected, "role": role, "match": actor == expected}


def approval_posts(fixture, workspace_id: str) -> list[dict]:
    """POSTs the approval control itself issued.

    The page also sends deliberate probes (the gated-role 403 probes), so only requests carrying a
    key the control minted are counted as CTA launches. The bridge records the exact key it saw.
    """
    return [row for row in fixture.bridge.seen
            if row["method"] == "POST" and "/requests/" in (row["path"] or "")
            and (row["path"] or "").endswith("/run") and workspace_id in (row["path"] or "")
            and str(row.get("idempotency_key_in") or "").startswith("proposal:")]


def ask_posts(fixture, workspace_id: str) -> list[dict]:
    """POSTs to ``/requests`` for one workspace, whatever key they carried."""
    needle = f"/v1/workspaces/{workspace_id}/requests"
    return [row for row in fixture.bridge.seen
            if row["method"] == "POST" and row["path"] == needle]


def api_get(page, path: str):
    """Read the API the same way the page does, from the page's own origin.

    Going through the page keeps the configured-origin and Host handling identical to what the
    GUI experiences, so an assertion here is a statement about the real served app.
    """
    try:
        return page.evaluate(
            """async (p) => {
                 const r = await fetch(p, {redirect: "manual",
                                           headers: {Accept: "application/json"}});
                 let body = null;
                 try { body = await r.json(); } catch (e) { body = null; }
                 return {status: r.status, type: r.type, url: r.url, body};
               }""", path)
    except Exception as exc:  # noqa: BLE001 - reported, never silently swallowed
        return {"status": -1, "type": "fetch_failed", "url": path, "body": None,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def api_post_approval(page, path: str, key: str):
    """One direct approval POST from the page, carrying the configured Origin through the bridge."""
    try:
        return page.evaluate(
            """async ({path, key}) => {
                 const r = await fetch(path, {method: "POST", redirect: "manual",
                     headers: {"Content-Type": "application/json", "Idempotency-Key": key},
                     body: JSON.stringify({confirm: true})});
                 let body = null;
                 try { body = await r.json(); } catch (e) { body = null; }
                 return {status: r.status, body};
               }""", {"path": path, "key": key})
    except Exception as exc:  # noqa: BLE001
        return {"status": -1, "body": None, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def runs_for(page, workspace_id: str, experiment_id: str) -> list[dict]:
    answer = api_get(page, f"/v1/workspaces/{workspace_id}/runs?limit=500")
    if answer["status"] != 200 or not isinstance(answer["body"], list):
        raise QAError("runs_read_failed", {k: str(v)[:200] for k, v in answer.items()})
    return [row for row in answer["body"] if row.get("experiment_id") == experiment_id]


def all_runs(page, workspace_id: str) -> list[dict]:
    answer = api_get(page, f"/v1/workspaces/{workspace_id}/runs?limit=500")
    if answer["status"] != 200 or not isinstance(answer["body"], list):
        raise QAError("runs_read_failed", {k: str(v)[:200] for k, v in answer.items()})
    return answer["body"]


def request_records(page, workspace_id: str) -> list[dict]:
    answer = api_get(page, f"/v1/workspaces/{workspace_id}/requests?limit=200")
    if answer["status"] != 200 or not isinstance(answer["body"], list):
        raise QAError("requests_read_failed", {k: str(v)[:200] for k, v in answer.items()})
    return answer["body"]


def store_state(page) -> dict:
    return page.evaluate("""(key) => {
        let raw = null;
        try { raw = window.localStorage.getItem(key); } catch (e) { raw = 'READ_FAILED'; }
        let parsed = null;
        try { parsed = raw ? JSON.parse(raw) : null; } catch (e) { parsed = 'UNPARSEABLE'; }
        return {raw_length: raw ? raw.length : 0, parsed};
    }""", APPROVAL_STORE_KEY)


def seed_store(page, *, version: int = 1, records: dict | None = None) -> None:
    page.evaluate("""({key, value}) => window.localStorage.setItem(key, value)""",
                  {"key": APPROVAL_STORE_KEY,
                   "value": json.dumps({"version": version, "records": records or {}})})


def raw_store(page):
    return page.evaluate("(key) => window.localStorage.getItem(key)", APPROVAL_STORE_KEY)


def restore_store(page, raw) -> None:
    page.evaluate("""({key, value}) => {
        if (value === null) { window.localStorage.removeItem(key); }
        else { window.localStorage.setItem(key, value); }
    }""", {"key": APPROVAL_STORE_KEY, "value": raw})


def fault_storage(page, *, get: bool = False, set_after: int | None = None) -> None:
    """Install a storage fault before the next document load (own profile only).

    ``get`` makes reads throw for the whole page. ``set_after`` lets the first N writes succeed and
    makes every later write throw, which is the only way to reach the post-202 write failure
    without also breaking the pre-POST write.
    """
    script = """(() => {
        const proto = window.Storage.prototype;
        const realGet = proto.getItem, realSet = proto.setItem;
        window.__qaWrites = 0;
        if (%s) {
            proto.getItem = function () { throw new Error('QA storage read failure'); };
        }
        if (%s) {
            proto.setItem = function (...args) {
                if (window.__qaWrites >= %s) { throw new Error('QA storage write failure'); }
                window.__qaWrites += 1;
                return realSet.apply(this, args);
            };
        }
    })();""" % ("true" if get else "false",
                "true" if set_after is not None else "false",
                0 if set_after is None else set_after)
    page.add_init_script(script)


def offered(locator) -> bool:
    """True only when the control is present and enabled right now.

    ``is_enabled`` waits for the element to be attached, so asking it about a control that a late
    response legitimately replaced (an approval CTA that became "View run") blocks for the whole
    default timeout. This asks the same question with a short, explicit bound and reports a
    detached control as not offered.
    """
    try:
        return locator.count() > 0 and locator.first.is_enabled(timeout=1500)
    except Exception:  # noqa: BLE001 - a control that cannot be read is not offered
        return False


def scroll_and_shot(page, path: Path, locator) -> dict:
    """One element screenshot, taken only after the element is scrolled into the viewport.

    A viewport screenshot of a tall page cuts the approval control, so the shot is taken from the
    element itself and the receipt records the measured box: a written file whose box is outside
    the viewport would not be evidence that the control is visible on a 1366x768 desktop.
    """
    box = locator.bounding_box()
    visible = bool(box) and box["width"] > 0 and box["height"] > 0
    in_view = False
    if visible:
        locator.scroll_into_view_if_needed()
        page.wait_for_timeout(300)
        box = locator.bounding_box()
        viewport = page.viewport_size or {}
        in_view = bool(box) and box["y"] >= -1 \
            and (box["y"] + box["height"]) <= (viewport.get("height", 0) + 1)
        locator.screenshot(path=str(path))
    return {"written": path.is_file(), "visible": visible, "in_viewport": in_view,
            "box": {k: round(v) for k, v in (box or {}).items()} if box else None}


def clearing_advice(text: str) -> bool:
    """True only when the page actually tells the user to clear browser storage.

    The truthful guidance forbids it ("do not clear site data, which would discard a key the server
    may already have accepted"), so a prohibition must not read as advice.
    """
    low = text.lower()
    if "do not clear site data" in low or "do not clear this site" in low:
        return False
    return "clear site data" in low or "clear this site" in low


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--shots", type=Path,
                        default=Path(tempfile.gettempdir()) / "proposal-run-ui-shots")
    args = parser.parse_args(argv)
    args.shots.mkdir(parents=True, exist_ok=True)

    budget_started = time.monotonic()
    receipt = Receipt("proposal-approved-run-ui")
    console = _ConsoleTap()
    receipt.note(json.dumps({"git": git_head(), "dist": {
        "index.html": sha256_file(DIST / "index.html") if (DIST / "index.html").is_file() else "MISSING",
        **{f"assets/{p.name}": sha256_file(p) for p in sorted((DIST / "assets").glob("*"))
           if p.is_file()}}}))
    receipt.note(json.dumps({name: (sha256_file(ROOT / name) if (ROOT / name).is_file() else "MISSING")
                             for name in ASSETS}))
    _assert_no_process_kill_code()

    tmp = Path(tempfile.mkdtemp(prefix="proposal-run-ui-"))
    fixture = None
    browser = None
    try:
        fixture = Fixture(tmp, login=COORDINATOR, label="proposal").build()
        training = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
        processing = fixture.proposal("P", task_kind="Processing", actor_login=COORDINATOR)

        with OwnedBrowser(args.shots) as browser:
            # ---- owner: the eligible action, exactly one intent --------------------------
            browser.context.set_extra_http_headers({ACTOR_HEADER: COORDINATOR})
            page = browser.page(width=1366, height=768)
            console.attach(page, "owner")
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            who = prove_identity(page, fixture, fixture.workspaces["A"], COORDINATOR)
            receipt.check("owner_page_is_really_the_coordinator", who["match"], who)
            receipt.equal("owner_workspace_role", who["role"], "owner")
            row = request_row(page, training.request_id)
            button = row.locator("button", has_text="Approve & run locally")
            receipt.check("owner_sees_approve_action", button.count() == 1)
            receipt.check("owner_action_enabled", offered(button))
            receipt.check("owner_row_shows_pinned_baseline",
                          training.experiment.id[:12] in row.inner_text())
            receipt.check("owner_row_marks_static_validation_only",
                          "Static validation only" in row.inner_text())
            receipt.check("owner_row_distinguishes_prepared_from_run",
                          "nothing has run from it yet" in row.inner_text())

            before = len(approval_posts(fixture, fixture.workspaces["A"]))
            if offered(button):
                button.first.click()
                page.wait_for_timeout(2500)
            posts = approval_posts(fixture, fixture.workspaces["A"])
            receipt.equal("one_post_per_click", len(posts) - before, 1)
            # The durable run rows are the proof of one intent: a queued job may already have
            # been consumed by the live scheduler, but the run it created cannot disappear.
            runs = runs_for(page, fixture.workspaces["A"], training.experiment.id)
            receipt.equal("one_run_created_for_proposal", len(runs), 1)
            receipt.check("view_run_offered_after_202",
                          row.locator("button", has_text="View run").count() == 1)
            receipt.check("no_second_action_after_202",
                          row.locator("button", has_text="Approve & run locally").count() == 0)

            # the accepted run really executes on the local CPU lane, then reaches a terminal state
            run_id = runs[0]["id"] if runs else ""
            receipt.check("approved_run_links_to_pinned_baseline",
                          bool(runs) and runs[0]["experiment_id"] == training.experiment.id)
            if run_id:
                fixture.pump(fixture.workspaces["A"], run_id)
            deadline = time.monotonic() + HEADLESS_BUDGET_SECONDS * 0.3
            status = ""
            run_json = {}
            while time.monotonic() < deadline:
                answer = api_get(page, f"/v1/workspaces/{fixture.workspaces['A']}/runs/{run_id}")
                run_json = answer["body"] or {}
                status = run_json.get("status", "")
                if status in ("SUCCEEDED", "FAILED", "CANCELLED"):
                    break
                time.sleep(1.0)
            receipt.equal("approved_training_run_terminal", status, "SUCCEEDED")
            receipt.check("training_run_measured_metric", bool(run_json.get("metrics")),
                          {"metrics": run_json.get("metrics")})
            # The synthetic Training recipe registers a finite mse; a NaN/inf would satisfy a bare
            # truthiness check on the metrics map, so finiteness is asserted on the real number.
            measured = (run_json.get("metrics") or {}).get("mse")
            receipt.check("training_run_metric_is_finite",
                          isinstance(measured, (int, float)) and math.isfinite(measured),
                          {"mse": measured})
            receipt.check("training_run_error_empty", not run_json.get("error_message"),
                          run_json.get("error_message"))
            # the GUI's own inspector offers the run it accepted
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            receipt.check("view_run_selects_that_run",
                          run_id[:12] in page.locator("body").inner_text())

            # ---- Processing: genuinely launched and completed, with no score ------------
            set_actor(browser, COORDINATOR)
            p = browser.page(width=1366, height=768)
            console.attach(p, "processing")
            open_workspace(p, fixture.base, fixture.workspaces["P"])
            settle(p)
            prow = request_row(p, processing.request_id)
            pbutton = prow.locator("button", has_text="Approve & run locally")
            processing_ready = offered(pbutton)
            receipt.check("processing_owner_can_approve", processing_ready,
                          prow.inner_text()[:400])
            if processing_ready:
                pbutton.first.click()
                p.wait_for_timeout(2500)
            pruns = runs_for(p, fixture.workspaces["P"], processing.experiment.id)
            receipt.equal("processing_one_run_created", len(pruns), 1)
            if pruns:
                fixture.pump(fixture.workspaces["P"], pruns[0]["id"])
                deadline = time.monotonic() + HEADLESS_BUDGET_SECONDS * 0.3
                pstatus = ""
                pjson = {}
                while time.monotonic() < deadline:
                    pjson = api_get(p, f"/v1/workspaces/{fixture.workspaces['P']}"
                                       f"/runs/{pruns[0]['id']}")["body"] or {}
                    pstatus = pjson.get("status", "")
                    if pstatus in ("SUCCEEDED", "FAILED", "CANCELLED"):
                        break
                    time.sleep(1.0)
                receipt.equal("approved_processing_run_terminal", pstatus, "SUCCEEDED")
                receipt.check("processing_run_has_no_metric", not pjson.get("metrics"),
                              {"metrics": pjson.get("metrics")})
                receipt.check("processing_run_not_official",
                              pjson.get("official_score") in (None, False),
                              pjson.get("official_score"))
                artifacts = fixture.platform.workspace(fixture.workspaces["P"]) \
                    .workbench.artifacts(pruns[0]["id"])
                rendered = json.dumps(artifacts, default=str)
                receipt.check("processing_declared_outputs_written",
                              "processed.csv" in rendered and "report.json" in rendered,
                              rendered[:400])
                # The declared outputs are the real CPU products: the fixture source doubles each
                # input row, so the file contents prove a genuine run rather than an empty success.
                csv_rows = [row for row in fixture.rows(
                    fixture.workspaces["P"],
                    "SELECT relative_path FROM artifacts WHERE run_id=? AND relative_path LIKE '%processed.csv'",
                    (pruns[0]["id"],))]
                receipt.check("processing_outputs_are_real_cpu_products", bool(csv_rows), csv_rows)
            p.close()

            # ---- same-frame double dispatch while the first POST is provably held -------
            # A sequential click (or a click on an already-disabled button) is not proof that a
            # concurrent second dispatch was refused, so two synthetic click events are dispatched
            # into the same element in the same task, and the first POST is held open on the server
            # before the second one is dispatched.
            sameframe = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            sfrow = request_row(page, sameframe.request_id)
            sf_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            fixture.hold.arm()
            dispatched = page.evaluate("""() => {
                const rows = [...document.querySelectorAll('.request-row')];
                const row = rows.find(r => r.textContent.includes(%s));
                if (!row) return 'no_row';
                const button = [...row.querySelectorAll('button')]
                    .find(b => b.textContent.includes('Approve'));
                if (!button) return 'no_button';
                const event = () => button.dispatchEvent(new MouseEvent('click',
                    {bubbles: true, cancelable: true, view: window}));
                event(); event();
                return 'dispatched_twice';
            }""" % json.dumps(sameframe.request_id[:12]))
            receipt.equal("same_frame_double_dispatch_dispatched", dispatched, "dispatched_twice")
            held_first = fixture.hold.wait_started(15)
            receipt.check("same_frame_first_post_was_provably_in_flight", held_first)
            during = approval_posts(fixture, fixture.workspaces["A"])[sf_before:]
            receipt.equal("same_frame_one_post_while_first_held", len(during), 1)
            fixture.hold.release.set()
            released = fixture.hold.wait_released(20)
            receipt.check("same_frame_hold_released", released is True, {"released": released})
            page.wait_for_timeout(2500)
            sf_posts = approval_posts(fixture, fixture.workspaces["A"])[sf_before:]
            sf_keys = {row.get("idempotency_key_in") for row in sf_posts}
            receipt.equal("same_frame_double_dispatch_one_post", len(sf_posts), 1)
            receipt.equal("same_frame_one_distinct_key", len(sf_keys), 1)
            sf_runs = runs_for(page, fixture.workspaces["A"], sameframe.experiment.id)
            receipt.equal("same_frame_one_run", len(sf_runs), 1)
            sf_run_id = sf_runs[0]["id"] if sf_runs else ""
            sf_key = next(iter(sf_keys), "")
            sf_sql = fixture.launch_counts(fixture.workspaces["A"], sf_run_id) if sf_run_id else {}
            receipt.equal("same_frame_one_submit_job", sf_sql.get("submit_jobs"), 1)
            receipt.equal("same_frame_one_queued_event", sf_sql.get("queued_events"), 1)
            keyed_runs = fixture.rows(fixture.workspaces["A"],
                                      "SELECT COUNT(*) AS n FROM runs WHERE request_key=?", (sf_key,))
            receipt.equal("same_frame_one_run_row_for_the_key",
                          keyed_runs[0]["n"] if keyed_runs else -1, 1)
            receipt.check("same_frame_view_run_after_release",
                          sfrow.locator("button", has_text="View run").count() == 1,
                          sfrow.inner_text()[-200:])

            # ---- double click, and a same-frame concurrent second call -------------------
            fresh = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            row2 = request_row(page, fresh.request_id)
            before2 = len(approval_posts(fixture, fixture.workspaces["A"]))
            target = row2.locator("button", has_text="Approve & run locally").first
            target.click()
            with contextlib.suppress(Exception):
                target.click(timeout=1000)
            page.wait_for_timeout(2500)
            receipt.equal("double_click_one_post",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - before2, 1)

            # ---- 503 after acceptance is ambiguous, and the same key replays ------------
            ambiguous = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            row3 = request_row(page, ambiguous.request_id)
            runs_before = len(runs_for(page, fixture.workspaces["A"], ambiguous.experiment.id))
            amb_button = row3.locator("button", has_text="Approve & run locally")
            amb_ready = offered(amb_button)
            receipt.check("ambiguous_owner_can_approve", amb_ready, row3.inner_text()[:400])
            fixture.gate.armed = 1
            if amb_ready:
                amb_button.first.click()
                page.wait_for_timeout(2500)
            # The transport failure is not success: the row must not claim an accepted launch. The
            # run itself was genuinely accepted upstream, so the authoritative run may legitimately
            # be adopted afterwards -- that is asserted separately, with the key replay below.
            amb_text = row3.inner_text()
            receipt.check("ambiguous_failure_is_not_reported_as_success",
                          "one local run accepted" not in amb_text.lower()
                          and "QA injected transport failure" in amb_text, amb_text[-260:])
            body = page.locator("body").inner_text()
            receipt.check("ambiguous_failure_surfaces_an_error",
                          "QA injected transport failure" in body or "503" in body)
            console.provoked(status=503,
                             path=f"/v1/workspaces/{fixture.workspaces['A']}/requests/"
                                  f"{ambiguous.request_id}/run",
                             test="ambiguous_failure_is_not_reported_as_success",
                             actor=COORDINATOR)
            after_ambiguous = len(runs_for(page, fixture.workspaces["A"], ambiguous.experiment.id))
            receipt.equal("ambiguous_failure_still_created_exactly_one_intent",
                          after_ambiguous, runs_before + 1)

            # The genuine upstream answer is kept as raw fixture evidence: the 503 was injected only
            # after the app itself answered 202 with a run id for this exact key.
            upstream = fixture.gate.accepted or {}
            upstream_run_id = str(upstream.get("run_id") or "")
            upstream_key = str(upstream.get("idempotency_key") or "")
            receipt.check("injected_503_upstream_was_a_genuine_202",
                          upstream.get("status") == 202 and bool(upstream_run_id),
                          {"status": upstream.get("status"), "run_id": upstream_run_id,
                           "path": upstream.get("path"), "body": upstream.get("body")})
            receipt.check("injected_503_key_matches_the_control_post",
                          upstream_key.startswith("proposal:") and upstream_key in
                          {row.get("idempotency_key_in") for row in approval_posts(
                              fixture, fixture.workspaces["A"])},
                          {"upstream_key": upstream_key})
            amb_sql = fixture.launch_counts(fixture.workspaces["A"], upstream_run_id)
            receipt.equal("injected_503_one_submit_job", amb_sql.get("submit_jobs"), 1)
            receipt.equal("injected_503_one_queued_event", amb_sql.get("queued_events"), 1)
            receipt.check("injected_503_raw_answer_preserved", bool(upstream.get("body")),
                          {"body": str(upstream.get("body"))[:200]})
            (args.shots / "upstream-202.json").write_text(
                json.dumps(upstream, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            # Replaying the same key must return the same run and open no second intent.
            replay_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            replay = api_post_approval(
                page, f"/v1/workspaces/{fixture.workspaces['A']}/requests/"
                      f"{ambiguous.request_id}/run", upstream_key)
            receipt.equal("injected_503_retry_key_replays_same_run",
                          (replay.get("body") or {}).get("id"), upstream_run_id)
            receipt.equal("injected_503_retry_created_no_second_run",
                          len(runs_for(page, fixture.workspaces["A"], ambiguous.experiment.id)),
                          after_ambiguous)
            replay_sql = fixture.launch_counts(fixture.workspaces["A"], upstream_run_id)
            receipt.equal("injected_503_retry_created_no_second_job",
                          replay_sql.get("submit_jobs"), 1)
            # The deliberate replay is itself a POST, so exactly one new POST carrying exactly the
            # upstream key is the claim: a retry that minted another key would show up here.
            replay_posts = approval_posts(fixture, fixture.workspaces["A"])[replay_before:]
            receipt.equal("injected_503_retry_replayed_the_same_key",
                          [row.get("idempotency_key_in") for row in replay_posts], [upstream_key])
            # the DOM path: if the control still offers a retry, replaying it must not add an intent
            if offered(amb_button):
                amb_button.first.click()
                page.wait_for_timeout(2500)
            receipt.equal("same_key_retry_creates_no_second_run",
                          len(runs_for(page, fixture.workspaces["A"], ambiguous.experiment.id)),
                          after_ambiguous)

            # ---- reload keeps the accepted approval -------------------------------------
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            row4 = request_row(page, training.request_id)
            before4 = len(approval_posts(fixture, fixture.workspaces["A"]))
            receipt.check("reload_keeps_view_run", row4.locator("button", has_text="View run").count() == 1)
            page.reload(wait_until="networkidle")
            page.wait_for_timeout(1500)
            receipt.equal("reload_posts_nothing_new",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - before4, 0)
            # The reload assertion must be made on an actually expanded panel: a collapsed one
            # renders no text and no buttons, which would "pass" a count of zero for the wrong
            # reason.
            row4b = request_row(page, training.request_id)
            open_requests(page)
            receipt.check("reload_keeps_view_run_after_reload",
                          row4b.locator("button", has_text="View run").count() == 1,
                          row4b.inner_text()[-260:])
            # The ambiguous intent survives a reload under the very same run id, with no new POST.
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            row_amb = request_row(page, ambiguous.request_id)
            before_amb = len(approval_posts(fixture, fixture.workspaces["A"]))
            receipt.check("injected_503_same_uuid_visible_after_reload",
                          upstream_run_id[:12] in row_amb.inner_text(), row_amb.inner_text()[-260:])
            receipt.equal("injected_503_reload_posts_nothing",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - before_amb, 0)

            # ---- role gates are truthful, proven per page, and cause no POST ------------
            gated = ((MEMBER, "member", fixture.workspaces["A"], training.request_id, "member"),
                     (VIEWER, "viewer", fixture.workspaces["A"], training.request_id, "viewer"))
            for login, label, workspace_id, request_id, expect_role in gated:
                # Park the already-open pages first: they would otherwise keep polling workspace A
                # while the context header carries this gated actor.
                parked = idle_pages(browser)
                receipt.check(f"{label}_no_page_is_left_polling_as_the_next_actor",
                              not pages_on_app(browser), {"parked": parked,
                                                          "still_on_app": pages_on_app(browser)[:3]})
                set_actor(browser, login)
                pg = browser.page(width=1366, height=768)
                console.attach(pg, label)
                open_workspace(pg, fixture.base, workspace_id)
                settle(pg)
                who = prove_identity(pg, fixture, workspace_id, login)
                receipt.check(f"{label}_page_is_really_{label}", who["match"], who)
                receipt.equal(f"{label}_workspace_role", who["role"], expect_role)
                r = request_row(pg, request_id)
                before_r = len(approval_posts(fixture, workspace_id))
                button_r = r.locator("button", has_text="Approve & run locally")
                text = r.inner_text()
                receipt.check(f"{label}_action_present_but_disabled",
                              button_r.count() > 0 and not offered(button_r), text[:200])
                receipt.check(f"{label}_shows_truthful_reason",
                              "owner" in text.lower(), text[:200])
                # a real gated POST with a valid configured origin must be refused by the server
                runs_before_role = len(runs_for(pg, workspace_id, training.experiment.id))
                probe_path = f"/v1/workspaces/{workspace_id}/requests/{request_id}/run"
                answer = api_post_approval(pg, probe_path, "qa-gated-role-probe")
                receipt.equal(f"{label}_api_denies_with_403", answer["status"], 403)
                receipt.check(f"{label}_denial_is_permission_not_origin",
                              isinstance(answer["body"], dict)
                              and answer["body"].get("category") == "PERMISSION_DENIED",
                              answer["body"])
                console.provoked(status=403, path=probe_path,
                                 test=f"{label}_api_denies_with_403", actor=login)
                receipt.equal(f"{label}_api_denial_created_no_run",
                              len(runs_for(pg, workspace_id, training.experiment.id)),
                              runs_before_role)
                receipt.equal(f"{label}_page_posted_nothing",
                              len(approval_posts(fixture, workspace_id)) - before_r, 0)
                pg.close()
            # Read durably rather than through the (now parked) coordinator page: the claim is about
            # what the gated probes wrote, so it is read straight from the workspace file.
            receipt.equal("gated_roles_created_no_run",
                          fixture.rows(fixture.workspaces["A"],
                                       "SELECT COUNT(*) AS n FROM runs WHERE experiment_id=?",
                                       (training.experiment.id,))[0]["n"], 1)

            # ---- every other advertised refusal, with an exact API probe ----------------
            # Three distinct authorization gates, each with its own truthful hint and its own real
            # 403 from the route: the coordinator in a workspace it does not own, a workspace owner
            # who is not the coordinator, and a coordinator who does not own the request.
            owner_probe = fixture.proposal("owned", task_kind="TRAINING", actor_login=COORDINATOR)
            owner_request = fixture.proposal("owned", task_kind="TRAINING", actor_login=WS_OWNER)
            member_request = fixture.proposal("A", task_kind="TRAINING", actor_login=MEMBER)
            gate_cases = (
                (COORDINATOR, "coordinator_member", fixture.workspaces["owned"],
                 owner_probe.request_id, "stays with the workspace owner", owner_probe),
                (WS_OWNER, "wsowner_not_coordinator", fixture.workspaces["owned"],
                 owner_request.request_id, "configured coordinator owner", owner_request),
                (COORDINATOR, "not_request_owner", fixture.workspaces["A"],
                 member_request.request_id, "request owner", member_request),
            )
            for login, label, workspace_id, request_id, expected_hint, proposal in gate_cases:
                parked = idle_pages(browser)
                receipt.check(f"gate_{label}_no_page_is_left_polling_as_the_next_actor",
                              not pages_on_app(browser), {"parked": parked,
                                                          "still_on_app": pages_on_app(browser)[:3]})
                set_actor(browser, login)
                pg = browser.page(width=1366, height=768)
                console.attach(pg, label)
                open_workspace(pg, fixture.base, workspace_id)
                settle(pg)
                who = prove_identity(pg, fixture, workspace_id, login)
                receipt.check(f"gate_{label}_page_is_really_the_actor", who["match"], who)
                r = request_row(pg, request_id)
                text = r.inner_text()
                before_g = len(approval_posts(fixture, workspace_id))
                runs_before_g = len(runs_for(pg, workspace_id, proposal.experiment.id))
                jobs_before_g = len(fixture.job_rows(workspace_id))
                btn = r.locator("button", has_text="Approve & run locally")
                enabled = offered(btn)
                receipt.check(f"gate_{label}_action_is_disabled", not enabled, text[:220])
                receipt.check(f"gate_{label}_hint_is_truthful", expected_hint in text, text[:220])
                probe_path = f"/v1/workspaces/{workspace_id}/requests/{request_id}/run"
                answer = api_post_approval(pg, probe_path, f"qa-gate-{label}")
                receipt.equal(f"gate_{label}_api_refuses", answer["status"], 403)
                # The route answers 403 through two different guards, so the exact body is asserted
                # per case instead of one blanket shape: the role/ownership guard answers
                # {"error", "category": "PERMISSION_DENIED"}, while the coordinator-administration
                # guard answers FastAPI's {"detail": ...} (main.py:266-270, outside this slice).
                body = answer["body"] if isinstance(answer["body"], dict) else {}
                denial = body.get("category") == "PERMISSION_DENIED" or (
                    "coordinator owner" in str(body.get("detail", ""))
                    or "local-owner-only" in str(body.get("detail", "")))
                receipt.check(f"gate_{label}_api_refusal_is_permission", denial, body)
                console.provoked(status=403, path=probe_path,
                                 test=f"gate_{label}_api_refuses", actor=login)
                receipt.equal(f"gate_{label}_created_no_run",
                              len(runs_for(pg, workspace_id, proposal.experiment.id)),
                              runs_before_g)
                receipt.equal(f"gate_{label}_created_no_job",
                              len(fixture.job_rows(workspace_id)), jobs_before_g)
                receipt.equal(f"gate_{label}_page_posted_nothing",
                              len(approval_posts(fixture, workspace_id)) - before_g, 0)
                pg.close()

            # (b) a real WAITING_USER request while the native profile is off, and the labelled
            #     unsupported proposal states. All of these live in workspace A, so one page proves
            #     every hint, and a direct probe per state proves the server refuses them too.
            waiting = fixture.waiting_request(
                "A", actor_login=COORDINATOR, text="QA waiting request: the profile is off")
            unsupported = {
                "eda": fixture.seed_unsupported_proposal(
                    "A", task_kind="EDA", text="QA-only unsupported EDA proposal",
                    baseline_id=training.experiment.id, evaluation=None, metrics_allowed=True),
                "testing": fixture.seed_unsupported_proposal(
                    "A", task_kind="Testing", text="QA-only unsupported Testing proposal",
                    baseline_id=training.experiment.id, evaluation=None, metrics_allowed=True),
                "no_baseline": fixture.seed_unsupported_proposal(
                    "A", task_kind="TRAINING", text="QA-only proposal without a baseline",
                    evaluation=dict(SYNTHETIC_EVALUATION), metrics_allowed=True),
                "no_evaluation": fixture.seed_unsupported_proposal(
                    "A", task_kind="TRAINING", text="QA-only Training proposal without evaluation",
                    baseline_id=training.experiment.id, evaluation=None, metrics_allowed=True),
            }
            states = (
                ("waiting_user", waiting["id"], "AGENT_CODEX_CLI_ENABLED"),
                ("unsupported_eda", unsupported["eda"],
                 "Only a Training or Processing proposal can be launched yet"),
                ("unsupported_testing", unsupported["testing"],
                 "Only a Training or Processing proposal can be launched yet"),
                ("missing_baseline", unsupported["no_baseline"],
                 "not pinned to a baseline experiment"),
                ("missing_evaluation", unsupported["no_evaluation"],
                 "no pinned evaluation contract"),
            )
            set_actor(browser, COORDINATOR)
            pg = browser.page(width=1366, height=768)
            console.attach(pg, "unsupported_states")
            open_workspace(pg, fixture.base, fixture.workspaces["A"])
            settle(pg)
            for label, request_id, expected_hint in states:
                r = request_row(pg, request_id)
                text = r.inner_text()
                before_s = len(approval_posts(fixture, fixture.workspaces["A"]))
                runs_before_s = len(all_runs(pg, fixture.workspaces["A"]))
                jobs_before_s = len(fixture.job_rows(fixture.workspaces["A"]))
                btn = r.locator("button", has_text="Approve & run locally")
                enabled = offered(btn)
                receipt.check(f"state_{label}_action_is_disabled", not enabled, text[:240])
                receipt.check(f"state_{label}_hint_is_truthful",
                              expected_hint.lower() in text.lower(), text[:240])
                # The CTA advertises the refusal instead of posting one: the server probe below is
                # the only POST for this state, and it must not create a run or a job.
                probe_path = f"/v1/workspaces/{fixture.workspaces['A']}/requests/{request_id}/run"
                answer = api_post_approval(pg, probe_path, f"qa-state-{label}")
                receipt.check(f"state_{label}_api_refused",
                              answer["status"] not in (200, 201, 202),
                              {"status": answer["status"], "body": answer["body"]})
                console.provoked(status=answer["status"], path=probe_path,
                                 test=f"state_{label}_api_refused", actor=COORDINATOR)
                receipt.equal(f"state_{label}_api_created_no_run",
                              len(all_runs(pg, fixture.workspaces["A"])), runs_before_s)
                receipt.equal(f"state_{label}_api_created_no_job",
                              len(fixture.job_rows(fixture.workspaces["A"])), jobs_before_s)
                receipt.equal(f"state_{label}_page_posted_nothing",
                              len(approval_posts(fixture, fixture.workspaces["A"])) - before_s, 0)
            # A manual run from the same experiment is not the proposal's acceptance: the pin that
            # proves provenance is the frozen research_proposal block, not the experiment id.
            status_manual, manual_body = http_json(
                fixture.base,
                f"/v1/workspaces/{fixture.workspaces['A']}/experiments/"
                f"{training.experiment.id}/runs",
                method="POST", body={"provider": "local", "steps": 40, "seed": 17, "preflight": True},
                headers={ACTOR_HEADER: COORDINATOR, "Idempotency-Key": "qa-manual-baseline-run"})
            receipt.equal("manual_baseline_run_accepted", status_manual, 202)
            manual_run_id = (manual_body or {}).get("id", "") if isinstance(manual_body, dict) else ""
            manual_run = next((row for row in all_runs(pg, fixture.workspaces["A"])
                               if row.get("id") == manual_run_id), {})
            manual_spec = ((manual_run.get("spec_snapshot") or {}).get("execution_spec") or {})
            receipt.check("manual_baseline_run_has_no_proposal_pin",
                          bool(manual_run_id) and "research_proposal" not in manual_spec,
                          {"run": manual_run_id, "spec_keys": sorted(manual_spec.keys())[:12]})
            manual_row = request_row(pg, unsupported["no_evaluation"])
            receipt.check("manual_baseline_run_is_not_adopted_as_this_proposal",
                          manual_row.locator("button", has_text="View run").count() == 0
                          and manual_row.locator("button",
                                                 has_text="Approve & run locally").count() == 1,
                          manual_row.inner_text()[-260:])
            pg.close()

            # ---- held success / held failure across A -> B and A -> B -> A --------------
            # For each combination the exact approval POST is held open on the server, the target
            # scope is entered, a fresh DOM snapshot (selected run, new draft, notice, error) is
            # taken, and only then is the response released. The comparison after the release is
            # made on a freshly read DOM, and it is only accepted as evidence when the release
            # provably produced the intent it was carrying.
            set_actor(browser, COORDINATOR)
            # The second seeded workspace needs one run of its own to select, so its first proposal
            # is approved through the real route with a real key and left queued: this fixture proves
            # the cross-scope guards, not that workspace's execution.
            b_proposal = fixture.proposal("B", task_kind="TRAINING", actor_login=COORDINATOR)
            b_status, b_body = http_json(
                fixture.base,
                f"/v1/workspaces/{fixture.workspaces['B']}/requests/{b_proposal.request_id}/run",
                method="POST", body={"confirm": True},
                headers={ACTOR_HEADER: COORDINATOR,
                         "Idempotency-Key": f"qa-b-target-{b_proposal.request_id}"})
            b_run_id = str((b_body or {}).get("id") or "") if isinstance(b_body, dict) else ""
            receipt.check("cross_scope_target_workspace_has_its_own_run",
                          b_status == 202 and bool(b_run_id),
                          {"status": b_status, "run": b_run_id})
            held_cases = (("success", False), ("success", True),
                          ("failure", False), ("failure", True))
            for kind, return_to_a in held_cases:
                held = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
                label = f"held_{kind}_A_to_B{'_to_A' if return_to_a else ''}"
                hp = browser.page(width=1366, height=768)
                console.attach(hp, label)
                open_workspace(hp, fixture.base, fixture.workspaces["A"])
                settle(hp)
                hruns_before = len(runs_for(hp, fixture.workspaces["A"], held.experiment.id))
                hrow = request_row(hp, held.request_id)
                fixture.gate.accepted = None
                fixture.hold.arm()
                if kind == "failure":
                    fixture.gate.armed = 1
                # Move to the target scope while the POST is provably in flight.
                post_started = False
                hbutton = hrow.locator("button", has_text="Approve & run locally").first
                h_ready = offered(hrow.locator("button", has_text="Approve & run locally"))
                receipt.check(f"{label}_owner_can_approve", h_ready, hrow.inner_text()[:400])
                if h_ready:
                    hbutton.click()
                post_started = fixture.hold.wait_started(15)
                receipt.check(f"{label}_request_reached_server", post_started)
                if kind == "failure":
                    console.provoked(status=503,
                                     path=f"/v1/workspaces/{fixture.workspaces['A']}/requests/"
                                          f"{held.request_id}/run",
                                     test=f"{label}_release_produced_the_intent", actor=COORDINATOR)
                if not post_started:
                    # A false precondition must fail, not silently skip the comparison: release the
                    # hold so the run can be torn down, then continue into the assertions below.
                    fixture.hold.release.set()
                    fixture.hold.wait_released(20)
                select_workspace(hp, fixture.workspaces["B"])
                if return_to_a:
                    select_workspace(hp, fixture.workspaces["A"])
                target, target_experiment, target_run_id = (
                    (fixture.workspaces["A"], training.experiment.id, run_id)
                    if return_to_a else
                    (fixture.workspaces["B"], b_proposal.experiment.id, b_run_id))
                # Select a run in the target scope so "the selected run" is a real, distinct value,
                # and type a new draft that is identical to nothing else on screen.
                target_row = next(
                    (candidate for candidate in all_runs(hp, target)
                     if candidate.get("id") == target_run_id), None)
                if target_row is not None:
                    hp.locator(f".run-row:has-text('{target_row['id'][:16]}')").first.click()
                    hp.wait_for_timeout(500)
                open_requests(hp)
                draft_marker = f"QA draft kept {label} {int(time.time())}"
                hp.fill("#ask", draft_marker)
                hp.wait_for_timeout(300)
                snapshot_before = dom_snapshot(hp)
                receipt.check(f"{label}_precondition_selected_run_visible",
                              (target_row is None and not snapshot_before["inspector_present"])
                              or (bool(snapshot_before["selected_run"])
                                  and snapshot_before["selected_run"] == (target_row or {}).get("id")),
                              {"snapshot": snapshot_before, "target_run": (target_row or {}).get("id"),
                               "target_scope": target, "target_experiment": target_experiment})
                receipt.check(f"{label}_precondition_fresh_draft_in_place",
                              snapshot_before["draft"] == draft_marker, snapshot_before)
                fixture.hold.release.set()
                released = fixture.hold.wait_released(20)
                receipt.check(f"{label}_release_observed", released is True, {"released": released})
                # Non-vacuity: the released response really produced (or, for the injected failure,
                # really reached) its intent before the unchanged-DOM claim is accepted.
                landed = False
                upstream_ok = False
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if kind == "failure":
                        upstream_ok = bool(fixture.gate.accepted) and \
                            str(fixture.gate.accepted.get("run_id") or "") != ""
                    current = runs_for(hp, fixture.workspaces["A"], held.experiment.id)
                    if len(current) > hruns_before:
                        landed = True
                        if kind == "success" or upstream_ok:
                            break
                    time.sleep(0.5)
                receipt.check(f"{label}_release_produced_the_intent",
                              landed and (upstream_ok if kind == "failure" else True),
                              {"landed": landed, "upstream_202": upstream_ok})
                hp.wait_for_timeout(1500)
                snapshot_after = dom_snapshot(hp)
                for field in ("selected_run", "draft", "notice", "error"):
                    receipt.check(f"{label}_target_{field}_unchanged",
                                  landed and snapshot_after[field] == snapshot_before[field],
                                  {"before": snapshot_before[field], "after": snapshot_after[field],
                                   "landed": landed})
                settlement_text = request_row(hp, held.request_id).inner_text() \
                    if return_to_a else hp.locator("body").inner_text()
                if return_to_a:
                    # The settlement is filed under the scope that produced it, so returning to A
                    # must show it on A's own row -- and nowhere else.
                    receipt.check(f"{label}_settlement_filed_under_its_own_scope",
                                  ("QA injected transport failure" in settlement_text)
                                  if kind == "failure" else
                                  ("One local run accepted" in settlement_text),
                                  settlement_text[-260:])
                else:
                    receipt.check(f"{label}_settlement_not_painted_into_the_target",
                                  "One local run accepted" not in settlement_text
                                  and "QA injected transport failure" not in settlement_text,
                                  settlement_text[-200:])
                hp.close()

            # ---- the ask key scope, held while the real POST is in flight ---------------
            # The native agent profile is off in this fixture, so every ask resolves to
            # WAITING_USER on the real route and no agent CLI is anywhere in the path.
            set_actor(browser, COORDINATOR)
            ap = browser.page(width=1366, height=768)
            console.attach(ap, "ask_key")
            open_workspace(ap, fixture.base, fixture.workspaces["A"])
            settle(ap)
            open_requests(ap)
            ask_text = f"QA ask key scope {int(time.time())}"
            ap.fill("#ask", ask_text)
            ap.select_option("select[aria-label='Task type']", "TRAINING")
            ask_before = len(ask_posts(fixture, fixture.workspaces["A"]))
            fixture.hold_ask.arm()
            ap.locator(".ask-form button").first.click()
            ask_started = fixture.hold_ask.wait_started(15)
            receipt.check("ask_hold_request_reached_server", ask_started)
            if not ask_started:
                fixture.hold_ask.release.set()
                fixture.hold_ask.wait_released(20)
            first_body = fixture.tap.last("/requests") or {}
            first_key = str(first_body.get("idempotency_key") or "")
            receipt.check("ask_hold_body_captured",
                          isinstance(first_body.get("body"), dict)
                          and first_body["body"].get("text") == ask_text,
                          {"body": first_body.get("body"), "key": first_key})
            receipt.check("ask_hold_key_is_minted_by_the_control", first_key.startswith("proposal:")
                          or bool(re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", first_key or "")),
                          {"key": first_key})
            # While that POST is held: type the IDENTICAL text into the fresh workspace B. A held
            # response for A must not clear it.
            select_workspace(ap, fixture.workspaces["B"])
            open_requests(ap)
            ap.fill("#ask", ask_text)
            b_requests_before = len(request_records(ap, fixture.workspaces["B"]))
            fixture.hold_ask.release.set()
            ask_released = fixture.hold_ask.wait_released(20)
            receipt.check("ask_hold_release_observed", ask_released is True, {"released": ask_released})
            ap.wait_for_timeout(2500)
            b_draft = ap.evaluate("() => document.querySelector('#ask')?.value ?? null")
            receipt.equal("ask_hold_identical_B_draft_survives", b_draft, ask_text)
            receipt.equal("ask_hold_no_A_row_in_B",
                          len(request_records(ap, fixture.workspaces["B"])), b_requests_before)
            b_text = ap.locator("body").inner_text()
            receipt.check("ask_hold_A_row_text_absent_in_B", ask_text not in b_text)
            # Back in A the unchanged body must reuse the very same key, and the server must replay
            # its own request instead of creating a second one.
            select_workspace(ap, fixture.workspaces["A"])
            open_requests(ap)
            ap.fill("#ask", ask_text)
            a_requests_before = len(request_records(ap, fixture.workspaces["A"]))
            ap.locator(".ask-form button").first.click()
            ap.wait_for_timeout(2500)
            replay_body = fixture.tap.last("/requests") or {}
            replay_key = str(replay_body.get("idempotency_key") or "")
            receipt.equal("ask_unchanged_retry_reuses_the_same_key", replay_key, first_key)
            receipt.equal("ask_unchanged_retry_created_no_second_request",
                          len(request_records(ap, fixture.workspaces["A"])), a_requests_before)
            a_text = ap.locator("body").inner_text()
            receipt.check("ask_replay_resolved_to_waiting_user", "WAITING_USER" in a_text)
            # A changed body is a different intent and must mint a different key.
            ap.select_option("select[aria-label='Task type']", "EDA")
            ap.fill("#ask", ask_text)
            ap.locator(".ask-form button").first.click()
            ap.wait_for_timeout(2500)
            changed_body = fixture.tap.last("/requests") or {}
            changed_key = str(changed_body.get("idempotency_key") or "")
            receipt.check("ask_changed_task_mints_a_new_key",
                          bool(changed_key) and changed_key != first_key,
                          {"first": first_key, "changed": changed_key})
            receipt.equal("ask_changed_task_is_a_new_intent",
                          len(request_records(ap, fixture.workspaces["A"])), a_requests_before + 1)
            receipt.equal("ask_submit_posts_exactly_one",
                          len(ask_posts(fixture, fixture.workspaces["A"])) - ask_before, 3)
            # A second submit is held open to read the page's own in-flight report, and to prove the
            # busy state is released by the call that owns it.
            busy_text = f"QA ask busy state {int(time.time())}"
            ap.fill("#ask", busy_text)
            posts_before_busy = len(ask_posts(fixture, fixture.workspaces["A"]))
            fixture.hold_ask.arm()
            ap.locator(".ask-form button").first.click()
            busy_started = fixture.hold_ask.wait_started(15)
            receipt.check("ask_busy_hold_reached_server", busy_started)
            if busy_started:
                receipt.check("ask_submit_reports_its_own_in_flight_state",
                              not offered(ap.locator("header.topbar button", has_text="Refresh"))
                              and not offered(ap.locator(".ask-form button")))
            fixture.hold_ask.release.set()
            busy_released = fixture.hold_ask.wait_released(20)
            receipt.check("ask_busy_hold_released", busy_released is True)
            ap.wait_for_timeout(2500)
            # The successful submit clears the draft, which disables the button on its own. Typing
            # again proves the *busy* flag was released by the call that owned it, rather than
            # proving only that the field is empty.
            ap.fill("#ask", "QA ask busy released probe")
            ap.wait_for_timeout(300)
            receipt.check("ask_busy_state_released_after_settlement",
                          offered(ap.locator(".ask-form button"))
                          and offered(ap.locator("header.topbar button", has_text="Refresh")))
            receipt.equal("ask_busy_submit_adds_no_extra_post",
                          len(ask_posts(fixture, fixture.workspaces["A"])) - posts_before_busy, 1)
            # A same-actor refresh must not invalidate a settled intent or drop local state.
            samples_before = len(request_records(ap, fixture.workspaces["A"]))
            survivor = f"QA ask draft survives a same-actor refresh {int(time.time())}"
            ap.fill("#ask", survivor)
            me_before = len([row for row in browser.request_log
                             if row["url"].endswith("/v1/me")])
            ap.locator("header.topbar button", has_text="Refresh").first.click()
            ap.wait_for_timeout(2500)
            me_after = len([row for row in browser.request_log if row["url"].endswith("/v1/me")])
            receipt.check("ask_refresh_same_actor_reads_again", me_after > me_before,
                          {"me_before": me_before, "me_after": me_after})
            receipt.equal("ask_refresh_posts_nothing",
                          len(ask_posts(fixture, fixture.workspaces["A"])) - posts_before_busy, 1)
            receipt.equal("ask_refresh_keeps_the_request_count",
                          len(request_records(ap, fixture.workspaces["A"])), samples_before)
            receipt.equal("ask_refresh_keeps_the_draft",
                          ap.evaluate("() => document.querySelector('#ask')?.value ?? null"),
                          survivor)
            receipt.check("ask_refresh_kept_the_workspace_capabilities",
                          ap.evaluate("""() => {
                              const s = document.querySelector('select[aria-label="Run provider"]');
                              return !!s && !s.disabled && s.value === 'local';
                          }"""))
            ap.close()

            # ---- a same-actor refresh during an in-flight approval ----------------------
            # The refresh re-reads the identity while the approval POST is provably held. The
            # identity is unchanged, so the scope generation must not move: the response still
            # belongs to the scope on screen and has to render there. The acceptance settlement
            # can only come from that response, so its presence is the proof it was not dropped.
            refreshed = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            fp = browser.page(width=1366, height=768)
            console.attach(fp, "refresh_inflight")
            open_workspace(fp, fixture.base, fixture.workspaces["A"])
            settle(fp)
            frow = request_row(fp, refreshed.request_id)
            f_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            fbutton = frow.locator("button", has_text="Approve & run locally")
            f_ready = offered(fbutton)
            receipt.check("refresh_inflight_owner_can_approve", f_ready, frow.inner_text()[:300])
            me_before = len([row for row in browser.request_log if row["url"].endswith("/v1/me")])
            fixture.hold.arm()
            if f_ready:
                fbutton.first.click()
            f_started = fixture.hold.wait_started(15)
            receipt.check("refresh_inflight_request_reached_server", f_started)
            if f_started:
                toolbar = fp.locator("header.topbar button", has_text="Refresh").first
                receipt.check("refresh_inflight_toolbar_is_available", offered(toolbar))
                toolbar.click()
                fp.wait_for_timeout(2500)
                me_after = len([row for row in browser.request_log
                                if row["url"].endswith("/v1/me")])
                receipt.check("refresh_inflight_re_read_the_identity", me_after > me_before,
                              {"me_before": me_before, "me_after": me_after})
                receipt.check("refresh_inflight_kept_the_workspace",
                              fp.evaluate("() => (document.querySelector('select#workspace')||{}).value")
                              == fixture.workspaces["A"])
            fixture.hold.release.set()
            f_released = fixture.hold.wait_released(20)
            receipt.check("refresh_inflight_hold_released", f_released is True)
            fp.wait_for_timeout(2500)
            f_posts = approval_posts(fixture, fixture.workspaces["A"])[f_before:]
            receipt.equal("refresh_inflight_one_post", len(f_posts), 1)
            f_key = str(f_posts[0].get("idempotency_key_in") or "") if f_posts else ""
            fruns = runs_for(fp, fixture.workspaces["A"], refreshed.experiment.id)
            receipt.equal("refresh_inflight_one_run", len(fruns), 1)
            f_key_rows = fixture.rows(fixture.workspaces["A"],
                                      "SELECT COUNT(*) AS n FROM runs WHERE request_key=?",
                                      (f_key,))
            receipt.equal("refresh_inflight_run_carries_the_posted_key",
                          f_key_rows[0]["n"] if f_key_rows else -1, 1)
            f_text = frow.inner_text()
            receipt.check("refresh_inflight_response_still_rendered",
                          "View run" in f_text and "One local run accepted" in f_text,
                          f_text[-300:])
            ftokens = [row for row in all_runs(fp, fixture.workspaces["A"])
                       if row.get("experiment_id") == refreshed.experiment.id]
            receipt.equal("refresh_inflight_no_second_intent", len(ftokens), 1)
            fp.close()

            # ---- the approval store fails closed ----------------------------------------
            # Each case gets its own page and its own fresh proposal, so no case can pass because an
            # earlier one left a usable record behind.
            def storage_page(name: str, *, fault: str = "none"):
                sp = browser.page(width=1366, height=768)
                console.attach(sp, name)
                if fault == "get":
                    fault_storage(sp, get=True)
                elif fault == "set":
                    # Every write throws, including the pre-POST one that makes the launch
                    # idempotent, so the control must refuse instead of posting.
                    fault_storage(sp, set_after=0)
                elif fault == "set_after_first":
                    fault_storage(sp, set_after=1)
                sp.goto(fixture.base, wait_until="networkidle", timeout=45000)
                sp.wait_for_timeout(600)
                sp.locator("select").first.select_option(fixture.workspaces["A"])
                sp.wait_for_timeout(1200)
                settle(sp)
                return sp

            def refused_launch(sp, prop):
                """Click the control once on an unusable store and report what the page did."""
                row = request_row(sp, prop.request_id)
                before_posts = len(approval_posts(fixture, fixture.workspaces["A"]))
                runs_before = len(runs_for(sp, fixture.workspaces["A"], prop.experiment.id))
                button = row.locator("button", has_text="Approve & run locally")
                if button.count():
                    button.first.click()
                    sp.wait_for_timeout(1500)
                return {"row": row, "before_posts": before_posts, "runs_before": runs_before,
                        "button_present": bool(button.count())}

            for name, fault in (("storage_read_throws_fails_closed", "get"),
                                ("storage_write_throws_fails_closed", "set")):
                prop = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
                sp = storage_page(name, fault=fault)
                seen = refused_launch(sp, prop)
                page_text = sp.locator("body").inner_text()
                receipt.equal(f"{name}_posts_nothing",
                              len(approval_posts(fixture, fixture.workspaces["A"]))
                              - seen["before_posts"], 0)
                receipt.equal(f"{name}_created_no_run",
                              len(runs_for(sp, fixture.workspaces["A"], prop.experiment.id)),
                              seen["runs_before"])
                receipt.check(f"{name}_explains_the_refusal",
                              "the launch was not sent" in page_text
                              and "store the approval key" in page_text, page_text[-240:])
                receipt.check(f"{name}_never_advises_clearing_the_store",
                              not clearing_advice(page_text), page_text[-240:])
                sp.close()

            for name, version, miskeyed in (("storage_corrupt_version_fails_closed", 99, False),
                                            ("storage_miskeyed_record_fails_closed", 1, True)):
                prop = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
                sp = storage_page(name)
                raw_before = raw_store(sp)
                if version != 1:
                    seed_store(sp, version=version)
                else:
                    seed_store(sp, records={"not-this-scope": {
                        "workspaceId": fixture.workspaces["A"], "requestId": prop.request_id,
                        "actorId": fixture.actor(COORDINATOR), "proposalIdentity": "x",
                        "bodyHash": "y", "key": "proposal:miskeyed"}})
                seen = refused_launch(sp, prop)
                page_text = sp.locator("body").inner_text()
                receipt.equal(f"{name}_posts_nothing",
                              len(approval_posts(fixture, fixture.workspaces["A"]))
                              - seen["before_posts"], 0)
                receipt.equal(f"{name}_created_no_run",
                              len(runs_for(sp, fixture.workspaces["A"], prop.experiment.id)),
                              seen["runs_before"])
                receipt.check(f"{name}_explains_the_refusal",
                              "the launch was not sent" in page_text
                              and "store the approval key" in page_text, page_text[-240:])
                receipt.check(f"{name}_never_advises_clearing_the_store",
                              not clearing_advice(page_text), page_text[-240:])
                restore_store(sp, raw_before)
                sp.close()

            # Control: a stored record whose pins still match must be reused verbatim. This proves
            # the record the page reads is really keyed to this proposal and this approval body, so
            # the mismatch cases below fail for the reason they claim instead of for a wrong digest.
            reused = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            rp = browser.page(width=1366, height=768)
            console.attach(rp, "storage_matching_record")
            open_workspace(rp, fixture.base, fixture.workspaces["A"])
            settle(rp)
            raw_before = raw_store(rp)
            record = next(row for row in request_records(rp, fixture.workspaces["A"])
                          if row["id"] == reused.request_id)
            seeded_key = "proposal:qa-seeded-matching-key"
            seeded_diff = record.get("diff_sha256") or (record.get("report") or {}).get(
                "diff_sha256") or ""
            seed_store(rp, records={store_record_id(fixture.workspaces["A"], reused.request_id,
                                                    fixture.actor(COORDINATOR)): {
                "workspaceId": fixture.workspaces["A"], "requestId": reused.request_id,
                "actorId": fixture.actor(COORDINATOR),
                "proposalIdentity": proposal_identity(record["task_kind"],
                                                      record.get("baseline_id") or "",
                                                      seeded_diff,
                                                      record.get("metrics_allowed") is True),
                "bodyHash": approval_body_hash(), "key": seeded_key}})
            rp.reload(wait_until="networkidle")
            rp.wait_for_timeout(2000)
            rrow = request_row(rp, reused.request_id)
            r_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            rbutton = rrow.locator("button", has_text="Approve & run locally")
            r_ready = offered(rbutton)
            receipt.check("storage_matching_record_owner_can_approve", r_ready,
                          rrow.inner_text()[:300])
            if r_ready:
                rbutton.first.click()
                rp.wait_for_timeout(2500)
            r_posts = approval_posts(fixture, fixture.workspaces["A"])[r_before:]
            receipt.equal("storage_matching_record_posts_once", len(r_posts), 1)
            receipt.equal("storage_matching_record_reuses_the_stored_key",
                          r_posts[0].get("idempotency_key_in") if r_posts else None, seeded_key)
            receipt.equal("storage_matching_record_created_one_run",
                          len(runs_for(rp, fixture.workspaces["A"], reused.experiment.id)), 1)
            restore_store(rp, raw_before)
            rp.close()

            # A stored record whose pins differ from the proposal on screen must fail closed and
            # keep the stored key: replacing it could launch the same proposal under two keys.
            mismatch = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            mp = browser.page(width=1366, height=768)
            console.attach(mp, "storage_mismatched_pins")
            open_workspace(mp, fixture.base, fixture.workspaces["A"])
            settle(mp)
            raw_before = raw_store(mp)
            stored_key = "proposal:qa-mismatched-pins"
            seed_store(mp, records={store_record_id(fixture.workspaces["A"], mismatch.request_id,
                                                    fixture.actor(COORDINATOR)): {
                "workspaceId": fixture.workspaces["A"], "requestId": mismatch.request_id,
                "actorId": fixture.actor(COORDINATOR),
                "proposalIdentity": "TRAINING|other-baseline|" + "f" * 64 + "|true",
                "bodyHash": approval_body_hash(), "key": stored_key}})
            mrow = request_row(mp, mismatch.request_id)
            m_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            m_runs = len(runs_for(mp, fixture.workspaces["A"], mismatch.experiment.id))
            mbutton = mrow.locator("button", has_text="Approve & run locally")
            if mbutton.count():
                mbutton.first.click()
                mp.wait_for_timeout(1500)
            m_text = mp.locator("body").inner_text()
            receipt.equal("storage_mismatched_pins_posts_nothing",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - m_before, 0)
            receipt.equal("storage_mismatched_pins_created_no_run",
                          len(runs_for(mp, fixture.workspaces["A"], mismatch.experiment.id)), m_runs)
            receipt.check("storage_mismatched_pins_keeps_the_stored_key",
                          stored_key in (raw_store(mp) or ""), {"store": (raw_store(mp) or "")[:200]})
            receipt.check("storage_mismatched_pins_names_the_conflict",
                          "does not match the approval already stored" in m_text,
                          m_text[-300:])
            receipt.check("storage_mismatched_pins_guides_history_not_clearing",
                          "run history" in m_text.lower() and not clearing_advice(m_text),
                          m_text[-300:])
            restore_store(mp, raw_before)
            mp.close()

            # An accepted run whose local key was lost must still be adopted from the server's own
            # frozen execution spec -- with no new POST and the very same run id.
            lost = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            lp = browser.page(width=1366, height=768)
            console.attach(lp, "storage_lost_key")
            open_workspace(lp, fixture.base, fixture.workspaces["A"])
            settle(lp)
            lrow = request_row(lp, lost.request_id)
            lbutton = lrow.locator("button", has_text="Approve & run locally")
            l_ready = offered(lbutton)
            receipt.check("storage_lost_key_owner_can_approve", l_ready, lrow.inner_text()[:300])
            if l_ready:
                lbutton.first.click()
                lp.wait_for_timeout(2500)
            lost_runs = runs_for(lp, fixture.workspaces["A"], lost.experiment.id)
            receipt.equal("storage_lost_key_approval_created_one_run", len(lost_runs), 1)
            lost_run_id = lost_runs[0]["id"] if lost_runs else ""
            raw_before = raw_store(lp)
            seed_store(lp, records={})
            lp.reload(wait_until="networkidle")
            lp.wait_for_timeout(2000)
            lrow2 = request_row(lp, lost.request_id)
            l_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            l_text = lrow2.inner_text()
            receipt.check("storage_lost_key_reconciles_the_own_run",
                          lost_run_id[:12] in l_text and "View run" in l_text, l_text[-300:])
            receipt.equal("storage_lost_key_posts_nothing",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - l_before, 0)
            # The reconciliation must not adopt a foreign or manual run: a proposal with no run of
            # its own keeps offering the approval action.
            receipt.check("storage_lost_key_does_not_adopt_an_unrelated_run",
                          request_row(lp, mismatch.request_id)
                          .locator("button", has_text="Approve & run locally").count() == 1)
            restore_store(lp, raw_before)
            lp.close()

            # The accepted record cannot be re-stored after the 202: that is a warning, not a
            # failure, and it must not re-run or re-post anything.
            after = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
            wp = browser.page(width=1366, height=768)
            console.attach(wp, "storage_write_after_202")
            fault_storage(wp, set_after=1)
            wp.goto(fixture.base, wait_until="networkidle", timeout=45000)
            wp.wait_for_timeout(600)
            wp.locator("select").first.select_option(fixture.workspaces["A"])
            wp.wait_for_timeout(1200)
            settle(wp)
            wrow = request_row(wp, after.request_id)
            w_before = len(approval_posts(fixture, fixture.workspaces["A"]))
            wbutton = wrow.locator("button", has_text="Approve & run locally")
            w_ready = offered(wbutton)
            receipt.check("storage_write_after_202_owner_can_approve", w_ready,
                          wrow.inner_text()[:300])
            if w_ready:
                wbutton.first.click()
                wp.wait_for_timeout(2500)
            receipt.equal("storage_write_after_202_one_post",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - w_before, 1)
            w_runs = runs_for(wp, fixture.workspaces["A"], after.experiment.id)
            receipt.equal("storage_write_after_202_one_run", len(w_runs), 1)
            w_run_id = w_runs[0]["id"] if w_runs else ""
            w_text = wrow.inner_text()
            receipt.check("storage_write_after_202_stays_accepted",
                          "View run" in w_text and w_run_id[:12] in w_text, w_text[-300:])
            receipt.check("storage_write_after_202_warns_instead_of_failing",
                          "could not re-store" in w_text and "failed" not in w_text.lower(),
                          w_text[-300:])
            wp.wait_for_timeout(2000)
            receipt.equal("storage_write_after_202_no_rerun",
                          len(runs_for(wp, fixture.workspaces["A"], after.experiment.id)), 1)
            wp.reload(wait_until="networkidle")
            wp.wait_for_timeout(2000)
            wrow2 = request_row(wp, after.request_id)
            w_after_reload = len(approval_posts(fixture, fixture.workspaces["A"]))
            receipt.check("storage_write_after_202_same_uuid_after_reload",
                          w_run_id[:12] in wrow2.inner_text(), wrow2.inner_text()[-300:])
            receipt.equal("storage_write_after_202_reload_posts_nothing",
                          len(approval_posts(fixture, fixture.workspaces["A"])) - w_after_reload, 0)
            wp.close()

            # ---- re-selecting the same workspace preserves local state -------------------
            set_actor(browser, COORDINATOR)
            same = browser.page(width=1366, height=768)
            console.attach(same, "same_workspace")
            open_workspace(same, fixture.base, fixture.workspaces["A"])
            settle(same)
            open_requests(same)
            caps_js = """() => {
                const s = document.querySelector('select[aria-label="Run provider"]');
                return {present: !!s, disabled: s ? s.disabled : null, value: s ? s.value : null,
                        approve_enabled: !!document.querySelector('.proposal-action button.primary:not([disabled])')};
            }"""
            caps_before = same.evaluate(caps_js)
            same.fill("#ask", "QA same-workspace draft")
            select_workspace(same, fixture.workspaces["A"])
            same.wait_for_timeout(800)
            caps_after = same.evaluate(caps_js)
            receipt.check("same_workspace_selection_keeps_capabilities",
                          caps_after == caps_before and caps_after["approve_enabled"] is True
                          and caps_after["disabled"] is False,
                          {"before": caps_before, "after": caps_after})
            receipt.equal("same_workspace_selection_keeps_the_ask_draft",
                          same.evaluate("() => document.querySelector('#ask')?.value ?? null"),
                          "QA same-workspace draft")
            same.locator("nav.resource-tabs button", has_text="Baseline").first.click()
            same.wait_for_timeout(500)
            resource_editor = same.locator(".resource-editor textarea").first
            edited = (resource_editor.input_value() or "").rstrip() + "\n"
            resource_editor.fill(edited)
            same.wait_for_timeout(300)
            # Switching to a resource tab legitimately replaces the run controls, so the comparison
            # baseline for the checks below is re-read on this same view: a cross-view comparison
            # would compare a select that is not rendered here at all.
            caps_view = same.evaluate(caps_js)
            select_workspace(same, fixture.workspaces["A"])
            same.wait_for_timeout(800)
            receipt.equal("same_workspace_selection_keeps_the_resource_draft",
                          same.locator(".resource-editor textarea").first.input_value(), edited)
            receipt.check("same_workspace_selection_keeps_the_resource_dirty",
                          offered(same.locator("button", has_text="Save baseline")))
            receipt.check("same_workspace_selection_kept_capabilities_after_the_draft",
                          same.evaluate(caps_js) == caps_view,
                          {"view": caps_view, "after": same.evaluate(caps_js)})
            same.locator("header.topbar button", has_text="Refresh").first.click()
            same.wait_for_timeout(2500)
            receipt.check("explicit_refresh_reloads_the_scope",
                          "Synced" in same.locator(".refresh-time").inner_text(),
                          same.locator(".refresh-time").inner_text())
            receipt.equal("explicit_refresh_keeps_the_resource_draft",
                          same.locator(".resource-editor textarea").first.input_value(), edited)
            receipt.check("explicit_refresh_keeps_capabilities",
                          same.evaluate(caps_js) == caps_view,
                          {"view": caps_view, "after": same.evaluate(caps_js)})
            same.locator("nav.resource-tabs button", has_text="Overview").first.click()
            same.wait_for_timeout(500)
            open_requests(same)
            receipt.equal("explicit_refresh_keeps_the_ask_draft",
                          same.evaluate("() => document.querySelector('#ask')?.value ?? null"),
                          "QA same-workspace draft")
            # Returning to the run view must bring its controls back unchanged: that is the part of
            # the capability claim the resource view cannot show.
            receipt.check("run_controls_return_unchanged_after_the_tab_round_trip",
                          same.evaluate(caps_js) == caps_before,
                          {"overview": caps_before, "returned": same.evaluate(caps_js)})

            # ---- desktop widths ---------------------------------------------------------
            for width, height in ((1366, 768), (1440, 900)):
                wp2 = browser.page(width=width, height=height)
                console.attach(wp2, f"width{width}")
                open_workspace(wp2, fixture.base, fixture.workspaces["A"])
                settle(wp2)
                open_requests(wp2)
                shot = browser.shot(wp2, f"proposal-run-ui-{width}.png", width=width, height=height)
                overflow = wp2.evaluate(
                    """() => {
                         const vw = document.documentElement.clientWidth;
                         const bad = [];
                         for (const el of document.querySelectorAll("*")) {
                           const r = el.getBoundingClientRect();
                           if (r.width === 0 && r.height === 0) continue;
                           if (r.right > vw + 1 || r.left < -1) {
                             bad.push({tag: el.tagName,
                                       cls: String(el.className || "").slice(0, 70),
                                       left: Math.round(r.left), right: Math.round(r.right),
                                       width: Math.round(r.width)});
                           }
                         }
                         return {viewport: vw, scrollWidth: document.documentElement.scrollWidth,
                                 count: bad.length, worst: bad.slice(0, 6)};
                       }""")
                receipt.check(f"{width}_no_horizontal_overflow", overflow["scrollWidth"] <= overflow["viewport"],
                              {"shot": shot, "overflow": overflow})
                receipt.check(f"{width}_screenshot_written",
                              (args.shots / f"proposal-run-ui-{width}.png").is_file())
                # A viewport screenshot cuts every proposal row below the fold, so the approval
                # control and the result inspector are captured as their own visible elements.
                # The action shot is taken on a row that still offers the approval itself (an
                # already approved row can only offer its run), and the shot must contain the
                # control's own label so the file cannot be evidence of something else.
                open_requests(wp2)
                wp2.wait_for_timeout(400)
                action = request_row(wp2, mismatch.request_id).locator(".proposal-action")
                if action.count():
                    action_shot = scroll_and_shot(
                        wp2, args.shots / f"proposal-run-ui-{width}-action.png", action.first)
                    receipt.check(f"{width}_action_shot_shows_visible_control",
                                  action_shot["written"] and action_shot["visible"]
                                  and action_shot["in_viewport"], action_shot)
                    receipt.check(f"{width}_action_shot_shows_the_approval_control",
                                  "Approve & run locally" in action.first.inner_text(),
                                  action.first.inner_text()[:200])
                # The measured result inspector is captured for the run that was really executed,
                # with its metric on screen.
                if run_id:
                    wp2.locator(f".run-row:has-text('{run_id[:16]}')").first.click()
                    wp2.wait_for_timeout(700)
                    inspector = wp2.locator(".inspector").first
                    if inspector.count():
                        inspector_shot = scroll_and_shot(
                            wp2, args.shots / f"proposal-run-ui-{width}-inspector.png", inspector)
                        receipt.check(f"{width}_inspector_shot_is_a_visible_measured_result",
                                      inspector_shot["written"] and inspector_shot["visible"],
                                      inspector_shot)
                        receipt.check(f"{width}_inspector_shot_shows_the_measured_metric",
                                      "mse" in inspector.inner_text().lower(),
                                      inspector.inner_text()[:200])
                wp2.close()

            # Failures this test provokes on purpose are classified by their exact route and status,
            # so an unexpected API or JS error cannot hide behind a blanket ignore of every
            # 403/503: every captured console failure must match an expectation that the test that
            # provoked it registered, and every registered expectation must be observed exactly as
            # often as it was provoked.
            report = console.match_report()
            registered = {(item["path"], item["status"]) for item in console.expected}
            buckets: dict[str, int] = {}
            unexpected: list[str] = []
            for (path, status), count in console.observed().items():
                kind = f"expected_{status}" if (path, status) in registered else "unexpected"
                buckets[kind] = buckets.get(kind, 0) + count
                if kind == "unexpected":
                    unexpected.append(f"{path} {status} x{count}")
            receipt.check("console_errors_classified", not unexpected,
                          {"buckets": buckets, "unexpected": unexpected[:4],
                           "registered": report["expected"]})
            receipt.check("expected_403s_were_actually_provoked",
                          buckets.get("expected_403", 0) >= 1, buckets)
            receipt.check("console_failures_match_registered_routes", not report["unmatched"],
                          report)
            receipt.check("console_registered_failure_counts_exact",
                          not report["count_mismatch"], report)
            aborts_ok, real_failures = console.abort_only()
            receipt.check("no_unexpected_page_errors", not console.page_errors,
                          console.page_errors[:3])
            receipt.check("no_unexpected_network_failures", aborts_ok, real_failures)
            receipt.check("console_tap_saw_the_same_failures_as_the_receipt",
                          len(console.console) == len(browser.console_errors),
                          {"tap": len(console.console), "receipt": len(browser.console_errors)})
            loopback = ("http://127.0.0.1:", "http://localhost:", "about:", "data:", "blob:")
            off_host = sorted({row["url"].split("/")[2] for row in browser.request_log
                               if "//" in row["url"]
                               and not row["url"].startswith(loopback)})
            receipt.check("no_off_loopback_request_hosts", not off_host, off_host[:5])
            receipt.note(json.dumps({"request_log_rows": len(browser.request_log),
                                     "correlation": browser.correlation,
                                     "browser": browser.receipt}, ensure_ascii=False))
            receipt.check("no_external_hosts", not browser.external_hosts(), browser.external_hosts()[:3])

        # The durable per-workspace counts behind the launch-intent claims, read back read-only.
        durable = {}
        for key, workspace_id in fixture.workspaces.items():
            durable[key] = {
                "runs": fixture.rows(workspace_id, "SELECT COUNT(*) AS n FROM runs")[0]["n"],
                "request_keys": fixture.rows(
                    workspace_id,
                    "SELECT COUNT(DISTINCT request_key) AS n FROM runs WHERE request_key IS NOT NULL"
                )[0]["n"],
                "requests": fixture.rows(workspace_id, "SELECT COUNT(*) AS n FROM requests")[0]["n"],
                "submit_jobs": fixture.rows(
                    workspace_id, "SELECT COUNT(*) AS n FROM jobs WHERE kind='run.submit'")[0]["n"],
                "queued_events": fixture.rows(
                    workspace_id,
                    "SELECT COUNT(*) AS n FROM events WHERE event_type='run.queued'")[0]["n"],
            }
        receipt.note(json.dumps({"durable_counts": durable,
                                 "asks": len(fixture.tap.bodies),
                                 "holds_run": fixture.hold.holds,
                                 "holds_ask": fixture.hold_ask.holds}, ensure_ascii=False))
        receipt.note(json.dumps({"workspaces": fixture.workspaces,
                                 "training_request": training.request_id,
                                 "processing_request": processing.request_id,
                                 "elapsed_seconds": round(time.monotonic() - budget_started, 1)}))
        problems = server_log_problems(fixture.log)
        receipt.check("server_log_clean", not problems, problems[:3])
    except QAError as exc:
        receipt.check(f"qa_{exc.category}", False, exc.receipt)
    except Exception as exc:  # noqa: BLE001
        # An attempt must always leave a receipt behind, even when it stops on an unexpected
        # error: a missing receipt is indistinguishable from a run that never happened.
        import traceback
        receipt.check("unexpected_error", False, {"error": f"{type(exc).__name__}: {str(exc)[:400]}",
                                                  "traceback": traceback.format_exc()[-1200:]})
    finally:
        if fixture is not None:
            fixture.close(receipt)
        if browser is not None and not getattr(browser, "exited", False):
            with contextlib.suppress(Exception):
                browser.__exit__(None, None, None)
        # Retain the private fixture data instead of erasing it: the per-workspace SQLite files and
        # audit events are the primary durable evidence for what the fixture actually did, and a
        # deleted directory cannot be re-inspected. Snapshot it, then prove it is intact read-only.
        #
        # copytree copies what it can and then raises with the per-file failures, so a transient
        # sharing violation on a freshly written file must not be allowed to turn into a silently
        # incomplete evidence directory: the copy is retried once and the result is checked against
        # the number of files the source had before the copy started.
        #
        # Compiled caches are excluded from the claim: the product prunes the staged
        # ``__pycache__`` trees of a run while teardown runs, so a race with that prune says nothing
        # about whether the evidence was retained. Every pruned cache file is still reported.
        def retainable(path: Path) -> bool:
            return path.is_file() and "__pycache__" not in path.parts

        keep = Path(args.shots) / "fixture-data"
        source_files = sum(1 for path in Path(tmp).rglob("*") if retainable(path))
        copied_files, copy_errors = 0, ["retention_never_ran"]
        try:
            import shutil
            if keep.exists():
                shutil.rmtree(keep, ignore_errors=True)
            for attempt in (1, 2):
                copy_errors = []
                try:
                    shutil.copytree(tmp, keep, dirs_exist_ok=True)
                    break
                except shutil.Error as exc:
                    copy_errors = [f"{src}: {why}" for src, _dst, why in
                                   (exc.args[0] if exc.args else [])][:12]
                except Exception as exc:  # noqa: BLE001
                    copy_errors = [f"{type(exc).__name__}: {exc}"]
                if attempt == 1:
                    time.sleep(2)
        except Exception as exc:  # noqa: BLE001
            copy_errors = [f"{type(exc).__name__}: {exc}"]
        copied_files = sum(1 for path in keep.rglob("*") if retainable(path)) if keep.exists() else 0
        cache_skips = [item for item in copy_errors if "__pycache__" in item]
        real_errors = [item for item in copy_errors if "__pycache__" not in item]
        if cache_skips:
            receipt.note(json.dumps({"retention_cache_race": cache_skips[:4]}, ensure_ascii=False))
        receipt.check("fixture_data_retained",
                      copied_files >= source_files and not real_errors,
                      {"path": str(keep), "copied_files": copied_files,
                       "source_files": source_files, "errors": real_errors[:6],
                       "cache_files_skipped": len(cache_skips)})
        with contextlib.suppress(Exception):
            integrity = []
            for db in sorted((Path(args.shots) / "fixture-data").rglob("*.sqlite3")):
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                    tables = [r[0] for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                    counts = {}
                    for table in tables:
                        if table.startswith("sqlite_"):
                            continue
                        with contextlib.suppress(Exception):
                            counts[table] = con.execute(
                                f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                finally:
                    con.close()
                integrity.append({"db": db.name, "integrity_check": ok, "counts": counts})
            receipt.check("fixture_sqlite_integrity_ok",
                          bool(integrity) and all(i["integrity_check"] == "ok" for i in integrity),
                          integrity)

    elapsed = time.monotonic() - budget_started
    receipt.check("deadline_respected", elapsed < HEADLESS_BUDGET_SECONDS,
                  {"elapsed_seconds": round(elapsed, 1), "budget_seconds": HEADLESS_BUDGET_SECONDS})
    failures = receipt.failed
    data = receipt.as_dict()
    rows = data["checks"]
    out = args.shots / "proposal-run-ui-receipt.json"
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"scenario": receipt.scenario, "checks": len(rows),
                      "failed": len(failures), "receipt": str(out)}, indent=1))
    for row in failures:
        print(f"FAIL {row.get('name')}: {str(row.get('detail'))[:600]}")
    print(f"PROPOSAL RUN UI: {'PASS' if not failures else 'FAIL'} "
          f"({len(rows) - len(failures)}/{len(rows)})")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
