"""Desktop QA: request -> saved proposal -> owner-approved run -> visible measured result.

This drives the REAL built React bundle against a REAL in-process API over real per-workspace
SQLite files. The proposal under approval is produced by the same deterministic fixture agent
runtime the accepted proposal tests use, and the approved run is executed by the genuine local
CPU lane, so the terminal metrics are measured, not invented. Fixtures appear only here: no
production mock success is installed and no route response is fabricated for the UI.

Bounded throughout: one browser, an explicit deadline, a per-invocation receipt, and teardown
that always releases the server, the platform and the browser it started.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_platform.tests.desktop_qa_workspace_accounts import (
    ACCESS_LOG_CONFIG,
    Browser,
    QAError,
    Receipt,
    _EmptyInventory,
    _QaAsgi,
    _assert_no_process_kill_code,
    free_port,
    git_head,
    horizontal_overflow,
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
HEADLESS_BUDGET_SECONDS = 420

# The chromium build this machine actually has. The bundled Playwright expects a newer build
# than is installed, so the harness browser is pinned to the installed one. Test-only.
INSTALLED_CHROMIUM = Path(
    r"C:\Users\DELL\AppData\Local\ms-playwright"
    r"\chromium_headless_shell-1217\chrome-headless-shell-win64\chrome-headless-shell.exe")


class OwnedBrowser(Browser):
    """The shared harness browser, pinned to the installed chromium build."""

    def __enter__(self):
        if not INSTALLED_CHROMIUM.is_file():
            return super().__enter__()
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile), headless=True, color_scheme="dark",
            executable_path=str(INSTALLED_CHROMIUM))
        browser = self.context.browser
        self.receipt = {"user_data_dir": str(self.profile),
                        "version": getattr(browser, "version", None) or str(INSTALLED_CHROMIUM),
                        "context_handle": "playwright_owned"}
        return self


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

    def arm(self) -> None:
        self.started.clear()
        self.release.clear()
        self.released = None
        self.armed = True

    async def __call__(self, scope, receive, send):
        if (self.armed and scope["type"] == "http" and scope.get("method") == self.method
                and scope.get("path", "").endswith(self.suffix)):
            self.armed = False
            self.started.set()
            self.released = await asyncio.to_thread(self.release.wait, self.max_seconds)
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
        answer = {"status": captured["status"], "run_id": run_id,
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
        self.gate = _AcceptThenFail(_QaAsgi(create_app(platform=self.platform)))
        self.hold = _Hold(self.gate)
        self.bridge = _Bridge(self.hold, login=self.login,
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

    def proposal(self, key: str, *, task_kind: str, actor_login: str):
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
        request = service.submit(actor, f"Propose a bounded synthetic {task_kind} change",
                                 task_kind, "fixture-acp", runtime_kind="cli",
                                 budget={"max_minutes": 5, "max_repair_attempts": 0},
                                 autonomy="propose_only", baseline_id=experiment.id,
                                 idempotency_key=f"qa-{task_kind}-{uuid4().hex}")
        assert request["status"] == "PENDING", request
        done = service.run_fixture_or_authorized(request["id"])
        assert done["status"] == "SUCCEEDED", done
        return SimpleNamespace(workspace_id=workspace_id, experiment=experiment,
                               request_id=request["id"], runtime=runtime, task_kind=task_kind)

    def _dataset(self, digest: str) -> Path:
        raise AssertionError("unused")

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

    def runs_for(self, workspace_id: str, experiment_id: str) -> list[dict]:
        raise AssertionError("use runs_for(page, ...)")

    def pump(self, workspace_id: str, run_id: str) -> None:
        """Execute one queued run on the genuine local CPU lane.

        This is the same submission path the accepted proposal-run tests use; nothing about the
        execution is stubbed, only its timing is made deterministic.
        """
        from agent_platform.tests.test_proposal_training_runs import _run_queued
        _run_queued(self.platform, self.platform.workspace(workspace_id), run_id)

    def pending_runs(self, workspace_id: str) -> list[dict]:
        runtime = self.platform.workspace(workspace_id)
        return [job.payload for job in runtime.jobs.list(kind="run.submit")]

    def job_rows(self, workspace_id: str) -> list[dict]:
        import sqlite3
        path = Path(self.platform.workspace(workspace_id).workbench.session.path)
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT id,kind,state,payload FROM jobs ORDER BY rowid")]

    def close(self, receipt: Receipt) -> None:
        with contextlib.suppress(Exception):
            if self.thread is not None:
                self.server.should_exit = True
                self.thread.join(timeout=20)
                receipt.check("server_thread_stopped", not self.thread.is_alive())
                receipt.check("port_released", port_closed(self.port))
        with contextlib.suppress(Exception):
            self.platform.close()


# --------------------------------------------------------------------------- GUI helpers

def open_workspace(page, base: str, workspace_id: str) -> None:
    page.goto(base, wait_until="networkidle", timeout=45000)
    page.wait_for_timeout(600)
    page.locator("select").first.select_option(workspace_id)
    page.wait_for_timeout(1200)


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


def approval_key_probe(workspace_id: str, request_id: str) -> str:
    """Mirror the GUI's key shape.

    The endpoint (main.py:478) requires ``[A-Za-z0-9._:-]{1,160}`` in an ``Idempotency-Key``
    header of at most 160 characters, so the actor id is sanitised and only a short digest is
    appended. This mirrors ``approvalKeyFor`` in App.tsx.
    """
    safe = "".join(ch if (ch.isalnum() or ch in "._:-") else "-"
                   for ch in f"{workspace_id}:{request_id}:{COORDINATOR}")
    digest = hashlib.sha256(safe.encode()).hexdigest()[:8]
    return f"proposal:{workspace_id}:{request_id}:{safe.split(':')[-1]}:{digest}"[:160]


def set_actor(browser: Browser, login: str) -> None:
    """Select the fixture identity used by pages created after this call.

    The QA bridge maps ``X-QA-Actor`` onto one allowlisted fixture login and strips it before the
    production app runs, so a page can never name an arbitrary actor and production identity
    handling is untouched.
    """
    browser.context.set_extra_http_headers({ACTOR_HEADER: login})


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

    The page also sends deliberate probes (the gated-role 403 probe), so only requests carrying a
    key the control minted are counted as CTA launches. The bridge records the exact key it saw.
    """
    return [row for row in fixture.bridge.seen
            if row["method"] == "POST" and "/requests/" in (row["path"] or "")
            and (row["path"] or "").endswith("/run") and workspace_id in (row["path"] or "")
            and str(row.get("idempotency_key_in") or "").startswith("proposal:")]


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


