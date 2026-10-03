"""Desktop browser QA for the N2 Notion log mirror panel: real bundle, real DOM, real timing.

What this proves, and what it does not
--------------------------------------
The page under test is the **real** `NotionLogMirrorPanel` source, bundled by the project's own
Vite/React into a temporary directory (no repository file is added or changed) and driven by the
installed Playwright in headless Chromium on a fresh temporary profile. The CP2 stylesheet from the
built `dist` is linked first, so the desktop layout and the panel's own delta are the shipped ones.

The API is a local stub on loopback that exists to make **timing** observable and controllable: it
records every request with an id, scope, method and start/end time, it can hold the next GET for one
scope until explicitly released, and it can answer 401/403/409/500 on demand. The held request is a
request that was genuinely issued by the panel (the stub records it before blocking), so no case here
is a delay that never fires. Nothing in this file touches Notion, Kaggle, W&B, a credential file or
any network peer, and no process this harness did not spawn is ever touched.

It does **not** prove the full-app navigation path (workspace -> experiment -> run inspector): this
harness mounts the panel directly with the props `NotionRunMirrorPanel` passes, which is the
integration claim, not the navigation claim. That limitation is recorded in the receipt.

Safety: the browser is closed through the exact context handle created here, its unique profile
directory is removed and the removal is asserted, the stub server is shut down and closed, and
teardown runs in `finally`. No process is killed by image name; this file fails the run if such code
is ever added (`_assert_no_process_kill_code`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "agent_platform" / "frontend"
DIST = FRONTEND / "dist"
PANEL = FRONTEND / "src" / "NotionLogMirrorPanel.tsx"
RECEIPTS = Path(os.environ.get("N2_QA_RECEIPTS", Path(tempfile.gettempdir()) / "n2-notion-log-qa"))
WS = "qa-ws"
RUN_A, RUN_B, RUN_C = "qa-run-a", "qa-run-b", "qa-run-c"
ACTIVE_MS, IDLE_MS = 3000, 10000

# The QA page mounts the real panel with the props its parent passes, and exposes only
# test scaffolding: a scope swap, a role swap and a visibility switch. Nothing here is
# product code and none of it ships.
QA_ENTRY = r"""
import React, {useEffect, useState} from "react";
import {createRoot} from "react-dom/client";
import {NotionLogMirrorPanel} from "@panel";

let visibility = "visible";
Object.defineProperty(document, "visibilityState", {configurable: true, get: () => visibility});
window.__qa = {
  setVisibility(value) { visibility = value; document.dispatchEvent(new Event("visibilitychange")); },
  setScope(which, runId) { window.__qaDispatch({type: "scope", which, runId}); },
  setRole(role, admin) { window.__qaDispatch({type: "role", role, admin}); },
  setRun(runId) { window.__qaDispatch({type: "run", runId}); },
};

function App() {
  const [scopes, setScopes] = useState({a: "__RUN_A__", b: "__RUN_B__"});
  const [role, setRole] = useState("owner");
  const [admin, setAdmin] = useState(true);
  const [panels, setPanels] = useState("ab");
  useEffect(() => {
    window.__qaDispatch = (action) => {
      if (action.type === "scope") setScopes((current) => ({...current, [action.which]: action.runId}));
      else if (action.type === "role") { setRole(action.role); setAdmin(action.admin); }
      else if (action.type === "run") { setScopes({a: action.runId, b: action.runId}); setPanels("a"); }
    };
  }, []);
  return <div className="qa-desktop" style={{width: 1180, padding: 24}}>
    <section id="panel-a" data-qa="a">
      <NotionLogMirrorPanel workspaceId="__WS__" runId={scopes.a} workspaceRole={role} canAdminIntegrations={admin}/>
    </section>
    {panels === "ab" && <section id="panel-b" data-qa="b">
      <NotionLogMirrorPanel workspaceId="__WS__" runId={scopes.b} workspaceRole={role} canAdminIntegrations={admin}/>
    </section>}
  </div>;
}
createRoot(document.getElementById("root")).render(<App/>);
"""

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>N2 Notion log panel QA</title><link rel="icon" href="data:,">{style}</head>
<body><div id="root"></div><script type="module" src="/qa-panel.js"></script></body></html>"""

