"""Desktop QA for the CP2 empty-bootstrap / global-refresh connection state.

What this proves
----------------
``refreshAll`` is the shell's only bootstrap read. This harness drives the **production** bundle in a
real headless Chromium against a real temporary API + SQLite catalog, with correlated HTTP evidence,
and asserts that:

* a healthy coordinator with **zero** workspaces reports Connected (never "Offline · retrying" or
  "API unavailable"), keeps the owner's existing create form, gives member/viewer the existing
  no-create prompt, and writes no workspace or account row of its own;
* a global refresh that is *provably still in flight* (its ``/v1/workspaces`` response is held inside
  the real app) shows immediate pending state — ``aria-busy="true"``, disabled button, "Refreshing…",
  neutral "Checking connection…" — and duplicate clicks open no second bootstrap;
* a real 503/401/403 bootstrap failure stays readable, clears its pending state, fails capabilities
  closed (no invented owner fallback), and one explicit Refresh recovers the shell;
* selecting workspace B while a global refresh that began on A is still in flight keeps B selected
  with B's own scoped accounts/capabilities untouched.

Safety contract (same discipline as ``desktop_qa_workspace_accounts.py``)
------------------------------------------------------------------------
* The UI under test is an **isolated** production build made with ``vite build --outDir <temp>``: the
  worktree's ``agent_platform/frontend/dist`` — the bundle the running local preview reads — is
  hashed before and after this run and is never written to. The isolated build is served only through
  a QA-only ASGI overlay in front of the real app; every API path is forwarded untouched, so routing,
  authorization and payloads are the real ones. The overlay is the only seam available: the app
  resolves its frontend directory from ``__file__`` and exposes no settings hook for it.
* Fake inventory is installed *before* ``Platform.initialize()`` (the shared fixture does that), no
  scheduler tick ever runs, and every temporary catalog is owned by this process and removed by exact
  path during teardown. No process is terminated by image name and nothing outside this run is
  touched. Browser profiles are the exact Playwright handles created here.
* Windows: every operational step runs inside ``main()`` under the ``__main__`` guard. Importing this
  module starts nothing — no server, no browser, no multiprocessing.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import traceback
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_platform.tests import desktop_qa_workspace_accounts as dq  # noqa: E402

FIXTURE = dq.fixture                    # captured before any scenario swaps the sibling's seam
EXISTING = {"switch": dq.scenario_switch, "mutation": dq.scenario_mutation}
PRODUCTION_DIST = ROOT / "agent_platform" / "frontend" / "dist"
HASHED_SOURCES = ("agent_platform/frontend/src/App.tsx", "agent_platform/frontend/src/api.ts",
                  "agent_platform/frontend/src/main.tsx", "agent_platform/frontend/src/styles.css",
                  "agent_platform/frontend/src/WorkspaceAccountsPanel.tsx")
DEFAULT_DIST = Path(os.environ.get("CP2_QA_DIST", Path(tempfile.gettempdir()) / "cp2-qa-connection-state" / "dist"))
DEFAULT_SHOTS = Path(os.environ.get("CP2_QA_CONNECTION_SHOTS", Path(tempfile.gettempdir()) / "cp2-qa-connection-state" / "shots"))
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2", ".md": "text/markdown; charset=utf-8"}
OVERLAYS: list = []


class _IsolatedBuild:
    """QA-only ASGI overlay: serve the isolated QA build, forward every other path untouched.

    The production app mounts ``agent_platform/frontend/dist`` at import time from ``__file__``, so
    there is no settings seam to point at another directory. Wrapping the already-running app is the
    seam that keeps the preview's own assets out of this run: only files that exist in the isolated
    build are served here, and everything else (``/v1/...``, ``/health``, docs) reaches the real app.
    """

    def __init__(self, app, dist: Path):
        self.app = app
        self.dist = dist
        self.served: list[str] = []

    def _local(self, path: str) -> Path | None:
        relative = "index.html" if path in {"/", "/index.html"} else path.lstrip("/")
        candidate = self.dist / relative
        if candidate.is_file() and self.dist.resolve() in candidate.resolve().parents:
            return candidate
        return None

    async def __call__(self, scope, receive, send):
        target = self._local(scope.get("path", "")) if scope["type"] == "http" else None
        if target is None:
            await self.app(scope, receive, send)
            return
        body = target.read_bytes()
        self.served.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", CONTENT_TYPES.get(target.suffix, "application/octet-stream").encode()),
            (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-cache")]})
        await send({"type": "http.response.body", "body": body})


@contextlib.contextmanager
def qa_fixture(label: str, *, dist: Path, **kwargs):
    """Shared fixture, with the isolated QA build served for every request after it is up.

    ``dq.fixture`` builds the app and starts uvicorn *before* it yields, and uvicorn resolves the
    ``_QaAsgi`` target per request, so replacing it here is enough — the holds/faults shim stays the
    outermost layer and keeps working exactly as the sibling harness documents.
    """
    with FIXTURE(label, **kwargs) as fx:
        overlay = _IsolatedBuild(fx.app.app, dist)
        OVERLAYS.append(overlay)
        fx.app.app = overlay
        yield fx


@contextlib.contextmanager
def isolated_build_seam(dist: Path):
    """Point the sibling harness's scenarios at the same isolated build (restored afterwards)."""
    @contextlib.contextmanager
    def replacement(*args, **kwargs):
        with qa_fixture(*args, dist=dist, **kwargs) as fx:
            yield fx

    original = dq.fixture
    dq.fixture = replacement
    try:
        yield
    finally:
        dq.fixture = original