def runs_for(page, workspace_id: str, experiment_id: str) -> list[dict]:
    answer = api_get(page, f"/v1/workspaces/{workspace_id}/runs?limit=500")
    if answer["status"] != 200 or not isinstance(answer["body"], list):
        raise QAError("runs_read_failed", {k: str(v)[:200] for k, v in answer.items()})
    return [row for row in answer["body"] if row.get("experiment_id") == experiment_id]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--shots", type=Path,
                        default=Path(tempfile.gettempdir()) / "proposal-run-ui-shots")
    args = parser.parse_args(argv)
    args.shots.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    receipt = Receipt("proposal-approved-run-ui")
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
            open_workspace(page, fixture.base, fixture.workspaces["A"])
            settle(page)
            who = prove_identity(page, fixture, fixture.workspaces["A"], COORDINATOR)
            receipt.check("owner_page_is_really_the_coordinator", who["match"], who)
            receipt.equal("owner_workspace_role", who["role"], "owner")
            row = request_row(page, training.request_id)
            button = row.locator("button", has_text="Approve & run locally")
            receipt.check("owner_sees_approve_action", button.count() == 1)
            receipt.check("owner_action_enabled", button.first.is_enabled()
                          if button.count() else False)
            receipt.check("owner_row_shows_pinned_baseline",
                          training.experiment.id[:12] in row.inner_text())
            receipt.check("owner_row_marks_static_validation_only",
                          "Static validation only" in row.inner_text())
            receipt.check("owner_row_distinguishes_prepared_from_run",
                          "nothing has run from it yet" in row.inner_text())

            before = len(approval_posts(fixture, fixture.workspaces["A"]))
            if button.first.is_enabled():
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
            open_workspace(p, fixture.base, fixture.workspaces["P"])
            settle(p)
            prow = request_row(p, processing.request_id)
            pbutton = prow.locator("button", has_text="Approve & run locally")
            processing_ready = bool(pbutton.count()) and pbutton.first.is_enabled()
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
            p.close()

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
            amb_button = row3.locator("button", has_text="Approve & run locally").first
            amb_ready = bool(row3.locator("button", has_text="Approve & run locally").count()) \
                and amb_button.is_enabled()
            receipt.check("ambiguous_owner_can_approve", amb_ready, row3.inner_text()[:400])
            fixture.gate.armed = 1
            if amb_ready:
                amb_button.click()
                page.wait_for_timeout(2500)
            receipt.check("ambiguous_failure_is_not_reported_as_success",
                          row3.locator("button", has_text="View run").count() == 0)
            body = page.locator("body").inner_text()
            receipt.check("ambiguous_failure_surfaces_an_error",
                          "QA injected transport failure" in body or "503" in body)
            after_ambiguous = len(runs_for(page, fixture.workspaces["A"], ambiguous.experiment.id))
            receipt.equal("ambiguous_failure_still_created_exactly_one_intent",
                          after_ambiguous, runs_before + 1)
            # retry the SAME scope: the key is a pure function of it, so no new intent
            if amb_ready and amb_button.is_enabled():
                amb_button.click()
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

            # ---- role gates are truthful, proven per page, and cause no POST ------------
            gated = ((MEMBER, "member", fixture.workspaces["A"], training.request_id, "member"),
                     (VIEWER, "viewer", fixture.workspaces["A"], training.request_id, "viewer"))
            for login, label, workspace_id, request_id, expect_role in gated:
                set_actor(browser, login)
                p = browser.page(width=1366, height=768)
                open_workspace(p, fixture.base, workspace_id)
                settle(p)
                who = prove_identity(p, fixture, workspace_id, login)
                receipt.check(f"{label}_page_is_really_{label}", who["match"], who)
                receipt.equal(f"{label}_workspace_role", who["role"], expect_role)
                r = request_row(p, request_id)
                before_r = len(approval_posts(fixture, workspace_id))
                button_r = r.locator("button", has_text="Approve & run locally")
                text = r.inner_text()
                receipt.check(f"{label}_action_present_but_disabled",
                              bool(button_r.count()) and not button_r.first.is_enabled(), text[:200])
                receipt.check(f"{label}_shows_truthful_reason",
                              "owner" in text.lower(), text[:200])
                # a real gated POST with a valid configured origin must be refused by the server
                runs_before_role = len(runs_for(p, workspace_id, training.experiment.id))
                answer = p.evaluate(
                    """async (path) => {
                         const r = await fetch(path, {method: "POST", redirect: "manual",
                             headers: {"Content-Type": "application/json",
                                       "Idempotency-Key": "qa-gated-role-probe"},
                             body: JSON.stringify({confirm: true})});
                         let body = null;
                         try { body = await r.json(); } catch (e) { body = null; }
                         return {status: r.status, body};
                       }""",
                    f"/v1/workspaces/{workspace_id}/requests/{request_id}/run")
                receipt.equal(f"{label}_api_denies_with_403", answer["status"], 403)
                receipt.check(f"{label}_denial_is_permission_not_origin",
                              isinstance(answer["body"], dict)
                              and answer["body"].get("category") == "PERMISSION_DENIED",
                              answer["body"])
                receipt.equal(f"{label}_api_denial_created_no_run",
                              len(runs_for(p, workspace_id, training.experiment.id)),
                              runs_before_role)
                receipt.equal(f"{label}_page_posted_nothing",
                              len(approval_posts(fixture, workspace_id)) - before_r, 0)
                p.close()
            receipt.check("gated_roles_created_no_run",
                          len(runs_for(page, fixture.workspaces["A"], training.experiment.id)) == 1)

            # ---- A -> B and A -> B -> A while a real approval is held in flight ----------
            set_actor(browser, COORDINATOR)
            for return_to_a in (False, True):
                held = fixture.proposal("A", task_kind="TRAINING", actor_login=COORDINATOR)
                p = browser.page(width=1366, height=768)
                open_workspace(p, fixture.base, fixture.workspaces["A"])
                settle(p)
                hruns_before = len(runs_for(p, fixture.workspaces["A"], held.experiment.id))
                hrow = request_row(p, held.request_id)
                fixture.hold.arm()
                hbutton = hrow.locator("button", has_text="Approve & run locally").first
                h_ready = bool(hrow.locator("button", has_text="Approve & run locally").count()) \
                    and hbutton.is_enabled()
                receipt.check(f"held_{return_to_a}_owner_can_approve", h_ready,
                              hrow.inner_text()[:400])
                if not h_ready:
                    p.close()
                    continue
                hbutton.click()
                # the request is provably in flight before the workspace changes
                hold_started = fixture.hold.started.wait(15)
                receipt.check(f"held_{return_to_a}_request_reached_server", hold_started)
                p.locator("select").first.select_option(fixture.workspaces["B"])
                p.wait_for_timeout(900)
                b_text = p.locator("body").inner_text()
                receipt.check(f"held_{return_to_a}_B_shows_no_A_rows",
                              held.request_id[:12] not in b_text)
                if return_to_a:
                    p.locator("select").first.select_option(fixture.workspaces["A"])
                    p.wait_for_timeout(900)
                fixture.hold.release.set()
                # the server thread assigns ``released`` when it resumes, so wait for that
                # observation instead of racing it
                waited = time.monotonic() + 20
                while fixture.hold.released is None and time.monotonic() < waited:
                    time.sleep(0.1)
                released = fixture.hold.released
                p.wait_for_timeout(2500)
                receipt.check(f"held_{return_to_a}_released_after_switch", released is True,
                              {"released": released})
                # the accepted intent is durable and singular regardless of what the page showed
                after = runs_for(p, fixture.workspaces["A"], held.experiment.id)
                receipt.equal(f"held_{return_to_a}_exactly_one_run", len(after),
                              hruns_before + 1)
                if not return_to_a:
                    receipt.check(f"held_{return_to_a}_B_not_polluted_by_A_settlement",
                                  held.request_id[:12] not in b_text)
                p.close()

            # ---- desktop widths ---------------------------------------------------------
            for width, height in ((1366, 768), (1440, 900)):
                p = browser.page(width=width, height=height)
                open_workspace(p, fixture.base, fixture.workspaces["A"])
                settle(p)
                open_requests(p)
                shot = browser.shot(p, f"proposal-run-ui-{width}.png", width=width, height=height)
                overflow = p.evaluate(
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
                open_requests(p)
                p.wait_for_timeout(400)
                action = request_row(p, training.request_id).locator(".proposal-action")
                if action.count():
                    action.first.scroll_into_view_if_needed()
                    p.wait_for_timeout(300)
                    p.screenshot(path=str(args.shots / f"proposal-run-ui-{width}-action.png"),
                                 clip=action.first.bounding_box())
                    receipt.check(f"{width}_action_shot_written",
                                  (args.shots / f"proposal-run-ui-{width}-action.png").is_file(),
                                  {"text": action.first.inner_text()[:200]})
                inspector = p.locator(".run-detail, .inspector, .runs-panel").first
                if inspector.count():
                    inspector.scroll_into_view_if_needed()
                    p.wait_for_timeout(300)
                    p.screenshot(path=str(args.shots / f"proposal-run-ui-{width}-inspector.png"),
                                 clip=inspector.bounding_box())
                p.close()

            # Failures this test provokes on purpose are classified and counted by their exact
            # status, so an unexpected API or JS error cannot hide behind a blanket ignore of
            # every 403/503: only the documented categories are allowed, and anything else fails.
            def classify(text: str) -> str:
                if "(Forbidden)" in text:
                    return "expected_403_gated_role_launch_refused"
                if "(Service Unavailable)" in text:
                    return "expected_503_injected_after_genuine_202"
                return "unexpected"

            buckets: dict[str, int] = {}
            unexpected: list[str] = []
            for item in browser.console_errors:
                kind = classify(str(item))
                buckets[kind] = buckets.get(kind, 0) + 1
                if kind == "unexpected":
                    unexpected.append(str(item)[:200])
            receipt.check("console_errors_classified", not unexpected,
                          {"buckets": buckets, "unexpected": unexpected[:4]})
            receipt.check("expected_403s_were_actually_provoked",
                          buckets.get("expected_403_gated_role_launch_refused", 0) >= 1,
                          buckets)
            receipt.check("no_external_hosts", not browser.external_hosts(), browser.external_hosts()[:3])

        receipt.note(json.dumps({"workspaces": fixture.workspaces,
                                 "training_request": training.request_id,
                                 "processing_request": processing.request_id,
                                 "elapsed_seconds": round(time.monotonic() - started, 1)}))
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
        if browser is not None:
            with contextlib.suppress(Exception):
                browser.__exit__(None, None, None)
        # Retain the private fixture data instead of erasing it: the per-workspace SQLite files and
        # audit events are the primary durable evidence for what the fixture actually did, and a
        # deleted directory cannot be re-inspected. Snapshot it, then prove it is intact read-only.
        with contextlib.suppress(Exception):
            import shutil
            keep = Path(args.shots) / "fixture-data"
            if keep.exists():
                shutil.rmtree(keep, ignore_errors=True)
            shutil.copytree(tmp, keep)
            receipt.check("fixture_data_retained", True, {"path": str(keep),
                                                          "files": sum(1 for _ in keep.rglob("*"))})
        with contextlib.suppress(Exception):
            import sqlite3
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

    elapsed = time.monotonic() - started
    receipt.check("deadline_respected", elapsed < HEADLESS_BUDGET_SECONDS,
                  {"elapsed_seconds": round(elapsed, 1), "budget_seconds": HEADLESS_BUDGET_SECONDS})
    # ``failed``/``as_dict`` are properties on the shared Receipt; accept either shape.
    failures = list(receipt.failed() if callable(receipt.failed) else receipt.failed)
    data = receipt.as_dict() if callable(receipt.as_dict) else receipt.as_dict
    rows = data.get("checks") or data.get("results") or []
    out = args.shots / "proposal-run-ui-receipt.json"
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"scenario": receipt.scenario, "checks": len(rows),
                      "failed": len(failures), "receipt": str(out)}, indent=1))
    for row in failures:
        print(f"FAIL {row.get('name')}: {row.get('detail')}")
    print(f"PROPOSAL RUN UI: {'PASS' if not failures else 'FAIL'} "
          f"({len(rows) - len(failures)}/{len(rows)})")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