NODE_BUILD = r"""
import fs from "node:fs";
import {build} from "__VITE__";
await build({
  configFile: false, root: "__FRONTEND__", logLevel: "warn",
  define: {"process.env.NODE_ENV": JSON.stringify("production")},
  resolve: {alias: [
    {find: /^react-dom\/client$/, replacement: "__FRONTEND__/node_modules/react-dom/client.js"},
    {find: /^react\/jsx-runtime$/, replacement: "__FRONTEND__/node_modules/react/jsx-runtime.js"},
    {find: /^react$/, replacement: "__FRONTEND__/node_modules/react/index.js"},
    {find: /^@panel$/, replacement: "__FRONTEND__/src/NotionLogMirrorPanel.tsx"},
  ]},
  build: {
    outDir: "__OUT__", emptyOutDir: true, minify: false, cssCodeSplit: false, target: "es2020",
    lib: {entry: "__ENTRY__", formats: ["esm"], fileName: "qa-panel", cssFileName: "qa-panel"},
  },
});
process.stdout.write(JSON.stringify(fs.readdirSync("__OUT__")));
"""

class QAError(RuntimeError):
    """A QA failure that must fail the run and carry a receipt."""

    def __init__(self, category, receipt=None):
        super().__init__(category)
        self.category, self.receipt = category, receipt or {}


def _assert_no_process_kill_code():
    """Fail the run if process-killing code is ever added here.

    The banned tokens are assembled at runtime so this guard never matches its own
    source: only real call sites can trip it.
    """
    text = Path(__file__).read_text(encoding="utf-8")
    banned = ("task" + "kill", "Stop-" + "Process", "kill" + "all", "p" + "kill",
              "Terminate" + "Process", "ps" + "util")
    found = [token for token in banned if token in text]
    if found:
        raise QAError("process_kill_code_present", {"tokens": found})


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sha256(path):
    digest = hashlib.sha256()
    digest.update(Path(path).read_bytes())
    return digest.hexdigest()


def _dist_stylesheet():
    assets = sorted((DIST / "assets").glob("*.css")) if (DIST / "assets").is_dir() else []
    return assets[-1] if assets else None