# ---------------------------------------------------------------------------------------- helpers

def connection_ui(page) -> dict:
    """The three places the shell reports connection state: rail label, status text, refresh button."""
    return page.evaluate("""() => {
        const button = document.querySelector('.top-actions button');
        const rail = document.querySelector('.coordinator small');
        const status = document.querySelector('.refresh-time');
        return {rail: rail ? rail.textContent.trim() : null,
                status: status ? status.textContent.trim() : null,
                button: button ? {label: button.textContent.trim(), disabled: button.disabled,
                                  ariaBusy: button.getAttribute('aria-busy')} : null};
    }""")


def wait_connection(page, predicate, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    ui = connection_ui(page)
    while time.monotonic() < deadline:
        ui = connection_ui(page)
        if predicate(ui):
            return ui
        page.wait_for_timeout(100)
    return ui


def path_calls(browser, path: str) -> list[dict]:
    """Browser-side request receipt for one exact path, correlated by Playwright request identity."""
    return [row for row in browser.request_log if urllib.parse.urlsplit(row["url"]).path == path]


def inflight(browser, path: str) -> list[dict]:
    return [row for row in path_calls(browser, path) if "finished" not in row]


def access_statuses(entries: list[dict], path: str) -> list[int]:
    return [row["status"] for row in entries if row["path"].split("?")[0] == path]


def served_bundle(page) -> list[str]:
    return page.evaluate("() => [...document.querySelectorAll('script[src]')].map(node => node.src)")


def release_all(fx) -> None:
    """Never leave a held request parked if an assertion raised: teardown must still join cleanly."""
    for hold in list(fx.app.holds.values()):
        hold["event"].set()


def isolated_build_checks(receipt: dq.Receipt, prefix: str, bundle: list[str], dist: Path) -> None:
    """The DOM really runs the isolated QA bundle, not the bundle the running preview serves."""
    asset = next((item.name for item in sorted((dist / "assets").glob("*.js"))), None)
    receipt.check(f"{prefix}.served_isolated_build", bool(asset) and any(asset in url for url in bundle),
                  {"asset": asset, "scripts": bundle})


# --------------------------------------------------------------------------------------- scenarios

def scenario_bootstrap_empty(shots: Path, dist: Path, *, label: str, login: str) -> dq.Receipt:
    """Healthy coordinator, zero workspaces: Connected, no false offline, no invented data."""
    receipt = dq.Receipt(f"bootstrap-empty-{label}")
    with qa_fixture(f"empty-{label}", dist=dist, mode="tailscale", actor_login=login,
                    seed_shared=False, receipt=receipt) as fx:
        actor = fx.actor_id(login)
        receipt.evidence.update(fx.evidence())
        receipt.evidence["actor"] = actor
        shot_receipts: list[dict] = []
        with dq.Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                page.goto(fx.origin, wait_until="load", timeout=45000)
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                receipt.evidence["ui"] = ui
                isolated_build_checks(receipt, label, served_bundle(page), dist)
                receipt.equal(f"{label}.rail_connected", ui["rail"], "Connected")
                receipt.check(f"{label}.status_synced", (ui["status"] or "").startswith("Synced "), ui)
                body = page.inner_text("body")
                receipt.check(f"{label}.no_false_offline",
                              "Offline" not in body and "API unavailable" not in body,
                              {"offline": "Offline" in body, "unavailable": "API unavailable" in body})
                receipt.equal(f"{label}.refresh_idle", ui["button"],
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"})
                receipt.equal(f"{label}.identity_shown", page.locator(".rail-footer span").inner_text(), actor)
                with contextlib.closing(sqlite3.connect(fx.tmp / "catalog.sqlite3")) as connection:
                    workspaces = connection.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0]
                receipt.equal(f"{label}.catalog_has_no_invented_workspace", workspaces, 0)
                receipt.equal(f"{label}.no_invented_account_row", page.locator(".account-card").count(), 0)
                receipt.equal(f"{label}.welcome_heading",
                              page.locator("section.welcome h2").inner_text(), "Create a local workspace")
                if login == dq.COORDINATOR:
                    form = page.locator("section.welcome form.inline-form")
                    receipt.equal(f"{label}.owner_create_form", form.count(), 1)
                    form.locator('input[aria-label="Workspace name"]').fill("QA empty")
                    form.locator('input[aria-label="Workspace slug"]').fill("qa-empty")
                    receipt.check(f"{label}.owner_create_enabled",
                                  page.get_by_role("button", name="Create workspace").is_enabled(), {})
                else:
                    receipt.equal(f"{label}.no_create_form", page.locator("section.welcome form").count(), 0)
                    prompt = page.locator("section.welcome p.muted")
                    receipt.check(f"{label}.no_create_prompt",
                                  prompt.count() == 1
                                  and "only the configured coordinator owner" in prompt.inner_text(),
                                  {"text": prompt.inner_text()[:120] if prompt.count() else None})
                entries = dq.access_entries(fx.access_log)
                receipt.equal(f"{label}.me_status", access_statuses(entries, "/v1/me"), [200])
                receipt.equal(f"{label}.workspaces_status", access_statuses(entries, "/v1/workspaces"), [200])
                receipt.check(f"{label}.no_workspace_write",
                              not [row for row in entries if row["method"] == "POST"
                                   and row["path"].startswith("/v1/workspaces")], {})
                receipt.check(f"{label}.requests_all_succeeded", not dq.bad_statuses(entries),
                              {"bad": dq.bad_statuses(entries)[:5]})
                receipt.check(f"{label}.console_clean",
                              not [text for text in browser.console_errors if "503" not in text]
                              and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                receipt.check(f"{label}.no_external_hosts", not browser.external_hosts(),
                              {"hosts": browser.external_hosts()})
                undefined = dq.no_nan_or_undefined(page)
                receipt.check(f"{label}.no_nan_or_undefined", not any(undefined.values()), undefined)
                shot = browser.shot(page, f"bootstrap-empty-{label}.png", width=1440, height=1000)
                shot_receipts.append(shot)
                receipt.check(f"{label}.desktop_screenshot", shot["size"] == (1440, 1000), shot)
            finally:
                release_all(fx)
                page.close()
        receipt.evidence["screenshots"] = shot_receipts
    return receipt


def scenario_hold_startup(shots: Path, dist: Path) -> dq.Receipt:
    """The bootstrap's ``/v1/workspaces`` is held while still in flight: pending, no second bootstrap."""
    receipt = dq.Receipt("hold-startup")
    with qa_fixture("hold-startup", dist=dist, mode="tailscale", actor_login=dq.COORDINATOR,
                    seed_shared=False, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shot_receipts: list[dict] = []
        with dq.Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                hold = fx.hold("/v1/workspaces", method="GET", times=1, max_seconds=90)
                page.goto(fx.origin, wait_until="load", timeout=45000)
                issued = hold["started"].wait(25)
                tick = time.monotonic()          # anchor: measured from the moment the request is in flight
                # Playwright delivers request events during its own API calls, so pump once before
                # reading the receipt; the held request cannot finish in the meantime.
                page.wait_for_timeout(150)
                held = inflight(browser, "/v1/workspaces")
                receipt.check("startup.workspaces_request_actually_issued",
                              bool(issued) and len(held) == 1 and held[0]["method"] == "GET",
                              {"inflight_ids": [row["id"] for row in held],
                               "started": [row["started"] for row in held], "hold_hits": hold["hits"]})
                request_id = held[0]["id"] if held else None
                ui = wait_connection(page, lambda ui: (ui["button"] or {}).get("ariaBusy") == "true", 5.0)
                pending_ms = round((time.monotonic() - tick) * 1000)
                still_held = [row for row in path_calls(browser, "/v1/workspaces")
                              if row["id"] == request_id and "finished" not in row]
                receipt.check("startup.pending_immediate_while_request_unfinished",
                              bool(still_held) and pending_ms <= 2000,
                              {"ms_to_pending": pending_ms, "request_id": request_id,
                               "still_unfinished": bool(still_held)})
                receipt.equal("startup.pending_button", ui["button"],
                              {"label": "Refreshing…", "disabled": True, "ariaBusy": "true"})
                receipt.equal("startup.pending_status_neutral", ui["status"], "Checking connection…")
                receipt.equal("startup.pending_rail_neutral", ui["rail"], "Checking connection…")
                body = page.inner_text("body")
                receipt.check("startup.no_false_offline_while_pending",
                              "Offline" not in body and "API unavailable" not in body,
                              {"offline": "Offline" in body, "unavailable": "API unavailable" in body})
                receipt.check("startup.workspace_select_not_blocked",
                              page.locator("select#workspace").is_enabled(), {})
                pending_shot = browser.shot(page, "hold-startup-pending.png", width=1440, height=1000)
                shot_receipts.append(pending_shot)
                receipt.check("startup.pending_screenshot", pending_shot["size"] == (1440, 1000),
                              pending_shot)
                duplicates = page.evaluate("""() => {
                    const button = document.querySelector('.top-actions button');
                    const states = [];
                    for (let index = 0; index < 3; index += 1) {
                        button.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                        states.push(button.disabled);
                    }
                    return states;
                }""")
                page.wait_for_timeout(1200)
                receipt.evidence["duplicate_dispatch_disabled_states"] = duplicates
                receipt.check("startup.no_second_bootstrap",
                              len(path_calls(browser, "/v1/me")) == 1
                              and len(path_calls(browser, "/v1/workspaces")) == 1 and hold["hits"] == 1,
                              {"me_ids": [row["id"] for row in path_calls(browser, "/v1/me")],
                               "workspaces_ids": [row["id"] for row in path_calls(browser, "/v1/workspaces")],
                               "hold_hits": hold["hits"]})
                receipt.equal("startup.server_side_no_second_bootstrap",
                              access_statuses(dq.access_entries(fx.access_log), "/v1/workspaces"), [])
                released_at = time.monotonic()
                hold["event"].set()
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                done = [row for row in path_calls(browser, "/v1/workspaces") if row["id"] == request_id]
                receipt.check("startup.held_request_finished_after_release",
                              bool(done) and done[0].get("status") == 200
                              and done[0].get("finished", 0) >= released_at,
                              {"request": {k: v for k, v in (done[0] if done else {}).items() if k != "url"},
                               "released_at": released_at})
                receipt.equal("startup.recovered_rail", ui["rail"], "Connected")
                receipt.check("startup.recovered_status_synced", (ui["status"] or "").startswith("Synced "), ui)
                receipt.equal("startup.pending_cleared", ui["button"],
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"})
                body = page.inner_text("body")
                receipt.check("startup.recovered_no_false_offline",
                              "Offline" not in body and "API unavailable" not in body, {})
                form = page.locator("section.welcome form.inline-form")
                receipt.equal("startup.healthy_empty_list_keeps_owner_form", form.count(), 1)
                entries = dq.access_entries(fx.access_log)
                receipt.equal("startup.me_status", access_statuses(entries, "/v1/me"), [200])
                receipt.equal("startup.workspaces_status", access_statuses(entries, "/v1/workspaces"), [200])
                receipt.check("startup.requests_all_succeeded", not dq.bad_statuses(entries),
                              {"bad": dq.bad_statuses(entries)[:5]})
                receipt.check("startup.console_clean",
                              not [text for text in browser.console_errors if "503" not in text]
                              and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                receipt.check("startup.receipt_correlation_exact", browser.correlation["missed"] == 0,
                              browser.correlation)
                shot = browser.shot(page, "hold-startup.png", width=1440, height=1000)
                shot_receipts.append(shot)
                receipt.check("startup.desktop_screenshot", shot["size"] == (1440, 1000), shot)
            finally:
                release_all(fx)
                page.close()
        receipt.evidence["screenshots"] = shot_receipts
    return receipt


def scenario_duplicate_click(shots: Path, dist: Path) -> dq.Receipt:
    """An explicit Refresh click is one single flight: duplicate clicks open no second bootstrap."""
    receipt = dq.Receipt("duplicate-click")
    with qa_fixture("duplicate-click", dist=dist, mode="tailscale", actor_login=dq.COORDINATOR,
                    seed_shared=False, receipt=receipt) as fx:
        receipt.evidence.update(fx.evidence())
        shot_receipts: list[dict] = []
        with dq.Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                page.goto(fx.origin, wait_until="load", timeout=45000)
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                receipt.check("duplicate.initial_bootstrap_healthy",
                              (ui["status"] or "").startswith("Synced ") and ui["rail"] == "Connected", ui)
                me_before, ws_before = len(path_calls(browser, "/v1/me")), len(path_calls(browser, "/v1/workspaces"))
                hold = fx.hold("/v1/me", method="GET", times=1, max_seconds=90)
                clicked_at = time.monotonic()
                page.locator(".top-actions button").dispatch_event("click")
                receipt.check("duplicate.click_reached_the_handler", hold["started"].wait(20),
                              {"hits": hold["hits"]})            # positive control: the click really ran
                page.wait_for_timeout(150)                       # deliver Playwright's request receipt
                issued = inflight(browser, "/v1/me")
                receipt.check("duplicate.click_issued_one_me_request",
                              len(issued) == 1 and issued[0]["started"] >= clicked_at - 0.001,
                              {"inflight": [row["id"] for row in issued], "clicked_at": clicked_at})
                ui = wait_connection(page, lambda ui: (ui["button"] or {}).get("ariaBusy") == "true", 5.0)
                receipt.equal("duplicate.pending_button", ui["button"],
                              {"label": "Refreshing…", "disabled": True, "ariaBusy": "true"})
                receipt.equal("duplicate.pending_status_neutral", ui["status"], "Checking connection…")
                body = page.inner_text("body")
                receipt.check("duplicate.no_false_offline_while_pending",
                              "Offline" not in body and "API unavailable" not in body, {})
                pending_shot = browser.shot(page, "duplicate-click-pending.png", width=1440, height=1000)
                shot_receipts.append(pending_shot)
                receipt.check("duplicate.pending_screenshot", pending_shot["size"] == (1440, 1000),
                              pending_shot)
                duplicates = page.evaluate("""() => {
                    const button = document.querySelector('.top-actions button');
                    const states = [];
                    for (let index = 0; index < 4; index += 1) {
                        button.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                        states.push({disabled: button.disabled, busy: button.getAttribute('aria-busy')});
                    }
                    return states;
                }""")
                page.wait_for_timeout(1200)
                receipt.evidence["duplicate_dispatch_states"] = duplicates
                receipt.check("duplicate.no_second_bootstrap_while_held",
                              len(path_calls(browser, "/v1/me")) == me_before + 1
                              and len(path_calls(browser, "/v1/workspaces")) == ws_before
                              and hold["hits"] == 1,
                              {"me": [row["id"] for row in path_calls(browser, "/v1/me")],
                               "workspaces": [row["id"] for row in path_calls(browser, "/v1/workspaces")],
                               "hold_hits": hold["hits"]})
                receipt.equal("duplicate.server_side_single_me",
                              len(access_statuses(dq.access_entries(fx.access_log), "/v1/me")), me_before)
                hold["event"].set()
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                receipt.check("duplicate.exactly_one_bootstrap_pair",
                              len(path_calls(browser, "/v1/me")) == me_before + 1
                              and len(path_calls(browser, "/v1/workspaces")) == ws_before + 1,
                              {"me": len(path_calls(browser, "/v1/me")), "me_before": me_before,
                               "workspaces": len(path_calls(browser, "/v1/workspaces")), "ws_before": ws_before})
                receipt.equal("duplicate.pending_cleared", ui["button"],
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"})
                entries = dq.access_entries(fx.access_log)
                receipt.equal("duplicate.me_statuses", access_statuses(entries, "/v1/me"), [200, 200])
                receipt.equal("duplicate.workspaces_statuses", access_statuses(entries, "/v1/workspaces"), [200, 200])
                receipt.check("duplicate.requests_all_succeeded", not dq.bad_statuses(entries),
                              {"bad": dq.bad_statuses(entries)[:5]})
                receipt.check("duplicate.console_clean",
                              not [text for text in browser.console_errors if "503" not in text]
                              and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                shot = browser.shot(page, "duplicate-click.png", width=1440, height=1000)
                shot_receipts.append(shot)
                receipt.check("duplicate.desktop_screenshot", shot["size"] == (1440, 1000), shot)
            finally:
                release_all(fx)
                page.close()
        receipt.evidence["screenshots"] = shot_receipts
    return receipt


def scenario_hold_selection(shots: Path, dist: Path) -> dq.Receipt:
    """A global refresh held open on A must not pull the selection back once the user picks B."""
    receipt = dq.Receipt("hold-selection")
    with qa_fixture("hold-selection", dist=dist, mode="tailscale", actor_login=dq.COORDINATOR,
                    seed_shared=False, receipt=receipt) as fx:
        alpha = fx.add_workspace("alpha", name="QA Alpha", slug="qa-alpha", account_ref=dq.ACCOUNT)
        beta = fx.add_workspace("beta", name="QA Beta", slug="qa-beta", owner_login=dq.MEMBER)
        fx.platform.catalog.grant(beta, fx.actor_id(dq.MEMBER), fx.actor_id(dq.COORDINATOR), "viewer")
        receipt.evidence.update(fx.evidence())
        receipt.evidence["roles"] = {"alpha": "owner", "beta": "viewer"}
        shot_receipts: list[dict] = []
        with dq.Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                page.goto(fx.origin, wait_until="load", timeout=45000)
                wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                dq.goto_section(page, "Resources")
                dq.select_workspace(page, "QA Alpha")
                page.locator(".workspace-accounts .account-card", has_text=dq.ACCOUNT).wait_for(timeout=20000)
                strip_alpha = dq.wait_strip(page, launch=True)
                receipt.evidence["strip_alpha"] = strip_alpha
                receipt.check("selection.alpha_owner_scope_rendered",
                              bool(strip_alpha and strip_alpha.get("launch kaggle") is True), strip_alpha or {})
                ws_before = len(path_calls(browser, "/v1/workspaces"))
                hold = fx.hold("/v1/workspaces", method="GET", times=1, max_seconds=90)
                clicked_at = time.monotonic()
                page.locator(".top-actions button").click()
                receipt.check("selection.global_refresh_issued", hold["started"].wait(20), {"hits": hold["hits"]})
                page.wait_for_timeout(150)                       # deliver Playwright's request receipt
                held = inflight(browser, "/v1/workspaces")
                receipt.check("selection.global_refresh_held_after_click",
                              len(held) == 1 and held[0]["started"] >= clicked_at - 0.001,
                              {"inflight_ids": [row["id"] for row in held], "clicked_at": clicked_at,
                               "started": [row["started"] for row in held]})
                ui = wait_connection(page, lambda ui: (ui["button"] or {}).get("ariaBusy") == "true", 5.0)
                receipt.equal("selection.pending_button", ui["button"],
                              {"label": "Refreshing…", "disabled": True, "ariaBusy": "true"})
                receipt.check("selection.select_enabled_while_pending",
                              page.locator("select#workspace").is_enabled(), {})
                dq.select_workspace(page, "QA Beta")
                receipt.equal("selection.beta_selected_while_pending",
                              page.locator("select#workspace").input_value(), beta)
                strip_beta = dq.wait_strip(page, launch=False, timeout=20000)
                receipt.check("selection.beta_scoped_read_landed_while_held",
                              bool(strip_beta and strip_beta.get("launch kaggle") is False)
                              and not hold["released"],
                              {"strip": strip_beta, "alpha_released": hold["released"]})
                beta_panel_before = dq.panel_text(page)
                beta_cards_before = page.locator(".workspace-accounts .account-card").count()
                alpha_reads_before = len(path_calls(browser, f"/v1/workspaces/{alpha}/accounts"))
                receipt.check("selection.beta_panel_has_no_alpha_data",
                              beta_cards_before == 0 and dq.ACCOUNT not in beta_panel_before,
                              {"cards": beta_cards_before, "panel": beta_panel_before[:160]})
                hold["event"].set()
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                page.wait_for_timeout(1500)               # let any late completion of the held refresh land
                receipt.equal("selection.beta_still_selected",
                              page.locator("select#workspace").input_value(), beta)
                receipt.equal("selection.beta_cards_unchanged",
                              page.locator(".workspace-accounts .account-card").count(), beta_cards_before)
                receipt.equal("selection.beta_scoped_panel_unchanged", dq.panel_text(page), beta_panel_before)
                receipt.equal("selection.no_alpha_scoped_read_after_switch",
                              len(path_calls(browser, f"/v1/workspaces/{alpha}/accounts")), alpha_reads_before)
                receipt.equal("selection.exactly_one_global_refresh",
                              len(path_calls(browser, "/v1/workspaces")), ws_before + 1)
                receipt.check("selection.pending_cleared", ui["button"] ==
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"}, ui["button"])
                entries = dq.access_entries(fx.access_log)
                receipt.check("selection.requests_all_succeeded", not dq.bad_statuses(entries),
                              {"bad": dq.bad_statuses(entries)[:5]})
                receipt.check("selection.console_clean",
                              not [text for text in browser.console_errors if "503" not in text]
                              and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                receipt.check("selection.receipt_correlation_exact", browser.correlation["missed"] == 0,
                              browser.correlation)
                shot = browser.shot(page, "hold-selection.png", width=1440, height=1000)
                shot_receipts.append(shot)
                receipt.check("selection.desktop_screenshot", shot["size"] == (1440, 1000), shot)
            finally:
                release_all(fx)
                page.close()
        receipt.evidence["screenshots"] = shot_receipts
    return receipt


def _failure_case(receipt: dq.Receipt, shots: Path, dist: Path, *, case: str, status: int,
                  suffix: str, message: str) -> None:
    """One injected bootstrap failure, then one explicit Refresh that must recover the shell."""
    with qa_fixture(f"failure-{case}", dist=dist, mode="tailscale", actor_login=dq.COORDINATOR,
                    seed_shared=False, receipt=receipt,
                    fault={"method": "GET", "suffix": suffix, "status": status, "times": 1,
                           "message": message}) as fx:
        with dq.Browser(shots) as browser:
            receipt.evidence[f"browser_{case}"] = browser.receipt
            page = browser.page(width=1440, height=1000)
            try:
                page.goto(fx.origin, wait_until="load", timeout=45000)
                alert = page.locator("main.main > .alert.error")
                alert.wait_for(state="visible", timeout=20000)
                text = alert.inner_text()
                ui = connection_ui(page)
                receipt.check(f"{case}.error_readable",
                              "Could not complete request" in text and message in text,
                              {"text": text[:180]})
                receipt.equal(f"{case}.status_unavailable", ui["status"], "API unavailable")
                receipt.equal(f"{case}.rail_offline", ui["rail"], "Offline · retrying")
                receipt.equal(f"{case}.pending_cleared", ui["button"],
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"})
                receipt.equal(f"{case}.capabilities_fail_closed",
                              page.locator("section.welcome form.inline-form").count(), 0)
                receipt.check(f"{case}.no_owner_fallback_invented",
                              "only the configured coordinator owner can create one" in
                              page.locator("section.welcome").inner_text(), {})
                receipt.check(f"{case}.failure_not_hidden",
                              status in access_statuses(dq.access_entries(fx.access_log), suffix),
                              {"statuses": access_statuses(dq.access_entries(fx.access_log), suffix)})
                page.locator(".top-actions button").click()
                ui = wait_connection(page, lambda ui: (ui["status"] or "").startswith("Synced"), 20.0)
                receipt.check(f"{case}.recovery_connected", ui["rail"] == "Connected", ui)
                receipt.equal(f"{case}.recovery_clears_old_bootstrap_error",
                              page.locator("main.main > .alert.error").count(), 0)
                receipt.equal(f"{case}.recovery_restores_owner_capabilities",
                              page.locator("section.welcome form.inline-form").count(), 1)
                receipt.equal(f"{case}.recovery_pending_cleared", ui["button"],
                              {"label": "↻ Refresh", "disabled": False, "ariaBusy": "false"})
                entries = dq.access_entries(fx.access_log)
                receipt.equal(f"{case}.me_statuses", access_statuses(entries, "/v1/me")[1:], [200])
                receipt.check(f"{case}.only_the_injected_failure_failed",
                              not dq.bad_statuses(entries, allowed=((suffix, status),)),
                              {"bad": dq.bad_statuses(entries, allowed=((suffix, status),))[:5]})
                receipt.check(f"{case}.console_clean",
                              not [item for item in browser.console_errors if str(status) not in item]
                              and not browser.page_errors,
                              {"console": browser.console_errors[:3], "page": browser.page_errors[:3]})
                receipt.evidence[f"screenshot_{case}"] = browser.shot(
                    page, f"failure-{case}.png", width=1440, height=1000)
            finally:
                release_all(fx)
                page.close()


def scenario_failure_recovery(shots: Path, dist: Path) -> dq.Receipt:
    """503 on identity, 401 on identity and 403 on the list: readable, fail-closed, recoverable."""
    receipt = dq.Receipt("failure-recovery")
    _failure_case(receipt, shots, dist, case="503-me", status=503, suffix="/v1/me",
                  message="QA injected 503 coordinator unavailable")
    _failure_case(receipt, shots, dist, case="401-me", status=401, suffix="/v1/me",
                  message="QA injected 401 unauthenticated")
    _failure_case(receipt, shots, dist, case="403-workspaces", status=403, suffix="/v1/workspaces",
                  message="QA injected 403 forbidden")
    return receipt


def scenario_existing(name: str, shots: Path, dist: Path) -> dq.Receipt:
    """The sibling harness's scoped switch/mutation scenarios, on the same isolated final build."""
    before = len(OVERLAYS)
    with isolated_build_seam(dist):
        receipt = EXISTING[name](shots)
    served = sorted({path for overlay in OVERLAYS[before:] for path in overlay.served})
    asset = next((item.name for item in sorted((dist / "assets").glob("*.js"))), None)
    receipt.check(f"{name}.served_isolated_build",
                  "/" in served and bool(asset) and f"/assets/{asset}" in served,
                  {"served": served, "asset": asset})
    return receipt


SCENARIOS = {
    "bootstrap-empty-owner": lambda shots, dist: scenario_bootstrap_empty(shots, dist, label="owner", login=dq.COORDINATOR),
    "bootstrap-empty-member": lambda shots, dist: scenario_bootstrap_empty(shots, dist, label="member", login=dq.MEMBER),
    "bootstrap-empty-viewer": lambda shots, dist: scenario_bootstrap_empty(shots, dist, label="viewer", login=dq.VIEWER),
    "hold-startup": scenario_hold_startup,
    "duplicate-click": scenario_duplicate_click,
    "hold-selection": scenario_hold_selection,
    "failure-recovery": scenario_failure_recovery,
    "switch": lambda shots, dist: scenario_existing("switch", shots, dist),
    "mutation": lambda shots, dist: scenario_existing("mutation", shots, dist),
}


# ------------------------------------------------------------------------------------------ report

def hash_tree(directory: Path) -> dict:
    if not directory.is_dir():
        return {}
    return {item.relative_to(directory).as_posix(): dq.sha256_file(item)
            for item in sorted(directory.rglob("*")) if item.is_file()}


def source_hashes(dist: Path) -> dict:
    rows = {name: (dq.sha256_file(ROOT / name) if (ROOT / name).is_file() else "MISSING")
            for name in HASHED_SOURCES}
    rows.update({f"qa_build/{key}": value for key, value in hash_tree(dist).items()})
    return rows


def build_guard(dist: Path) -> None:
    """Refuse a missing or stale isolated build: the DOM must be the fixed source, built fresh."""
    if not (dist / "index.html").is_file():
        raise dq.QAError("isolated_qa_build_missing", {"dist": str(dist)})
    sources = [ROOT / name for name in HASHED_SOURCES if (ROOT / name).is_file()]
    newest = max(item.stat().st_mtime for item in sources)
    if (dist / "index.html").stat().st_mtime + 1 < newest:
        raise dq.QAError("isolated_qa_build_older_than_sources",
                         {"index_mtime": (dist / "index.html").stat().st_mtime, "newest_source_mtime": newest})
    bundle = "".join(item.read_text(encoding="utf-8", errors="replace")
                     for item in sorted((dist / "assets").glob("*.js")))
    # Both markers are absent from the pre-fix bundle (the neutral pending label and the pending
    # aria state), so a stale or wrong build fails here instead of silently passing the DOM checks.
    for marker in ("Checking connection…", "aria-busy"):
        if marker not in bundle:
            raise dq.QAError("isolated_qa_build_missing_fix_marker", {"marker": marker, "dist": str(dist)})


def browser_receipts(report: dict) -> list[dict]:
    rows = []
    for item in report["scenarios"]:
        for key, value in item["evidence"].items():
            if key == "browser" or key.startswith("browser_"):
                rows.append(value)
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--dist", default=str(DEFAULT_DIST),
                        help="isolated QA build made with `npm run build -- --outDir <dir>`")
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS),
                        help="run only the named scenario(s); default is every scenario")
    args = parser.parse_args(argv)

    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    dist = Path(args.dist)
    production_before = hash_tree(PRODUCTION_DIST)
    started = time.time()
    report = {"harness": Path(__file__).name, "pid": os.getpid(), "python": sys.version,
              "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "shots": str(shots_dir),
              "qa_dist": str(dist), "git": dq.git_head(), "sources": source_hashes(dist),
              "production_dist": str(PRODUCTION_DIST), "production_dist_before": production_before,
              "scenarios": []}
    try:
        build_guard(dist)
        for name in (args.only or list(SCENARIOS)):
            tick = time.time()
            entry = SCENARIOS[name](shots_dir, dist).as_dict()
            entry["seconds"] = round(time.time() - tick, 1)
            report["scenarios"].append(entry)
            print(f"[{name}] {entry['passed']} passed, {entry['failed']} failed ({entry['seconds']}s)", flush=True)
    except dq.QAError as exc:
        report["qa_error"] = {"category": exc.category, "receipt": exc.receipt}
    except Exception as exc:                                    # noqa: BLE001 - report, never swallow
        report["unexpected_error"] = {"type": type(exc).__name__, "message": str(exc),
                                      "traceback": traceback.format_exc()}

    production_after = hash_tree(PRODUCTION_DIST)
    report["production_dist_after"] = production_after
    report["production_dist_untouched"] = production_after == production_before
    report["isolated_build_served_paths"] = sorted({path for overlay in OVERLAYS for path in overlay.served})
    report["screenshots"] = [{"name": item.name, "bytes": item.stat().st_size, "size": dq.png_size(item)}
                             for item in sorted(shots_dir.glob("*.png"))]
    receipts = browser_receipts(report)
    profiles_removed = all(item.get("profile_removed") is True for item in receipts) if receipts else False
    report["cleanup"] = {"browser_profiles_removed": profiles_removed, "browser_receipts": receipts,
                         "leftover_cp2_qa_dirs": sorted(str(path) for path in
                                                        Path(tempfile.gettempdir()).glob("cp2-qa-*"))}
    report["failed_checks"] = [{"scenario": item["scenario"], "check": check["name"], "detail": check["detail"]}
                               for item in report["scenarios"] for check in item["checks"] if not check["ok"]]
    failures = sum(item["failed"] for item in report["scenarios"])
    report["seconds"] = round(time.time() - started, 1)
    report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    report["result"] = "PASS" if (not failures and "qa_error" not in report
                                  and "unexpected_error" not in report
                                  and len(report["scenarios"]) == len(args.only or SCENARIOS)
                                  and profiles_removed and report["production_dist_untouched"]) else "FAIL"
    report_path = shots_dir / "connection-state-report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: report[key] for key in
                      ("result", "seconds", "pid", "git", "production_dist_untouched", "failed_checks",
                       "cleanup", "qa_error", "unexpected_error") if key in report}, indent=2, default=str))
    print(f"report: {report_path}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
