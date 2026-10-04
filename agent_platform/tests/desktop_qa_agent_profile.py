"""Focused desktop QA: the coordinator runtime descriptor and the request runtime choice.

Real served GUI (built dist) + a real temporary SQLite catalog + the owned local Python stdio
fixture as the coordinator's only runtime. Timing and one bounded fault are injected by the
existing QA ASGI shim (it changes *when* one exact path answers, never routing or authorization);
identity in shared mode goes through the existing Serve stand-in header shim. Every scenario records
the actual POST bodies, idempotency keys, database rows and access-log statuses it observed.

Run: python agent_platform/tests/desktop_qa_agent_profile.py [--shots DIR] [--only NAME]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn                                                        # noqa: E402

from agent_platform.tests import desktop_qa_workspace_accounts as dq  # noqa: E402
from agent_platform.tests.desktop_qa_workspace_accounts import (      # noqa: E402
    ACCESS_LOG_CONFIG, Browser, QAError, Receipt, _HeaderShim, _QaAsgi, access_entries,
    bad_statuses, free_port, git_head, goto_section, horizontal_overflow, no_nan_or_undefined,
    option_disabled, png_size, port_closed, server_log_problems, sha256_file, source_hashes,
    wait_ready,
)
from agent_platform.tests.test_agent_cli_profile import _fixture as _byo_fixture, _receipt_lines  # noqa: E402

DEFAULT_SHOTS = Path(tempfile.gettempdir()) / "qa-agent-profile-shots"
DIST = dq.DIST
PUBLIC_URL = "https://qa-agent-profile.example.ts.net"
COORDINATOR = "qa-agent-owner@example.com"
MEMBER = "qa-agent-member@example.com"
VIEWER = "qa-agent-viewer@example.com"
SIZES = ((1366, 900), (1440, 1000))
AGENT_SELECT = "select[aria-label='Agent profile']"
MINUTES_INPUT = "input[aria-label='Agent time budget in minutes']"
SUBMIT = ".ask-form button"
HINT = ".ask-form .muted"
OVER_CAP = ".ask-form .warning-text"
REFUSAL = ".ask-form .alert.warning"
NOTICE = ".alert.success"
ERROR = ".alert.error"
PILL = ".setting-line"
# Every path this change touches, not only the production sources: the guard pins the tests and
# the operator note too, so a run cannot pass against a different test than the one it reports.
PINNED_SOURCES = ("agent_platform/apps/api/main.py", "agent_platform/apps/bootstrap.py",
                  "agent_platform/frontend/src/App.tsx", "agent_platform/frontend/src/api.ts",
                  "agent_platform/frontend/src/styles.css",
                  "agent_platform/tests/test_me_runtime_descriptor.py",
                  "agent_platform/tests/desktop_qa_agent_profile.py",
                  "agent_platform/docs/BYO_AGENT_CLI.md")


# -------------------------------------------------------------------------------------- fixture

class _ServeStandIn(_HeaderShim):
    """Serve stand-in: the loopback http origin the browser sent becomes the configured https origin.

    Production terminates TLS in Serve, so the coordinator only ever sees its own public origin.
    Chromium recomputes Origin for a fetch, so it cannot be rewritten from the browser side.
    """

    def _forward(self):
        if self.headers.get("Origin"):
            self.headers.replace_header("Origin", PUBLIC_URL)
        return _HeaderShim._forward(self)

    # The base class binds do_* to its own _forward, so the override must be rebound explicitly.
    do_GET = do_POST = do_PUT = do_DELETE = _forward


class AgentFixture:
    """Own temp catalog + real served API whose only runtime is the owned Python fixture."""

    def __init__(self, label: str, *, mode: str = "local", overrides: dict | None = None):
        self.label = label
        self.mode = mode
        self.tmp = Path(tempfile.mkdtemp(prefix=f"qa-agent-profile-{label}-"))
        self.overrides = dict(overrides or {})
        self.api_port = free_port()
        self.shim_port = free_port() if mode == "tailscale" else None
        self.access_log = self.tmp / "access.log"
        self.server_log = self.tmp / "server.log"
        self.receipts = self.tmp / "receipts.jsonl"
        self.origin = f"http://127.0.0.1:{self.shim_port or self.api_port}"
        self.workspaces: dict[str, str] = {}
        self.platform = None
        self.server = None
        self.thread = None
        self.shim = None

    def build(self):
        from agent_platform.apps import bootstrap as bootstrap_module
        from agent_platform.application.coordinator_scheduler import CoordinatorScheduler
        bootstrap_module.LocalKaggleAccountInventory = lambda *args, **kwargs: dq._EmptyInventory()
        CoordinatorScheduler.start = lambda self: None      # no tick may ever race this fixture
        from agent_platform.apps.bootstrap import Platform
        from agent_platform.apps.settings import Settings, tailscale_actor_id

        _, script = _byo_fixture(self.tmp)                  # the owned stdio fixture, never a vendor CLI
        values = dict(catalog_path=self.tmp / "catalog.sqlite3", agent_cli_enabled=True,
                      agent_cli_executable=sys.executable, agent_cli_profile="team-cli",
                      agent_cli_args=(str(script), "--mode", "ok", "--receipt", str(self.receipts)))
        if self.mode == "local":
            values.update(auth_mode="local", local_user=COORDINATOR, public_url=self.origin)
            self.coordinator_id = COORDINATOR
        else:
            values.update(auth_mode="tailscale",
                          tailscale_allowed_logins=(COORDINATOR, MEMBER, VIEWER),
                          tailscale_owner_login=COORDINATOR, public_url=PUBLIC_URL)
            self.coordinator_id = tailscale_actor_id(COORDINATOR)
        values.update(self.overrides)
        self.settings = Settings(**values)
        self.platform = Platform(self.settings)
        self.platform.initialize()
        create = self.platform.workspaces.create
        self.workspaces["shared"] = create(name="QA Shared", slug="qa-shared",
                                           actor_id=self.coordinator_id).id
        self.workspaces["second"] = create(name="QA Second", slug="qa-second",
                                           actor_id=self.coordinator_id).id
        if self.mode == "tailscale":
            for login, role in ((MEMBER, "member"), (VIEWER, "viewer")):
                self.platform.catalog.grant(self.workspaces["shared"], self.coordinator_id,
                                            tailscale_actor_id(login), role)
        from agent_platform.apps.api.main import create_app
        self.app = _QaAsgi(create_app(platform=self.platform))
        self._serve()
        return self

    def _serve(self) -> None:
        config = json.loads(json.dumps(ACCESS_LOG_CONFIG))
        config["handlers"]["file"]["filename"] = str(self.access_log)
        import logging.config
        logging.config.dictConfig(config)
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.api_port,
                                                    log_level="info", access_log=True,
                                                    log_config=config))
        self.thread = threading.Thread(target=self.server.run, name=f"qa-{self.label}", daemon=True)
        self.thread.start()
        wait_ready(f"http://127.0.0.1:{self.api_port}/health")
        if self.mode == "tailscale":
            handler = type("Shim", (_ServeStandIn,), {"actor": COORDINATOR,
                                                      "authority": urlsplit(PUBLIC_URL).netloc,
                                                      "upstream": self.api_port, "forwarded": []})
            from http.server import ThreadingHTTPServer
            self.shim = ThreadingHTTPServer(("127.0.0.1", self.shim_port), handler)
            threading.Thread(target=self.shim.serve_forever, daemon=True).start()

    # -- observations ----------------------------------------------------------------

    def rows(self, workspace_id: str, table: str) -> list[dict]:
        path = self.platform.catalog.workspace_path(workspace_id)
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]

    def requests(self, workspace_id: str) -> list[dict]:
        """Every persisted request with the fields the descriptor decision is about."""
        out = []
        for row in self.rows(workspace_id, "requests"):
            payload = json.loads(row["payload"])
            out.append({"id": row["id"], "key": row.get("idempotency_key"),
                        "status": payload.get("status"), "agent_profile": payload.get("agent_profile"),
                        "runtime_kind": payload.get("runtime_kind"),
                        "required_action": payload.get("required_action"),
                        "missing_items": payload.get("missing_items"),
                        "text": payload.get("text")})
        return out

    def runs(self, workspace_id: str) -> list[dict]:
        return self.rows(workspace_id, "runs")

    def evidence(self) -> dict:
        return {"mode": self.mode, "origin": self.origin, "api_port": self.api_port,
                "shim_port": self.shim_port, "workspaces": dict(self.workspaces),
                "owner_process_pid": os.getpid()}

    def close(self, receipt: Receipt) -> None:
        if self.server is not None:
            self.server.should_exit = True
            if self.thread is not None:
                self.thread.join(timeout=20)
            receipt.check(f"{self.label}.uvicorn_stopped",
                          self.thread is not None and not self.thread.is_alive(),
                          {"alive": bool(self.thread and self.thread.is_alive())})
        if self.shim is not None:
            self.shim.shutdown()
            self.shim.server_close()
        if self.platform is not None:
            self.platform.close()
        receipt.check(f"{self.label}.api_port_released", port_closed(self.api_port), {"port": self.api_port})
        if self.shim_port:
            receipt.check(f"{self.label}.shim_port_released", port_closed(self.shim_port),
                          {"port": self.shim_port})
        receipt.check(f"{self.label}.server_log_clean",
                      not server_log_problems(self.server_log) and not server_log_problems(self.access_log),
                      {"server": server_log_problems(self.server_log),
                       "access": server_log_problems(self.access_log)})
        import logging
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                if isinstance(handler, logging.FileHandler) \
                        and Path(handler.baseFilename) == self.access_log:
                    logger.removeHandler(handler)
                    handler.close()
        logging.getLogger("uvicorn.access").handlers = []


@contextmanager
def fixture(label: str, *, receipt: Receipt, mode: str = "local", overrides: dict | None = None):
    built = None
    tmp = None
    try:
        built = AgentFixture(label, mode=mode, overrides=overrides)
        tmp = built.tmp
        yield built.build()
    finally:
        if built is not None:
            built.close(receipt)
        import gc
        import shutil
        gc.collect()
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
            receipt.check(f"{label}.temp_dir_removed", not tmp.exists(), {"tmp": str(tmp)})


# -------------------------------------------------------------------------------------- page API

ACTIVE: dict = {}


def start(name: str) -> Receipt:
    """Begin a scenario receipt that a mid-scenario failure can still report."""
    receipt = Receipt(name)
    ACTIVE["current"] = receipt
    ACTIVE["name"] = name
    return receipt


def watch_posts(page, sink: list) -> None:
    """Record the exact request bodies and idempotency keys this page actually sent."""
    def handler(request):
        if request.method == "POST" and request.url.endswith("/requests"):
            sink.append({"url": request.url, "key": request.headers.get("idempotency-key"),
                         "body": json.loads(request.post_data or "{}")})
    page.on("request", handler)


def tailscale_identity(page, login: str) -> None:
    """Serve stand-in identity selection; a browser cannot choose its own Host header."""
    def handler(route):
        route.continue_(headers={**route.request.headers, "x-qa-actor": login})
    page.route("**/*", handler)


def open_form(page, fx: AgentFixture, workspace: str = "QA Shared") -> None:
    page.goto(fx.origin, wait_until="domcontentloaded")
    page.locator("select#workspace").wait_for(timeout=20000)
    page.locator("select#workspace").select_option(label=workspace)
    page.locator(".experiment-panel").wait_for(timeout=20000)
    if page.locator(".requests-box").get_attribute("open") is None:
        page.locator(".requests-box summary").click()
    page.locator("#ask").wait_for(timeout=20000)


def select_agent(page, choice: str) -> None:
    page.select_option(AGENT_SELECT, choice)


def submit(page, *, text: str, minutes: int, choice: str = "save") -> None:
    page.fill("#ask", text)
    page.fill(MINUTES_INPUT, str(minutes))
    select_agent(page, choice)
    page.click(SUBMIT)


def reopen_requests(page) -> None:
    """Returning to the Experiments section collapses the requests box: open it and wait for the form."""
    if page.locator(".requests-box").get_attribute("open") is None:
        page.locator(".requests-box summary").click()
    page.locator("#ask").wait_for(timeout=20000)


def wait_text(page, selector: str, needle: str, timeout: float = 15000) -> str:
    deadline = time.monotonic() + timeout / 1000
    text = ""
    while time.monotonic() < deadline:
        locator = page.locator(selector)
        if locator.count():
            text = locator.first.inner_text()
            if needle in text:
                return text
        page.wait_for_timeout(100)
    return text


def hint(page) -> str:
    return page.locator(HINT).first.inner_text()


def shot(browser: Browser, receipt: Receipt, page, name: str, size: tuple[int, int]) -> None:
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.wait_for_timeout(120)
    row = browser.shot(page, f"{name}-{size[0]}x{size[1]}.png", width=size[0], height=size[1])
    receipt.check(f"shot.{name}.{size[0]}", row["size"] == size and row["bytes"] > 20000, row)


def pill_text(page) -> str:
    return page.locator(PILL, has_text="Agent profile").first.inner_text()


def external_hosts(browser) -> list[str]:
    """Every host this page really talked to except the loopback fixture itself."""
    hosts = {re.sub(r"^https?://", "", row["url"]).split("/")[0] for row in browser.request_log}
    return sorted(host for host in hosts if not host.startswith("127.0.0.1:"))


def layout_checks(receipt: Receipt, page, prefix: str) -> None:
    receipt.check(f"{prefix}.no_horizontal_overflow",
                  horizontal_overflow(page)["scroll"] <= horizontal_overflow(page)["client"] + 1,
                  horizontal_overflow(page))
    receipt.check(f"{prefix}.no_nan_or_undefined", no_nan_or_undefined(page) == {"nan": False,
                                                                               "undefined": False},
                  no_nan_or_undefined(page))
    sizes = page.evaluate("""() => {
        const pick = ['.ask-form select', '.ask-form input', '.ask-form .muted', '.ask-form button'];
        const out = {};
        for (const selector of pick) {
            const node = document.querySelector(selector);
            if (!node) { out[selector] = null; continue; }
            const style = getComputedStyle(node), box = node.getBoundingClientRect();
            out[selector] = {px: parseFloat(style.fontSize), width: Math.round(box.width),
                             height: Math.round(box.height), right: Math.round(box.right),
                             viewport: document.documentElement.clientWidth};
        }
        return out;
    }""")
    readable = all(item and item["px"] >= 10 and item["width"] > 40 and item["height"] >= 12
                   and item["right"] <= item["viewport"] for item in sizes.values())
    receipt.check(f"{prefix}.controls_readable_in_viewport", readable, sizes)


def server_statuses(receipt: Receipt, fx: AgentFixture, prefix: str, *, allowed: tuple = ()) -> None:
    entries = access_entries(fx.access_log)
    bad = bad_statuses(entries, allowed=allowed)
    receipt.check(f"{prefix}.no_unexpected_status", not bad, {"bad": bad[:6], "total": len(entries)})


def receipts_rows(fx: AgentFixture) -> list[dict]:
    return _receipt_lines(fx.receipts)


def raw_pins(paths=PINNED_SOURCES) -> dict:
    """Raw file facts for every pinned path: byte size, line endings and sha256 of the exact bytes."""
    import hashlib
    facts = {}
    for name in paths:
        data = (ROOT / name).read_bytes()
        facts[name] = {"bytes": len(data), "lf": data.count(10), "cr": data.count(13),
                       "sha256": hashlib.sha256(data).hexdigest()}
    return facts


def health_url(fx: AgentFixture, workspace_id: str) -> str:
    """The exact coordinator-owner-only read the Settings health panel makes."""
    return f"{fx.origin}/v1/workspaces/{workspace_id}/health"


def browser_profile_dirs() -> set[str]:
    """Owned Chromium profile directories, so a leaked one fails this run instead of passing."""
    return {path.name for path in Path(tempfile.gettempdir()).glob("cp2-chrome-profile-*")}


# -------------------------------------------------------------------------------------- scenarios

def scenario_owner_choice(shots: Path) -> Receipt:
    """The owner picks the neutral save or the coordinator agent, and both are really persisted."""
    receipt = start("owner_choice")
    posts: list[dict] = []
    with fixture("owner-choice", receipt=receipt,
                 overrides={"agent_cli_max_minutes": 7, "agent_cli_max_repairs": 1}) as fx:
        receipt.evidence["fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            watch_posts(page, posts)
            open_form(page, fx)
            options = page.locator(f"{AGENT_SELECT} option")
            labels = [options.nth(index).inner_text() for index in range(options.count())]
            receipt.equal("agent_options", labels,
                          ["Save request only", "Use coordinator agent · team-cli · cap 7 min / 1 repairs"])
            receipt.equal("shared_option_enabled_for_owner",
                          option_disabled(page, f"{AGENT_SELECT} option[value=shared]"), False)
            receipt.equal("budget_max_is_the_real_cap", page.get_attribute(MINUTES_INPUT, "max"), "7")
            receipt.equal("budget_default_clamped_to_cap", page.input_value(MINUTES_INPUT), "5")
            receipt.equal("hint_neutral", hint(page),
                          "Saves only · the coordinator agent stays available for the owner.")
            layout_checks(receipt, page, "neutral")
            shot(browser, receipt, page, "owner-neutral", SIZES[0])

            page.fill("#ask", "queue a bounded local experiment")
            select_agent(page, "shared")
            receipt.equal("hint_shared", hint(page), "Uses team-cli · propose only · 0 repairs")
            receipt.check("shared_state_visible", page.locator(SUBMIT).is_enabled())
            layout_checks(receipt, page, "shared")
            for size in SIZES:
                shot(browser, receipt, page, "owner-shared", size)
            page.fill(MINUTES_INPUT, "3")
            page.click(SUBMIT)
            receipt.check("shared_row_rendered",
                          dq.appears(page, ".request-row", has_text="agent profile team-cli"))
            shared_rows = fx.requests(fx.workspaces["shared"])
            receipt.equal("shared_rows_persisted", len(shared_rows), 1)
            receipt.equal("shared_row_profile", shared_rows[0]["agent_profile"], "team-cli")
            receipt.equal("shared_row_runtime_kind", shared_rows[0]["runtime_kind"], "cli")
            # Choosing the resolved profile satisfies the runtime-authorization gate; the pinned
            # baseline, dataset and evaluation are still the owner's to supply, so the request waits.
            receipt.equal("shared_row_status", shared_rows[0]["status"], "WAITING_USER")
            receipt.check("shared_row_authorization_satisfied",
                          "installed_cli_or_runtime_authorization"
                          not in (shared_rows[0]["missing_items"] or [])
                          and "agent_profile" not in (shared_rows[0]["missing_items"] or []),
                          shared_rows[0]["missing_items"])
            receipt.check("shared_row_still_needs_pins",
                          {"baseline", "dataset", "evaluation"}
                          <= set(shared_rows[0]["missing_items"] or []), shared_rows[0]["missing_items"])
            receipt.equal("shared_started_no_run", len(fx.runs(fx.workspaces["shared"])), 0)

            page.wait_for_timeout(150)
            submit(page, text="plain idea the owner keeps for later", minutes=4)
            receipt.check("neutral_row_rendered",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            rows = fx.requests(fx.workspaces["shared"])
            neutral = [row for row in rows if row["agent_profile"] == ""][0]
            receipt.equal("neutral_status", neutral["status"], "WAITING_USER")
            receipt.check("neutral_required_action_persisted",
                          bool((neutral["required_action"] or "").strip()), neutral["required_action"])
            receipt.check("neutral_missing_authorization",
                          "installed_cli_or_runtime_authorization" in (neutral["missing_items"] or []),
                          neutral["missing_items"])
            receipt.equal("neutral_rows_total", len(rows), 2)
            receipt.equal("neutral_started_no_run", len(fx.runs(fx.workspaces["shared"])), 0)
            page.wait_for_timeout(150)
            for size in SIZES:
                shot(browser, receipt, page, "owner-both-rows", size)

            receipt.equal("posted_bodies", [(item["body"]["agent_profile"], item["body"]["runtime_kind"],
                                             item["body"]["budget"], item["body"]["autonomy"])
                                            for item in posts],
                          [("team-cli", "cli", {"max_minutes": 3, "max_repair_attempts": 0}, "propose_only"),
                           ("", "", {"max_minutes": 4, "max_repair_attempts": 0}, "propose_only")])
            receipt.check("distinct_keys_per_distinct_body",
                          len({item["key"] for item in posts}) == 2 and all(item["key"] for item in posts),
                          [item["key"] for item in posts])
            receipt.equal("stored_keys_match_posted", sorted(row["key"] for row in rows),
                          sorted(item["key"] for item in posts))
            # A GUI save never launches the runtime by itself: the pinned baseline, dataset and
            # evaluation are still missing, so no child process may exist. The real fixture run for a
            # fully pinned request is proven in tests/test_me_runtime_descriptor.py.
            receipt.equal("no_fixture_child_from_gui_save", len(receipts_rows(fx)), 0)
            receipt.equal("no_external_hosts", external_hosts(browser), [])
            layout_checks(receipt, page, "final")
            server_statuses(receipt, fx, "owner_choice")
            receipt.check("no_console_errors", browser.console_errors == [], browser.console_errors[:4])
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    return receipt


def scenario_caps_error_and_retry(shots: Path) -> Receipt:
    """The real cap bounds the input, an over-cap entry is refused in place, and a retry is one intent."""
    receipt = start("caps_error_retry")
    posts: list[dict] = []
    with fixture("caps-retry", receipt=receipt,
                 overrides={"agent_cli_max_minutes": 2, "agent_cli_max_repairs": 0}) as fx:
        receipt.evidence["fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            watch_posts(page, posts)
            open_form(page, fx)
            receipt.equal("budget_max_is_the_real_cap", page.get_attribute(MINUTES_INPUT, "max"), "2")
            page.fill("#ask", "bounded idea")
            page.fill(MINUTES_INPUT, "5")
            over_cap = wait_text(page, OVER_CAP, "Cap is 2 minutes")
            receipt.check("over_cap_inline_error", "Cap is 2 minutes" in over_cap, over_cap)
            receipt.equal("over_cap_disables_submit", page.locator(SUBMIT).is_disabled(), True)
            receipt.equal("over_cap_keeps_typed_value", page.input_value(MINUTES_INPUT), "5")
            for size in SIZES:
                shot(browser, receipt, page, "over-cap", size)

            page.fill(MINUTES_INPUT, "2")
            receipt.check("over_cap_error_cleared",
                          dq.disappears(page, OVER_CAP, timeout=4000), page.locator(OVER_CAP).count())
            receipt.check("submit_re_enabled", page.locator(SUBMIT).is_enabled())
            # One bounded server-side failure: the intent must stay retryable under its own key.
            fx.app.fault = {"method": "POST", "suffix": "/requests", "times": 3, "status": 500,
                            "message": "QA injected failure"}
            page.click(SUBMIT)
            failure = wait_text(page, ERROR, "QA injected failure")
            receipt.check("failure_surfaced", "QA injected failure" in failure, failure)
            receipt.equal("draft_preserved_after_failure", page.input_value("#ask"), "bounded idea")
            receipt.check("submit_usable_after_failure", page.locator(SUBMIT).is_enabled())

            page.click(SUBMIT)
            wait_text(page, ERROR, "QA injected failure")
            # Away and back: the same untouched body must keep its key instead of opening a new intent.
            goto_section(page, "Resources")
            goto_section(page, "Experiments")
            page.locator(".requests-box summary").click()
            page.locator("#ask").wait_for(timeout=20000)
            receipt.equal("draft_survives_navigation", page.input_value("#ask"), "bounded idea")
            receipt.equal("minutes_survive_navigation", page.input_value(MINUTES_INPUT), "2")
            page.click(SUBMIT)
            wait_text(page, ERROR, "QA injected failure")
            receipt.equal("same_key_for_retry", len({item["key"] for item in posts}), 1)
            receipt.equal("key_present", all(item["key"] for item in posts), True)
            receipt.equal("no_row_while_failing", len(fx.requests(fx.workspaces["shared"])), 0)

            fx.app.fault = None
            page.click(SUBMIT)
            receipt.check("row_after_recovery",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            rows = fx.requests(fx.workspaces["shared"])
            receipt.equal("one_row_only", len(rows), 1)
            receipt.equal("row_key_is_the_retried_key", rows[0]["key"], posts[0]["key"])
            receipt.equal("row_status", rows[0]["status"], "WAITING_USER")

            # A descriptor change must never rewrite a number the user typed, but it is still policy.
            def tighten(route):
                body = json.loads(route.fetch().body())
                body["runtime"] = {**body["runtime"], "max_minutes": 1}
                route.fulfill(json=body)

            page.route("**/v1/me", tighten)
            page.locator("button[aria-label='Dismiss']").first.click() if page.locator(
                "button[aria-label='Dismiss']").count() else None
            goto_section(page, "Resources")
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(600)
            goto_section(page, "Experiments")
            page.locator(".requests-box summary").click()
            page.locator("#ask").wait_for(timeout=20000)
            receipt.equal("typed_minutes_never_rewritten", page.input_value(MINUTES_INPUT), "2")
            tightened = wait_text(page, OVER_CAP, "Cap is 1 minutes", timeout=6000)
            receipt.check("new_cap_enforced_in_place", "Cap is 1 minutes" in tightened, tightened)
            for size in SIZES:
                shot(browser, receipt, page, "cap-changed", size)
            layout_checks(receipt, page, "final")
            server_statuses(receipt, fx, "caps_retry",
                            allowed=(("/requests", 500),))
            receipt.equal("no_external_hosts", external_hosts(browser), [])
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    return receipt


def scenario_member_and_viewer(shots: Path) -> Receipt:
    """A member never gets the shared profile offered and a viewer can never submit at all."""
    receipt = start("member_viewer")
    with fixture("member-viewer", receipt=receipt, mode="tailscale") as fx:
        receipt.evidence["fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            member_posts: list[dict] = []
            owner = browser.page(width=1366, height=900)
            tailscale_identity(owner, COORDINATOR)
            open_form(owner, fx)
            receipt.equal("owner_shared_option_enabled",
                          option_disabled(owner, f"{AGENT_SELECT} option[value=shared]"), False)

            member = browser.page(width=1366, height=900)
            tailscale_identity(member, MEMBER)
            watch_posts(member, member_posts)
            non_owner_console: list[dict] = []
            member.on("console", lambda message: non_owner_console.append(
                {"text": message.text, "url": (message.location or {}).get("url", "")})
                if message.type == "error" else None)
            open_form(member, fx)
            receipt.equal("member_sees_shared_option",
                          member.locator(f"{AGENT_SELECT} option[value=shared]").count(), 1)
            receipt.equal("member_option_disabled",
                          option_disabled(member, f"{AGENT_SELECT} option[value=shared]"), True)
            receipt.equal("member_cannot_select_shared", member.input_value(AGENT_SELECT), "save")
            receipt.equal("member_hint", hint(member),
                          "Saves only · using the coordinator agent is coordinator-owner only here.")
            goto_section(member, "Settings")
            receipt.equal("member_pill", pill_text(member),
                          "Agent profile\nteam-cli · cap 5 min / 0 repairs · coordinator owner only")
            goto_section(member, "Experiments")
            member.locator(".requests-box summary").click()
            submit(member, text="member saves a neutral idea", minutes=4)
            rendered = dq.appears(member, ".request-row", has_text="no agent selected")
            alert = (member.locator(ERROR).first.inner_text()
                     if member.locator(ERROR).count() else "")
            receipt.check("member_neutral_row", rendered and not alert,
                          {"rendered": rendered, "alert": alert, "posts": len(member_posts),
                           "access": access_entries(fx.access_log)[-4:]})
            receipt.equal("member_posted_neutral_only",
                          [(item["body"]["agent_profile"], item["body"]["runtime_kind"])
                           for item in member_posts], [("", "")])
            member_rows = fx.requests(fx.workspaces["shared"])
            receipt.equal("member_row_profile", member_rows[0]["agent_profile"], "")
            receipt.equal("member_row_status", member_rows[0]["status"], "WAITING_USER")
            for size in SIZES:
                shot(browser, receipt, member, "member-neutral", size)

            viewer = browser.page(width=1366, height=900)
            tailscale_identity(viewer, VIEWER)
            viewer_posts: list[dict] = []
            watch_posts(viewer, viewer_posts)
            viewer.on("console", lambda message: non_owner_console.append(
                {"text": message.text, "url": (message.location or {}).get("url", "")})
                if message.type == "error" else None)
            open_form(viewer, fx)
            receipt.equal("viewer_readonly_hint",
                          viewer.locator(".ask-form small.muted").last.inner_text().strip(),
                          "Your workspace role is read-only, so a request cannot be saved here.")
            viewer.fill("#ask", "viewer attempt")
            receipt.equal("viewer_submit_disabled", viewer.locator(SUBMIT).is_disabled(), True)
            goto_section(viewer, "Settings")
            receipt.equal("viewer_pill", pill_text(viewer),
                          "Agent profile\nteam-cli · cap 5 min / 0 repairs · coordinator owner only")
            goto_section(viewer, "Experiments")
            viewer.locator(".requests-box summary").click()
            for size in SIZES:
                shot(browser, receipt, viewer, "viewer-readonly", size)
            receipt.equal("viewer_sent_nothing", viewer_posts, [])
            receipt.equal("owner_viewer_option_still_enabled",
                          option_disabled(owner, f"{AGENT_SELECT} option[value=shared]"), False)
            layout_checks(receipt, viewer, "viewer")
            # The Settings health panel reads the coordinator-owner-only workspace health route, so
            # each non-owner Settings visit earns exactly that one 403 and nothing else in either
            # page may log an error. The assertion names the exact route, not any 403.
            expected_health = health_url(fx, fx.workspaces["shared"])
            receipt.check("non_owner_console_only_the_owner_only_health_route",
                          len(non_owner_console) == 2
                          and all(item["url"] == expected_health and "403" in item["text"]
                                  for item in non_owner_console),
                          {"expected": expected_health, "console": non_owner_console})
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
            health_path = f"/v1/workspaces/{fx.workspaces['shared']}/health"
            receipt.equal("non_owner_health_403_is_the_only_allowed_status",
                          [entry["path"] for entry in bad_statuses(
                              access_entries(fx.access_log),
                              allowed=((f"/v1/workspaces/{fx.workspaces['shared']}/health", 403),))], [])
            receipt.equal("non_owner_health_reads_are_two",
                          len([entry for entry in access_entries(fx.access_log)
                               if entry["path"] == health_path]), 2)
            receipt.equal("no_external_hosts", external_hosts(browser), [])

            shared = {"text": "shared attempt", "task_kind": "EDA", "agent_profile": "team-cli",
                      "runtime_kind": "cli"}
            refused = dq.http_json(fx.origin, f"/v1/workspaces/{fx.workspaces['shared']}/requests",
                                   method="POST", body=shared,
                                   headers={"X-QA-Actor": MEMBER,
                                            "Idempotency-Key": "member-shared-refused"})
            receipt.equal("member_shared_refused", refused[0], 403)
    return receipt


def scenario_descriptor_states(shots: Path) -> Receipt:
    """Disabled, enabled-but-unresolved and missing descriptors each say exactly what they know."""
    receipt = start("descriptor_states")
    with fixture("disabled", receipt=receipt,
                 overrides={"agent_cli_enabled": False, "agent_cli_executable": "",
                            "agent_cli_args": ()}) as fx:
        receipt.evidence["disabled_fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            open_form(page, fx)
            receipt.equal("disabled_options", page.locator(f"{AGENT_SELECT} option").count(), 1)
            receipt.equal("disabled_hint", hint(page),
                          "Saves only · no local agent profile is enabled by the coordinator.")
            goto_section(page, "Settings")
            receipt.equal("disabled_pill", pill_text(page),
                          "Agent profile\nNot enabled")
            goto_section(page, "Experiments")
            page.locator(".requests-box summary").click()
            submit(page, text="neutral while disabled", minutes=4)
            receipt.check("disabled_neutral_row",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            for size in SIZES:
                shot(browser, receipt, page, "disabled", size)
            receipt.equal("disabled_row_status",
                          fx.requests(fx.workspaces["shared"])[0]["status"], "WAITING_USER")
            layout_checks(receipt, page, "disabled")
    with fixture("missing-executable", receipt=receipt,
                 overrides={"agent_cli_executable": str(Path(tempfile.gettempdir()) / "qa-absent-agent.exe")}) as fx:
        receipt.evidence["unresolved_fixture"] = fx.evidence()
        with Browser(shots) as browser:
            page = browser.page(width=1366, height=900)
            open_form(page, fx)
            receipt.equal("unresolved_options", page.locator(f"{AGENT_SELECT} option").count(), 1)
            receipt.equal("unresolved_hint", hint(page),
                          "Saves only · a profile is enabled but no executable resolved on the coordinator.")
            goto_section(page, "Settings")
            receipt.equal("unresolved_pill", pill_text(page),
                          "Agent profile\nEnabled · no executable resolved")
            goto_section(page, "Experiments")
            page.locator(".requests-box summary").click()
            submit(page, text="neutral while unresolved", minutes=4)
            receipt.check("unresolved_neutral_row",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            for size in SIZES:
                shot(browser, receipt, page, "unresolved", size)
            receipt.equal("unresolved_row_status",
                          fx.requests(fx.workspaces["shared"])[0]["status"], "WAITING_USER")
            layout_checks(receipt, page, "unresolved")
    with fixture("missing-descriptor", receipt=receipt) as fx:
        receipt.evidence["missing_descriptor_fixture"] = fx.evidence()
        with Browser(shots) as browser:
            page = browser.page(width=1366, height=900)

            def strip_descriptor(route):
                body = json.loads(route.fetch().body())
                body.pop("runtime", None)
                route.fulfill(json=body)

            page.route("**/v1/me", strip_descriptor)
            open_form(page, fx)
            receipt.equal("missing_descriptor_options",
                          page.locator(f"{AGENT_SELECT} option").count(), 1)
            receipt.equal("missing_descriptor_hint", hint(page),
                          "Saves only · the coordinator runtime descriptor could not be read; refresh to retry.")
            goto_section(page, "Settings")
            receipt.equal("missing_descriptor_pill", pill_text(page),
                          "Agent profile\nDescriptor unavailable · refresh")
            goto_section(page, "Experiments")
            page.locator(".requests-box summary").click()
            submit(page, text="neutral without a descriptor", minutes=4)
            receipt.check("missing_descriptor_neutral_row",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            for size in SIZES:
                shot(browser, receipt, page, "missing-descriptor", size)
            receipt.equal("missing_descriptor_row_status",
                          fx.requests(fx.workspaces["shared"])[0]["status"], "WAITING_USER")
            layout_checks(receipt, page, "missing_descriptor")
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    # A descriptor that resolves a profile but publishes caps the shared choice cannot rely on must
    # offer no shared runtime, while a neutral save stays available on the server's own policy.
    with fixture("malformed-caps", receipt=receipt,
                 overrides={"agent_cli_max_minutes": 7, "agent_cli_max_repairs": 1}) as fx:
        receipt.evidence["malformed_caps_fixture"] = fx.evidence()
        with Browser(shots) as browser:
            page = browser.page(width=1366, height=900)
            state = {"patch": None}

            def rewritten_descriptor(route):
                if state["patch"] is None:
                    route.continue_()
                    return
                body = json.loads(route.fetch().body())
                body["runtime"].update(state["patch"])
                route.fulfill(json=body)

            page.route("**/v1/me", rewritten_descriptor)
            open_form(page, fx)
            receipt.equal("malformed_caps_baseline_offers_shared",
                          page.locator(f"{AGENT_SELECT} option[value=shared]").count(), 1)
            receipt.equal("malformed_caps_baseline_budget_max",
                          page.get_attribute(MINUTES_INPUT, "max"), "7")
            variants = {"max_minutes_missing": {"max_minutes": None},
                        "max_minutes_fractional": {"max_minutes": 3.5},
                        "max_minutes_zero": {"max_minutes": 0},
                        "max_minutes_text": {"max_minutes": "7"},
                        "max_repairs_missing": {"max_repairs": None},
                        "max_repairs_negative": {"max_repairs": -1},
                        "authority_not_boolean": {"owner_allowed": "true"}}
            unusable = "Saves only · the coordinator runtime descriptor is not usable; refresh to retry."
            for name, patch in variants.items():
                state["patch"] = patch
                page.locator(".top-actions button").first.click()
                page.wait_for_timeout(500)
                receipt.equal(f"malformed_caps_{name}_no_shared_option",
                              page.locator(f"{AGENT_SELECT} option[value=shared]").count(), 0)
                receipt.equal(f"malformed_caps_{name}_hint", hint(page), unusable)
                # The budget maximum follows the caps themselves: a malformed cap falls back to the
                # client default, while a well-formed cap stays the real policy even when another
                # field (here the authority flag) is what makes the descriptor unusable.
                receipt.equal(f"malformed_caps_{name}_budget_max",
                              page.get_attribute(MINUTES_INPUT, "max"),
                              "7" if name == "authority_not_boolean" else "120")
                page.fill("#ask", "a draft the malformed descriptor must not discard")
                receipt.check(f"malformed_caps_{name}_neutral_save_stays_available",
                              page.locator(SUBMIT).is_enabled())
            # Recovery, and the preserved choice-switching guard, from the same page.
            state["patch"] = None
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(500)
            receipt.equal("malformed_caps_recovery_restores_shared",
                          page.locator(f"{AGENT_SELECT} option[value=shared]").count(), 1)
            receipt.equal("malformed_caps_recovery_budget_max",
                          page.get_attribute(MINUTES_INPUT, "max"), "7")
            page.fill("#ask", "neutral then shared then neutral")
            select_agent(page, "shared")
            receipt.equal("malformed_caps_switch_to_shared_hint", hint(page),
                          "Uses team-cli · propose only · 0 repairs")
            select_agent(page, "save")
            receipt.equal("malformed_caps_switch_back_to_neutral_hint", hint(page),
                          "Saves only · the coordinator agent stays available for the owner.")
            # Malformed caps again: the server keeps enforcing its own policy for a neutral save, which
            # is the documented fallback -- the client must not invent a cap, and must not escape one.
            state["patch"] = {"max_minutes": None}
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(500)
            submit(page, text="neutral inside the server cap", minutes=4)
            receipt.check("malformed_caps_neutral_row_rendered",
                          dq.appears(page, ".request-row", has_text="neutral inside the server cap"))
            accepted = fx.requests(fx.workspaces["shared"])
            receipt.equal("malformed_caps_neutral_row_accepted_by_the_server_policy", len(accepted), 1)
            receipt.equal("malformed_caps_neutral_row_status", accepted[-1]["status"], "WAITING_USER")
            submit(page, text="neutral over the server cap", minutes=9)
            refusal = wait_text(page, ERROR, "time budget cap", timeout=10000)
            receipt.check("malformed_caps_server_still_refuses_over_cap",
                          "time budget cap" in refusal, refusal)
            receipt.equal("malformed_caps_over_cap_wrote_no_row",
                          len(fx.requests(fx.workspaces["shared"])), 1)
            for size in SIZES:
                shot(browser, receipt, page, "malformed-caps", size)
            layout_checks(receipt, page, "malformed_caps")
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    return receipt


def wait_request_row(fx: AgentFixture, workspace_id: str, key: str, timeout: float = 8.0) -> dict | None:
    """Wait until the row carrying this exact idempotency key exists, then return it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for row in fx.requests(workspace_id):
            if row["key"] == key:
                return row
        time.sleep(0.1)
    return None