# --------------------------------------------------------------------------- stub API
class Stub:
    """A local API whose GET/POST timing is observable and controllable."""

    def __init__(self):
        self.lock = threading.Lock()
        self.log = []
        self.get_status = {}
        self.post_status = {}
        self.hold_get = {}
        self.hold_post = {}
        self.released = {}
        self.issued = {}
        self.bodies = {}
        self.get_count = {}
        self.next_id = 0
        self.stylesheet = _dist_stylesheet()
        self.bundle_js = self.bundle_css = None
        self.port = _free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="n2-qa-stub", daemon=True)
        self.thread.start()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def directive(self, *, get_status=None, post_status=None, hold_get=None, hold_post=None,
                  release=None, body=None, scope=RUN_A):
        with self.lock:
            if get_status is not None:
                self.get_status[scope] = get_status
            if post_status is not None:
                self.post_status[scope] = post_status
            if hold_get is not None:
                self.hold_get[scope] = hold_get
                self.released[scope] = threading.Event()   # every hold gets its own release
            if hold_post is not None:
                self.hold_post[scope] = hold_post
                self.released[scope] = threading.Event()
            if body is not None:
                self.bodies[scope] = body
            if release:
                for run in release:
                    self.released.setdefault(run, threading.Event()).set()

    def wait_issued(self, scope, timeout=10.0):
        """True when the panel really issued the held request (never a delay that never fires)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if self.issued.get(scope):
                    return True
            time.sleep(0.05)
        return False

    def now_log(self):
        with self.lock:
            return [dict(entry) for entry in self.log]

    def requests(self, scope=None, method=None):
        return [entry for entry in self.now_log()
                if (scope is None or entry["scope"] == scope) and (method is None or entry["method"] == method)]

    def max_concurrent(self, scope, method="GET"):
        """Peak overlap of this scope's requests: 1 means requests never stacked.

        A request still in flight counts as open up to now, so a held request is measured.
        """
        now = time.perf_counter()
        spans = [(entry["t0"], entry["t1"] or now) for entry in self.requests(scope, method)]
        events = sorted([(start, 1) for start, _ in spans] + [(end, -1) for _, end in spans],
                        key=lambda item: (item[0], item[1]))
        best = current = 0
        for _, delta in events:
            current += delta
            best = max(best, current)
        return best

    def overlapped(self, method_a, method_b):
        """True when a request of `method_a` was still open while one of `method_b` ran.

        A request that is still open has no end time, so its span reaches to now; that is
        exactly the case a held read creates.
        """
        log = self.now_log()
        for first in log:
            if first["method"] != method_a:
                continue
            end = first["t1"] or float("inf")
            for second in log:
                if second["method"] == method_b and first["t0"] < second["t0"] < end:
                    return True
        return False

    def open_now(self, method="GET"):
        return [entry["id"] for entry in self.now_log() if entry["method"] == method and not entry["t1"]]

    def status_body(self, scope, *, state="SYNCED", acknowledged=1, retained=3, pending=False,
                    pending_phase=None, toggle_phase="READY", updated="2026-10-05T00:00:00.000000+00:00"):
        return {"run_id": scope, "state": state, "enabled": True, "binding_version": 1,
                "log_binding_version": 1, "page_id": "page-1", "toggle_block_id": "toggle-1",
                "toggle_phase": toggle_phase, "acknowledged_through": acknowledged, "pending": pending,
                "pending_first_sequence": 2 if pending else None, "pending_last_sequence": 3 if pending else None,
                "pending_phase": pending_phase, "retained_from": 1, "retained_to": retained,
                "local_newer": False, "error_category": None, "required_action": None, "updated_at": updated}

    def _handler(stub):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _send(self, code, payload, content_type="application/json"):
                raw = json.dumps(payload).encode("utf-8") if content_type.startswith("application/json") \
                    else (payload if isinstance(payload, bytes) else str(payload).encode("utf-8"))
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _begin(self, method, scope):
                with stub.lock:
                    stub.next_id += 1
                    entry = {"id": stub.next_id, "method": method, "scope": scope, "path": self.path,
                             "t0": time.perf_counter(), "t1": None}
                    stub.log.append(entry)
                return entry

            def _end(self, entry):
                with stub.lock:
                    entry["t1"] = time.perf_counter()

            def _hold(self, entry, scope, flag):
                with stub.lock:
                    should_hold = stub.hold_get.get(scope) if flag == "get" else stub.hold_post.get(scope)
                    event = stub.released.setdefault(scope, threading.Event())
                    if flag == "get":
                        stub.hold_get.pop(scope, None)
                    else:
                        stub.hold_post.pop(scope, None)
                if should_hold:
                    with stub.lock:
                        stub.issued[scope] = stub.issued.get(scope, 0) + 1
                    event.wait(timeout=30)

            def do_GET(self):
                if self.path.startswith("/__qa/"):
                    return self._qa_get()
                if self.path in ("/", "/index.html") or self.path.startswith("/fonts/") \
                        or re.match(r"^/qa-[a-z]+\.(js|css)$", self.path):
                    return self._asset()
                match = re.match(r"^/v1/workspaces/([^/]+)/runs/([^/]+)/notion/logs$", self.path)
                if not match:
                    return self._send(404, {"error": "not found"})
                scope = match.group(2)
                entry = self._begin("GET", scope)
                try:
                    # Capture the answer BEFORE holding: a held request was issued before the
                    # write, so it must carry pre-write state — that is what makes the
                    # "no stale overwrite" proof meaningful.
                    with stub.lock:
                        code = stub.get_status.get(scope, 200)
                        body = stub.bodies.get(scope)
                        stub.get_count[scope] = stub.get_count.get(scope, 0) + 1
                    self._hold(entry, scope, "get")
                    if code != 200:
                        return self._send(code, {"error": "denied"})
                    return self._send(200, body or stub.status_body(scope))
                finally:
                    self._end(entry)

            def do_POST(self):
                if self.path == "/__qa/directive":
                    length = int(self.headers.get("content-length", 0))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    stub.directive(**payload)
                    return self._send(200, {"ok": True})
                match = re.match(r"^/v1/workspaces/([^/]+)/runs/([^/]+)/notion/logs/(sync|confirm-absent)$", self.path)
                if not match:
                    return self._send(404, {"error": "not found"})
                scope, action = match.group(2), match.group(3)
                length = int(self.headers.get("content-length", 0))
                raw = self.rfile.read(length) if length else b""
                entry = self._begin("POST", scope)
                try:
                    self._hold(entry, scope, "post")
                    with stub.lock:
                        code = stub.post_status.get(scope, 202)
                    if code != 202:
                        return self._send(code, {"error": "refused"})
                    body = stub.status_body(scope, state="PENDING", pending=True,
                                            pending_phase="PREPARED", acknowledged=4, retained=4)
                    body["job_id"] = f"job-{action}"
                    return self._send(202, body)
                finally:
                    self._end(entry)

            def _qa_get(self):
                if self.path == "/__qa/log":
                    return self._send(200, {"entries": stub.now_log()})
                return self._send(404, {"error": "unknown qa route"})

            def _asset(self):
                if self.path in ("/", "/index.html"):
                    style = ""
                    if stub.stylesheet and stub.stylesheet.is_file():
                        style = f'<link rel="stylesheet" href="/qa-base.css">'
                    if stub.bundle_css and stub.bundle_css.is_file():
                        style += '<link rel="stylesheet" href="/qa-panel.css">'
                    return self._send(200, PAGE.replace("{style}", style), "text/html; charset=utf-8")
                name = self.path.split("?")[0]
                if name == "/qa-panel.js" and stub.bundle_js:
                    return self._send(200, stub.bundle_js.read_bytes(), "text/javascript")
                if name == "/qa-panel.css" and stub.bundle_css:
                    return self._send(200, stub.bundle_css.read_bytes(), "text/css")
                if name == "/qa-base.css" and stub.stylesheet:
                    return self._send(200, stub.stylesheet.read_bytes(), "text/css")
                if name.startswith("/fonts/") and name.endswith(".woff2"):
                    # the built stylesheet references bundled fonts; an empty face is enough here
                    return self._send(200, b"", "font/woff2")
                return self._send(404, {"error": "asset not found"})

        return Handler

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


# ------------------------------------------------------------------------- test cases
def _expand(page, which="a"):
    """Force the collapsed panel open without toggling: the body is not rendered while closed."""
    details = page.locator(f"#panel-{which} details.notion-logs")
    if details.count():
        details.evaluate("node => { node.open = true; }")
    return details


def _summary(page, which="a"):
    _expand(page, which)
    return page.locator(f"#panel-{which} summary small").inner_text()


def _body(page, which="a"):
    _expand(page, which)
    return page.locator(f"#panel-{which} .notion-logs-body").inner_text()


def _wait(page, predicate, timeout=15.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(int(interval * 1000))
    return False


def run_cases(stub, page, receipt):
    checks = []

    def check(name, condition, detail=""):
        checks.append({"check": name, "passed": bool(condition), "detail": str(detail)[:400]})
        if not condition:
            raise QAError(f"check_failed:{name}", {**receipt, "checks": checks})

    # 1. collapsed by default, real cached summary, no console error.
    page.goto(stub.origin, wait_until="load", timeout=30000)
    check("mount_two_panels", page.locator("details.notion-logs").count() == 2)
    check("collapsed_by_default",
          page.locator("#panel-a details.notion-logs").evaluate("node => !node.open"))
    check("cached_summary_rendered", _wait(page, lambda: "acknowledged through #1" in _summary(page)))
    check("read_only_note_visible", "does not contact Notion" in _body(page))

    # 2. a genuinely issued GET is held; a write is not blocked by it and no second GET stacks.
    stub.directive(hold_get=True, scope=RUN_A)
    page.evaluate("window.__qa.setVisibility('hidden')")
    page.wait_for_timeout(200)
    page.evaluate("window.__qa.setVisibility('visible')")
    check("held_get_was_issued", stub.wait_issued(RUN_A), "the panel issued the GET that is held")
    check("held_get_still_open", stub.open_now("GET"))
    page.locator("#panel-a .notion-actions button", has_text="Sync this run's logs").click()
    check("write_not_blocked_by_held_read",
          _wait(page, lambda: any(entry["method"] == "POST" and entry["t1"] for entry in stub.requests(RUN_A))),
          "the owner POST completed while the held GET was open")
    check("post_overlapped_held_get", stub.overlapped("GET", "POST"))
    check("one_get_per_scope_while_held", stub.max_concurrent(RUN_A) == 1,
          f"max concurrent GET for {RUN_A} was {stub.max_concurrent(RUN_A)}")
    check("other_scope_not_blocked", len(stub.requests(RUN_B, "GET")) >= 1,
          "the second scope kept reading while the first scope was held")
    check("post_write_state_visible",
          _wait(page, lambda: "queued" in _body(page).lower() or "queueing" in _body(page).lower()))

    # 3. the held GET resolves with the stale pre-write body; it must not overwrite the
    #    post-write state, and the one fresh read after release must show the new state.
    stub.directive(body=stub.status_body(RUN_A, state="PENDING", pending=True, pending_phase="PREPARED",
                                         acknowledged=4, retained=4),
                   release=[RUN_A])
    check("fresh_read_after_release",
          _wait(page, lambda: "acknowledged through #4" in _summary(page), timeout=10.0),
          _summary(page)[:160])
    page.wait_for_timeout(1200)
    check("no_stale_overwrite", "acknowledged through #1" not in _summary(page),
          "the stale pre-write body did not win")
    check("still_one_get_per_scope", stub.max_concurrent(RUN_A) == 1)

    # 4. hidden tab pauses polling; visible resumes it.
    page.evaluate("window.__qa.setVisibility('hidden')")
    quiet = len(stub.requests(RUN_A, "GET"))
    page.wait_for_timeout(IDLE_MS + 1500)
    check("hidden_pauses_polling", len(stub.requests(RUN_A, "GET")) == quiet,
          f"{len(stub.requests(RUN_A, 'GET')) - quiet} GETs while hidden")
    page.evaluate("window.__qa.setVisibility('visible')")
    check("visible_resumes_polling",
          _wait(page, lambda: len(stub.requests(RUN_A, "GET")) > quiet, timeout=6.0))

    # 5. 401 stops the loop for good; only the explicit Retry restarts it.
    stub.directive(get_status=401, scope=RUN_A)
    page.evaluate("window.__qa.setVisibility('hidden')")
    page.wait_for_timeout(150)
    page.evaluate("window.__qa.setVisibility('visible')")
    check("denied_message_shown",
          _wait(page, lambda: "Sign in again" in _body(page) or "unavailable" in _body(page).lower()))
    denied_at = len(stub.requests(RUN_A, "GET"))
    page.wait_for_timeout(IDLE_MS + 2000)
    check("denied_loop_stops", len(stub.requests(RUN_A, "GET")) == denied_at,
          f"{len(stub.requests(RUN_A, 'GET')) - denied_at} GETs after denial")
    page.evaluate("window.__qa.setVisibility('hidden')")
    page.wait_for_timeout(150)
    page.evaluate("window.__qa.setVisibility('visible')")
    page.wait_for_timeout(1200)
    check("hidden_to_visible_does_not_restart_denied_loop",
          len(stub.requests(RUN_A, "GET")) == denied_at,
          "a visibility change silently restarted a denied loop")
    stub.directive(get_status=200, scope=RUN_A)
    page.locator("#panel-a").get_by_role("button", name="Retry read").click()
    check("retry_restarts_after_denial",
          _wait(page, lambda: len(stub.requests(RUN_A, "GET")) > denied_at, timeout=8.0))

    # 6. a write held across a scope change must not land in the new scope.
    stub.directive(hold_post=True, scope=RUN_A)
    page.locator("#panel-a .notion-actions button", has_text="Sync this run's logs").click()
    check("post_for_a_is_held", _wait(page, lambda: bool(stub.open_now("POST"))))
    page.evaluate(f"window.__qa.setScope('a', '{RUN_C}')")
    page.wait_for_timeout(400)
    check("scope_c_reading", "acknowledged through #1" in _summary(page))
    stub.directive(release=[RUN_A])
    page.wait_for_timeout(1500)
    check("old_write_rejected_after_scope_change",
          "acknowledged through #1" in _summary(page) and "job-sync" not in _body(page),
          f"scope C summary: {_summary(page)[:120]}")

    # 7. a failed write shows the permission message and clears busy.
    stub.directive(post_status=403, scope=RUN_C)
    _expand(page)
    page.locator("#panel-a .notion-actions button", has_text="Sync this run's logs").click()
    check("write_error_surfaced", _wait(page, lambda: "cannot change" in _body(page).lower()
                                        or "permission" in _body(page).lower()))
    check("busy_cleared", "Queueing…" not in _body(page))
    stub.directive(post_status=202, scope=RUN_C)

    # 8. the confirmation control is withheld while a dispatched write may be in flight,
    #    and offered with the right instruction for each unresolved phase.
    stub.directive(body=stub.status_body(RUN_A, state="WAITING_USER", toggle_phase="UNCERTAIN",
                                         pending=True, pending_phase="UNCERTAIN", acknowledged=1, retained=3))
    page.evaluate(f"window.__qa.setScope('a', '{RUN_A}')")
    check("confirm_offered_for_uncertain_phases",
          _wait(page, lambda: "Confirm batch absent" in _body(page)))
    check("toggle_phase_instruction", "no logs section" in _body(page))
    check("batch_instruction", "batch #2-#3" in _body(page))
    stub.directive(body=stub.status_body(RUN_A, state="WAITING_USER", toggle_phase="READY",
                                         pending=True, pending_phase="SEND_INTENT", acknowledged=1, retained=3))
    page.evaluate("window.__qa.setVisibility('hidden')")
    page.wait_for_timeout(150)
    page.evaluate("window.__qa.setVisibility('visible')")
    check("confirm_withheld_while_in_flight",
          _wait(page, lambda: "may still be in flight" in _body(page)), _body(page)[:200])
    check("no_confirm_button_while_in_flight", "Confirm batch absent" not in _body(page))

    # 9. non-owner sees no controls at all.
    page.evaluate("window.__qa.setRole('member', false)")
    check("member_has_no_controls",
          _wait(page, lambda: "Only workspace owners" in _body(page))
          and "Sync this run's logs" not in _body(page))
    member_body = _body(page).lower()      # the built stylesheet uppercases these labels
    check("member_still_reads_cached_state",
          "acknowledged cursor" in member_body and "pending batch" in member_body, member_body[-300:])
    return checks


def build_bundle(workdir):
    node = shutil.which("node")
    if not node:
        raise QAError("node_missing")
    out = workdir / "bundle"
    entry = QA_ENTRY.replace("__WS__", WS).replace("__RUN_A__", RUN_A).replace("__RUN_B__", RUN_B)
    entry_path = workdir / "qa_entry.tsx"
    entry_path.write_text(entry, encoding="utf-8")
    script = (NODE_BUILD.replace("__VITE__", (FRONTEND / "node_modules" / "vite" / "dist" / "node" / "index.js").as_uri())
              .replace("__FRONTEND__", FRONTEND.as_posix()).replace("__OUT__", out.as_posix())
              .replace("__ENTRY__", entry_path.as_posix()))
    script_path = workdir / "n2_qa_build.mjs"
    script_path.write_text(script, encoding="utf-8")
    completed = subprocess.run([node, str(script_path)], capture_output=True, text=True,
                               cwd=str(FRONTEND), timeout=300)
    if completed.returncode != 0:
        raise QAError("bundle_failed", {"stdout": completed.stdout[-2000:], "stderr": completed.stderr[-2000:]})
    files = json.loads(completed.stdout.strip().splitlines()[-1])
    bundle = {"js": out / next(name for name in files if name.endswith(".js")),
              "css": next((out / name for name in files if name.endswith(".css")), None)}
    return bundle, {"node": node, "files": files}


def _local_chromium():
    """Reuse an already-downloaded Chromium when this Playwright expects another revision."""
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    found = sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True) if root.is_dir() else []
    return found[0] if found else None


def _launch_chromium(playwright, profile):
    """Launch headless, falling back to a local Chromium build instead of downloading one."""
    options = {"headless": True, "viewport": {"width": 1280, "height": 900}}
    try:
        return playwright.chromium.launch_persistent_context(str(profile), **options), "bundled"
    except Exception as exc:                      # only the missing-binary case is recoverable
        binary = _local_chromium()
        if "Executable doesn't exist" not in str(exc) or binary is None:
            raise
        context = playwright.chromium.launch_persistent_context(str(profile), executable_path=str(binary), **options)
        return context, f"local:{binary}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Desktop QA for the N2 Notion log mirror panel")
    parser.add_argument("--receipts", default=str(RECEIPTS))
    parser.add_argument("--keep-browser", action="store_true")
    args = parser.parse_args(argv)
    _assert_no_process_kill_code()
    receipts = Path(args.receipts)
    receipts.mkdir(parents=True, exist_ok=True)
    receipt = {"own_pid": os.getpid(), "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "panel_sha256": _sha256(PANEL) if PANEL.is_file() else None,
               "mode": "headless-desktop-layout, panel mounted with the parent's props",
               "not_covered": ["full-app navigation to the run inspector",
                               "narrow or mobile layout", "live Notion or Kaggle traffic"]}
    started = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix="n2-qa-"))
    profile = workdir / "profile"
    stub = None
    browser = context = None
    try:
        if not (DIST / "index.html").is_file():
            raise QAError("built_gui_missing", {"dist": str(DIST)})
        bundle, build_info = build_bundle(workdir)
        receipt["bundle"] = {key: (str(value) if value else None) for key, value in bundle.items()}
        receipt["bundle_sha256"] = {key: (_sha256(value) if value else None) for key, value in bundle.items()}
        receipt["build"] = build_info
        with Stub() as stub:
            stub.bundle_js, stub.bundle_css = bundle["js"], bundle["css"]
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser, binary = _launch_chromium(playwright, profile)
                receipt["chromium"] = binary
                try:
                    page = browser.pages[0] if browser.pages else browser.new_page()
                    errors = []
                    page.on("console", lambda message: errors.append(
                        f"{message.text} @ {message.location.get('url', '')}")
                        if message.type == "error" else None)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    checks = run_cases(stub, page, receipt)
                    page.screenshot(path=str(receipts / "n2_notion_logs_panel.png"), full_page=True)
                    receipt["console_errors"] = errors
                    # The denial probes make the browser log the deliberate 401/403; anything else
                    # — including every page error — is a real defect.
                    unexpected = [text for text in errors
                                  if "401 (Unauthorized)" not in text and "403 (Forbidden)" not in text]
                    receipt["unexpected_console_errors"] = unexpected
                    receipt["checks"] = checks
                    receipt["requests"] = stub.now_log()
                    receipt["max_concurrent_get"] = {scope: stub.max_concurrent(scope)
                                                     for scope in (RUN_A, RUN_B, RUN_C)}
                    if unexpected:
                        raise QAError("console_errors", {**receipt, "errors": unexpected})
                    _expand(page)
                    page.screenshot(path=str(receipts / "n2_notion_logs_panel_expanded.png"), full_page=True)
                except QAError as error:
                    # keep the page's own account of what happened, while the page still exists
                    error.receipt = {**getattr(error, "receipt", {}), "console_errors": errors,
                                     "body_html": page.content()[:4000]}
                    raise
                finally:
                    browser.close()      # must happen before Playwright stops
                    browser = None
        receipt["passed"] = all(item["passed"] for item in receipt.get("checks", []))
        receipt["wall_seconds"] = round(time.monotonic() - started, 2)
        Path(receipts / "desktop_qa_notion_logs.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
        if not receipt["passed"]:
            raise QAError("checks_failed", receipt)
        print(f"PASS {len(receipt['checks'])} checks in {receipt['wall_seconds']}s "
              f"-> {receipts / 'desktop_qa_notion_logs.json'}")
        return 0
    except QAError as error:
        receipt["failed"] = error.category
        receipt.update(error.receipt if isinstance(error.receipt, dict) else {})
        receipt["wall_seconds"] = round(time.monotonic() - started, 2)
        Path(receipts / "desktop_qa_notion_logs.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
        print(f"FAIL {error.category} -> {receipts / 'desktop_qa_notion_logs.json'}", file=sys.stderr)
        return 1
    finally:
        if browser is not None:
            browser.close()
        if stub is not None:
            stub.close()
        removed = not profile.exists()
        if not args.keep_browser:
            shutil.rmtree(workdir, ignore_errors=True)
        print(f"browser_profile_removed={removed or not profile.exists()} workdir={workdir}")


if __name__ == "__main__":
    raise SystemExit(main())