def wait_posts(posts: list, count: int, timeout: float = 8000) -> list:
    """Wait until this page has really sent `count` request saves, then hand back what it sent."""
    deadline = time.monotonic() + timeout / 1000
    while time.monotonic() < deadline and len(posts) < count:
        time.sleep(0.1)
    return list(posts)


def scenario_stale_response_fence(shots: Path) -> Receipt:
    """A response held across a descriptor, selection, identity or scope move must not relabel."""
    receipt = start("stale_fence")
    draft = "late response draft that must survive"
    selection_draft = "held selection draft that must survive"
    authority_draft = "held shared draft across lost authority"
    identity_calls = {"held": 0}
    with fixture("stale-fence", receipt=receipt,
                 overrides={"agent_cli_max_minutes": 7, "agent_cli_max_repairs": 1}) as fx:
        receipt.evidence["fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            posts: list[dict] = []
            watch_posts(page, posts)
            calls = {"me": 0}

            def later_descriptor(route):
                calls["me"] += 1
                if calls["me"] == 1:
                    route.continue_()
                    return
                body = json.loads(route.fetch().body())
                body["runtime"].update({"profile": None, "kind": None, "configured": False,
                                        "unavailable_reason": "disabled"})
                route.fulfill(json=body)

            page.route("**/v1/me", later_descriptor)
            open_form(page, fx)
            receipt.check("descriptor_present_first",
                          "Use coordinator agent" in page.locator(
                              f"{AGENT_SELECT} option[value=shared]").inner_text())
            page.fill("#ask", draft)
            page.select_option("select[aria-label='Task type']", "EDA")
            # Retention: moving the runtime choice and the task type never touches draft or budget.
            for choice in ("shared", "save", "shared"):
                select_agent(page, choice)
            page.select_option("select[aria-label='Task type']", "Processing")
            receipt.equal("draft_retained_across_choices", page.input_value("#ask"), draft)
            receipt.equal("minutes_retained_across_choices", page.input_value(MINUTES_INPUT), "5")
            page.fill(MINUTES_INPUT, "6")

            # The descriptor is refetched while the save it authorized is still in flight. The held
            # response belongs to the previous runtime: it may persist its own row, but it must not
            # relabel the notice, clear the draft or overwrite the newer descriptor state.
            fx.app.delays["/v1/me"] = 1.5
            fx.app.delays[f"/v1/workspaces/{fx.workspaces['shared']}/requests"] = 3.0
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(250)
            page.click(SUBMIT)
            for _ in range(20):
                if posts:
                    break
                page.wait_for_timeout(100)
            receipt.equal("dispatch_used_the_descriptor_on_screen",
                          (posts[0]["body"]["agent_profile"], posts[0]["body"]["runtime_kind"])
                          if posts else None, ("team-cli", "cli"))
            changed = wait_text(page, HINT, "no local agent profile", timeout=8000)
            receipt.check("newer_descriptor_applied", "no local agent profile" in changed, changed)
            receipt.equal("shared_option_withdrawn", page.locator(f"{AGENT_SELECT} option").count(), 1)
            for _ in range(50):
                if fx.requests(fx.workspaces["shared"]):
                    break
                page.wait_for_timeout(200)
            page.wait_for_timeout(900)
            receipt.equal("late_save_persisted_once", len(fx.requests(fx.workspaces["shared"])), 1)
            receipt.equal("late_save_kept_the_draft", page.input_value("#ask"), draft)
            receipt.equal("late_save_showed_no_notice", page.locator(NOTICE).count(), 0)
            receipt.equal("newer_descriptor_not_overwritten",
                          page.locator(f"{AGENT_SELECT} option").count(), 1)
            for size in SIZES:
                shot(browser, receipt, page, "stale-fence", size)
            layout_checks(receipt, page, "stale_fence")

            # With the descriptor stable, the same save reports the profile it was dispatched with.
            page.unroute("**/v1/me")
            fx.app.delays = {}
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(500)
            receipt.equal("descriptor_restored", page.locator(f"{AGENT_SELECT} option").count(), 2)
            page.fill("#ask", "second shared draft")
            select_agent(page, "shared")
            page.click(SUBMIT)
            notice = wait_text(page, NOTICE, "team-cli", timeout=10000)
            receipt.check("notice_names_the_captured_profile", "team-cli" in notice, notice)
            receipt.equal("successful_save_cleared_the_draft", page.input_value("#ask"), "")
            receipt.equal("shared_rows_after_notice", len(fx.requests(fx.workspaces["shared"])), 2)

            # A save held server-side while the workspace changes must never touch the other scope.
            fx.app.delays[f"/v1/workspaces/{fx.workspaces['shared']}/requests"] = 2.0
            page.fill("#ask", "scope fence draft")
            page.click(SUBMIT)
            page.wait_for_timeout(300)
            page.locator("select#workspace").select_option(label="QA Second")
            page.locator(".experiment-panel").wait_for(timeout=20000)
            page.wait_for_timeout(2500)
            fx.app.delays = {}
            receipt.equal("other_scope_untouched", len(fx.requests(fx.workspaces["second"])), 0)
            receipt.equal("original_scope_has_the_row", len(fx.requests(fx.workspaces["shared"])), 3)
            receipt.equal("other_scope_shows_no_notice", page.locator(NOTICE).count(), 0)
            page.locator("select#workspace").select_option(label="QA Shared")
            page.locator(".experiment-panel").wait_for(timeout=20000)
            if page.locator(".requests-box").get_attribute("open") is None:
                page.locator(".requests-box summary").click()
            receipt.check("row_visible_after_reload",
                          dq.appears(page, ".request-row", has_text="scope fence draft"))

            # --- the selection fence: the descriptor never moves, only the user's own choice does ---
            # A save held server-side while the user moves Save -> Shared keeps its row but must not
            # clear the draft or announce the profile the *old* selection used.
            page.fill("#ask", selection_draft)
            page.fill(MINUTES_INPUT, "4")
            select_agent(page, "save")
            fx.app.delays[f"/v1/workspaces/{fx.workspaces['shared']}/requests"] = 2.5
            page.click(SUBMIT)
            seen = wait_posts(posts, 4)
            page.wait_for_timeout(300)
            select_agent(page, "shared")
            shared_hint = wait_text(page, HINT, "Uses team-cli", timeout=5000)
            receipt.check("selection_moved_to_shared_while_save_held", "Uses team-cli" in shared_hint,
                          shared_hint)
            page.wait_for_timeout(2600)
            fx.app.delays = {}
            receipt.equal("held_neutral_posted_the_neutral_body",
                          (seen[3]["body"]["agent_profile"], seen[3]["body"]["runtime_kind"]), ("", ""))
            receipt.check("held_neutral_kept_its_own_key", bool(seen[3]["key"]), seen[3]["key"])
            receipt.equal("held_neutral_kept_the_draft", page.input_value("#ask"), selection_draft)
            receipt.equal("held_neutral_wrote_no_notice", page.locator(NOTICE).count(), 0)
            receipt.equal("held_neutral_row_persisted", len(fx.requests(fx.workspaces["shared"])), 4)
            receipt.check("held_neutral_row_is_in_the_list",
                          dq.appears(page, ".request-row", has_text=selection_draft))

            # The opposite direction, including moving away and back before the response lands: the
            # epoch moves twice, so the held response still may not clear the draft or relabel.
            page.fill("#ask", selection_draft)
            select_agent(page, "shared")
            fx.app.delays[f"/v1/workspaces/{fx.workspaces['shared']}/requests"] = 2.5
            page.click(SUBMIT)
            seen = wait_posts(posts, 5)
            page.wait_for_timeout(300)
            select_agent(page, "save")
            select_agent(page, "shared")
            page.wait_for_timeout(2600)
            fx.app.delays = {}
            receipt.equal("held_shared_posted_the_shared_body",
                          (seen[4]["body"]["agent_profile"], seen[4]["body"]["runtime_kind"]),
                          ("team-cli", "cli"))
            receipt.check("held_shared_key_differs_from_the_neutral_one",
                          seen[4]["key"] and seen[4]["key"] != seen[3]["key"],
                          [seen[3]["key"], seen[4]["key"]])
            receipt.equal("held_shared_kept_the_draft", page.input_value("#ask"), selection_draft)
            receipt.equal("held_shared_wrote_no_notice", page.locator(NOTICE).count(), 0)
            receipt.equal("held_shared_row_persisted", len(fx.requests(fx.workspaces["shared"])), 5)
            stored = fx.requests(fx.workspaces["shared"])
            receipt.equal("stored_profiles_are_the_posted_ones",
                          [(row["text"], row["agent_profile"], row["key"]) for row in stored[-2:]],
                          [(selection_draft, "", seen[3]["key"]),
                           (selection_draft, "team-cli", seen[4]["key"])])
            for size in SIZES:
                shot(browser, receipt, page, "selection-fence", size)
            layout_checks(receipt, page, "selection_fence")

            # --- the identity read: held, single-flighted, and failing closed ---
            identity_calls["held"] = 0

            def counted_identity(route):
                identity_calls["held"] += 1
                route.continue_()

            page.route("**/v1/me", counted_identity)
            refresh_button = ".top-actions button"
            fx.app.delays["/v1/me"] = 1.6                              # one held identity read
            page.locator(refresh_button).first.click()
            page.wait_for_timeout(300)
            receipt.equal("refresh_button_held_during_identity_read",
                          page.locator(refresh_button).first.is_disabled(), True)
            # Force the activation the disabled attribute would swallow, so this proves the in-flight
            # guard itself and not only the attribute: it still must not open a second /v1/me.
            page.evaluate("""() => { const b = document.querySelector('.top-actions button');
                                     b.disabled = false; b.click(); }""")
            page.wait_for_timeout(2200)
            fx.app.delays = {}
            receipt.equal("held_identity_read_is_single_flight", identity_calls["held"], 1)
            receipt.equal("descriptor_still_readable_after_held_identity",
                          page.locator(f"{AGENT_SELECT} option").count(), 2)

            # A descriptor read that fails withdraws shared use at once, even though the previous
            # identity object in memory still carries a configured descriptor.
            page.unroute("**/v1/me")

            def failed_descriptor(route):
                route.fulfill(status=503, json={"error": "QA injected descriptor failure"})

            page.route("**/v1/me", failed_descriptor)
            page.locator(".top-actions button").first.click()
            failed_hint = wait_text(page, HINT, "could not be read", timeout=8000)
            receipt.check("failed_descriptor_withdraws_shared_use",
                          "could not be read" in failed_hint, failed_hint)
            receipt.equal("failed_descriptor_removes_the_shared_option",
                          page.locator(f"{AGENT_SELECT} option[value=shared]").count(), 0)
            goto_section(page, "Settings")
            receipt.equal("failed_descriptor_pill", pill_text(page),
                          "Agent profile\nDescriptor unavailable · refresh")
            goto_section(page, "Experiments")
            reopen_requests(page)
            page.fill("#ask", "neutral while the descriptor is unreadable")
            receipt.check("failed_descriptor_still_allows_a_neutral_save",
                          page.locator(SUBMIT).is_enabled())
            for size in SIZES:
                shot(browser, receipt, page, "descriptor-failure", size)
            page.unroute("**/v1/me")
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(600)
            receipt.equal("descriptor_recovers_after_a_successful_read",
                          page.locator(f"{AGENT_SELECT} option").count(), 2)

            # --- a shared save held across the loss of descriptor authority ---
            # The refresh control is disabled while a save is in flight, so a user cannot refresh during
            # a save; the reachable window is the other order, and it is the one that matters: an
            # explicit refresh the user really takes, whose identity read fails, while a shared save is
            # genuinely in flight and unanswered. The save is released only after the read failed, so the
            # held response lands *after* the authority was withdrawn. It must then behave like any other
            # stale response: its row is real, but it may not clear the draft nor announce a profile the
            # page no longer offers, and a later successful read must not make that stale clear valid.
            hold = {"method": "POST", "times": 1, "hits": 0, "started": threading.Event(),
                    "event": threading.Event(), "max_seconds": 20}
            fx.app.holds[f"/v1/workspaces/{fx.workspaces['shared']}/requests"] = hold
            fx.app.delays["/v1/me"] = 1.5                    # the identity read fails after this delay
            fx.app.fault = {"method": "GET", "suffix": "/v1/me", "times": 1, "status": 503,
                            "message": "QA injected descriptor failure"}
            before = len(posts)
            page.locator(".top-actions button").first.click()          # a real, user-reachable refresh
            page.fill("#ask", authority_draft)
            select_agent(page, "shared")
            page.click(SUBMIT)                               # the save starts inside the failing read
            seen = wait_posts(posts, before + 1)
            receipt.equal("authority_loss_posted_the_shared_body",
                          (seen[before]["body"]["agent_profile"], seen[before]["body"]["runtime_kind"]),
                          ("team-cli", "cli"))
            receipt.check("authority_loss_save_is_really_in_flight", hold["started"].wait(10),
                          {"hits": hold["hits"], "started": hold["started"].is_set()})
            authority_hint = wait_text(page, HINT, "could not be read", timeout=10000)
            failures = [entry for entry in access_entries(fx.access_log)
                        if entry["path"] == "/v1/me" and entry["status"] == 503]
            receipt.equal("authority_loss_failed_read_really_ran_on_the_server", len(failures), 1)
            receipt.check("authority_loss_withdrew_shared_use_while_the_save_was_held",
                          "could not be read" in authority_hint
                          and page.locator(f"{AGENT_SELECT} option[value=shared]").count() == 0,
                          {"hint": authority_hint, "held": seen[before]["key"]})
            # Still unanswered: the window under test is a real one, and the draft is untouched by the
            # failed read itself (so a later clear can only have come from the released save).
            receipt.equal("authority_loss_row_not_persisted_while_the_read_failed",
                          len(fx.requests(fx.workspaces["shared"])), 5)
            receipt.equal("authority_loss_draft_survives_the_failed_read_itself",
                          page.input_value("#ask"), authority_draft)
            receipt.equal("authority_loss_no_notice_during_the_failed_read",
                          page.locator(NOTICE).count(), 0)
            hold["event"].set()                                          # release the held save
            receipt.equal("authority_loss_kept_the_draft", page.input_value("#ask"), authority_draft)
            receipt.equal("authority_loss_wrote_no_notice", page.locator(NOTICE).count(), 0)
            receipt.check("authority_loss_notice_text_is_empty",
                          page.locator(NOTICE).count() == 0
                          or page.locator(NOTICE).first.inner_text().strip() == "",
                          page.locator(NOTICE).first.inner_text()
                          if page.locator(NOTICE).count() else "")
            released = wait_request_row(fx, fx.workspaces["shared"], seen[before]["key"])
            receipt.check("authority_loss_released_save_persisted_its_row", released is not None,
                          {"key": seen[before]["key"]})
            receipt.equal("authority_loss_row_kept_its_profile_and_key",
                          (released or {}).get("agent_profile"), "team-cli")
            receipt.equal("authority_loss_row_is_the_only_new_one",
                          len(fx.requests(fx.workspaces["shared"])), 6)
            receipt.check("authority_loss_row_is_in_the_list",
                          dq.appears(page, ".request-row", has_text=authority_draft))
            for size in SIZES:
                shot(browser, receipt, page, "authority-loss", size)
            layout_checks(receipt, page, "authority_loss")
            # Recovery: a later successful read brings the choice back but cannot rewind the fence, so
            # the draft the stale response could not clear is still there afterwards.
            fx.app.delays = {}
            fx.app.holds = {}
            page.locator(".top-actions button").first.click()
            page.wait_for_timeout(700)
            receipt.equal("authority_recovery_restores_the_shared_option",
                          page.locator(f"{AGENT_SELECT} option[value=shared]").count(), 1)
            receipt.equal("authority_recovery_cannot_clear_retroactively",
                          page.input_value("#ask"), authority_draft)
            receipt.equal("authority_recovery_writes_no_notice", page.locator(NOTICE).count(), 0)
            for size in SIZES:
                shot(browser, receipt, page, "authority-loss", size)
            layout_checks(receipt, page, "authority_loss")
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    return receipt


def scenario_key_map_bound(shots: Path) -> Receipt:
    """Unknown intents are kept, never evicted: the bound refuses a new one but keeps every old key."""
    receipt = start("key_map_bound")
    posts: list[dict] = []
    with fixture("key-bound", receipt=receipt,
                 overrides={"agent_cli_max_minutes": 2, "agent_cli_max_repairs": 0}) as fx:
        receipt.evidence["fixture"] = fx.evidence()
        with Browser(shots) as browser:
            receipt.evidence["browser"] = browser.receipt
            page = browser.page(width=1366, height=900)
            watch_posts(page, posts)
            open_form(page, fx)
            fx.app.fault = {"method": "POST", "suffix": "/requests", "times": 99, "status": 500,
                            "message": "QA injected failure"}
            for index in range(12):
                submit(page, text=f"unsaved intent number {index}", minutes=2)
                wait_text(page, ERROR, "QA injected failure", timeout=10000)
            receipt.equal("twelve_distinct_unknown_keys", len({item["key"] for item in posts}), 12)
            receipt.equal("no_rows_while_failing", len(fx.requests(fx.workspaces["shared"])), 0)
            submit(page, text="thirteenth distinct intent", minutes=2)
            refusal = wait_text(page, REFUSAL, "too many unsaved request intents", timeout=6000)
            receipt.check("bound_refuses_new_intent", "too many unsaved request intents" in refusal, refusal)
            receipt.equal("refused_intent_sent_nothing", len(posts), 12)
            receipt.equal("refused_intent_created_no_row",
                          len(fx.requests(fx.workspaces["shared"])), 0)
            receipt.equal("draft_kept_for_the_refused_intent",
                          page.input_value("#ask"), "thirteenth distinct intent")
            for size in SIZES:
                shot(browser, receipt, page, "key-bound-refusal", size)
            # A known intent is still retryable at the bound, under its own original key.
            page.fill("#ask", "unsaved intent number 0")
            page.click(SUBMIT)
            wait_text(page, ERROR, "QA injected failure", timeout=10000)
            receipt.equal("known_intent_retried", len(posts), 13)
            receipt.equal("known_intent_kept_its_key", posts[-1]["key"], posts[0]["key"])
            page.fill("#ask", "unsaved intent number 11")
            page.click(SUBMIT)
            wait_text(page, ERROR, "QA injected failure", timeout=10000)
            receipt.equal("last_key_never_evicted", posts[-1]["key"], posts[11]["key"])
            fx.app.fault = None
            page.click(SUBMIT)
            receipt.check("known_intent_eventually_saved",
                          dq.appears(page, ".request-row", has_text="no agent selected"))
            rows = fx.requests(fx.workspaces["shared"])
            receipt.equal("exactly_one_row_saved", len(rows), 1)
            receipt.equal("saved_row_key", rows[0]["key"], posts[11]["key"])
            layout_checks(receipt, page, "key_bound")
            server_statuses(receipt, fx, "key_bound", allowed=(("/requests", 500),))
            receipt.check("no_page_errors", browser.page_errors == [], browser.page_errors[:4])
    return receipt


SCENARIOS = {"owner_choice": scenario_owner_choice, "caps_error_retry": scenario_caps_error_and_retry,
             "member_viewer": scenario_member_and_viewer, "descriptor_states": scenario_descriptor_states,
             "stale_fence": scenario_stale_response_fence, "key_map_bound": scenario_key_map_bound}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", default=str(DEFAULT_SHOTS))
    parser.add_argument("--only", action="append", choices=sorted(SCENARIOS))
    args = parser.parse_args(argv)
    shots_dir = Path(args.shots)
    shots_dir.mkdir(parents=True, exist_ok=True)
    report = {"shots": str(shots_dir), "git": git_head(), "sources": source_hashes(),
              "pins": {name: (sha256_file(ROOT / name) if (ROOT / name).is_file() else "MISSING")
                       for name in PINNED_SOURCES},
              "pin_facts": raw_pins(),
              "dist": {str(path.relative_to(DIST)): sha256_file(path)
                       for path in sorted(DIST.rglob("*")) if path.is_file()},
              "scenarios": []}
    try:
        dq._assert_no_process_kill_code()
        if not (DIST / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(DIST)})
        profiles_before = browser_profile_dirs()
        for name in (args.only or list(SCENARIOS)):
            started = time.time()
            try:
                entry = SCENARIOS[name](shots_dir).as_dict()
            except Exception as exc:                       # partial checks are still evidence
                import traceback
                entry = ACTIVE.get("current", Receipt(name)).as_dict() if ACTIVE.get("name") == name \
                    else Receipt(name).as_dict()
                entry["failed"] = max(entry["failed"], 1)
                entry["checks"] = [*entry["checks"], {"name": "scenario_completed", "ok": False,
                                                      "detail": {"type": type(exc).__name__,
                                                                 "message": str(exc)}}]
                report.setdefault("scenario_tracebacks", {})[name] = traceback.format_exc()
            entry["seconds"] = round(time.time() - started, 1)
            report["scenarios"].append(entry)
            print(f"[{name}] {entry['passed']} passed, {entry['failed']} failed ({entry['seconds']}s)",
                  flush=True)
    except QAError as exc:
        report["qa_error"] = {"category": exc.category, "receipt": exc.receipt}
    except Exception as exc:                                   # noqa: BLE001 - report, never swallow
        import traceback
        report["unexpected_error"] = {"type": type(exc).__name__, "message": str(exc),
                                      "traceback": traceback.format_exc()}
    failures = sum(item["failed"] for item in report["scenarios"])
    report["screenshots"] = [{"name": item.name, "bytes": item.stat().st_size, "size": png_size(item)}
                             for item in sorted(shots_dir.glob("*.png"))]
    browser_receipts = [item["evidence"]["browser"] for item in report["scenarios"]
                        if item["evidence"].get("browser")]
    leaked = sorted(browser_profile_dirs() - profiles_before)
    for _attempt in range(12):                    # Chromium can hold the directory open briefly
        if not leaked:
            break
        time.sleep(0.25)
        leaked = sorted(browser_profile_dirs() - profiles_before)
    report["cleanup"] = {"browser_profiles_removed":
                         all(item.get("profile_removed") is True for item in browser_receipts),
                         "browser_receipts": browser_receipts,
                         "new_browser_profile_dirs": leaked,
                         "leftover_qa_dirs": sorted(str(path) for path in
                                                    Path(tempfile.gettempdir()).glob("qa-agent-profile-*"))}
    report["failed_checks"] = [{"scenario": item["scenario"], "check": check["name"],
                                "detail": check["detail"]}
                               for item in report["scenarios"] for check in item["checks"]
                               if not check["ok"]]
    report["result"] = "PASS" if not failures and "qa_error" not in report \
        and "scenario_tracebacks" not in report \
        and "unexpected_error" not in report and len(report["scenarios"]) == len(args.only or SCENARIOS) \
        and report["cleanup"]["browser_profiles_removed"] \
        and not report["cleanup"]["new_browser_profile_dirs"] else "FAIL"
    report_path = shots_dir / "qa-agent-profile-report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("result", "shots", "git", "failed_checks", "cleanup",
                                                   "qa_error", "unexpected_error") if key in report},
                     indent=2, default=str)[:4000])
    print(f"report: {report_path}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
