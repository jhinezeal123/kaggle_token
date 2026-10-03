"""Test-only desktop visual QA for the Notion run mirror panel.

Build the frontend first, then run:
  python -m agent_platform.tests.notion_ui_smoke --api-python .venv/Scripts/python.exe

The script owns a disposable API process on a random free port with a temporary SQLite catalog.
Notion mirror state is seeded by writing directly into that temporary workspace catalog with
clearly synthetic UUIDs; no Notion endpoint, SDK or credential is ever touched. Every browser
destination outside loopback is blocked, and the owner/viewer and forced-error checks use
local-only Playwright route interception.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT = Path(__file__).resolve().parents[2]

# Synthetic fixtures only: no real Notion page, database or collection identifier appears here.
SYNTHETIC_PARENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SYNTHETIC_PAGE = "11111111-2222-3333-4444-555555555555"
SYNTHETIC_PAGE_URL = "https://www.notion.so/11111111222233334444555555555555"
SYNTHETIC_COLLECTION_URL = "https://www.notion.so/99999999888877776666555544443333"


def _request(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read())


def _configure_binding(db, *, version, collection_state, database_url):
    """Write one binding row exactly as the store would persist it (test-only fixture)."""
    ready = collection_state == "READY"
    db.execute("DELETE FROM notion_mirror")
    db.execute(
        """INSERT INTO notion_mirror(singleton,enabled,binding_version,parent_page_id,collection_marker,
             collection_state,database_id,data_source_id,database_url,collection_job_id,collection_create_attempted,
             sync_state,sync_requested_version,sync_processing_version,sync_acknowledged_version,sync_job_id,
             sync_cursor_created_at,sync_cursor_run_id,last_sync_at,error_category,required_action)
           VALUES(1,1,?,?,?,?,?,?,?,NULL,1,?,?,NULL,?,NULL,NULL,NULL,?,NULL,NULL)""",
        (version, SYNTHETIC_PARENT, f"ailab:qa:synthetic:binding:{version}", collection_state,
         f"qa-database-{version}" if ready else None, f"qa-data-source-{version}" if ready else None,
         database_url if ready else None, "READY" if ready else "IDLE",
         1 if ready else 0, 1 if ready else 0,
         datetime.now(timezone.utc).isoformat(timespec="microseconds") if ready else None),
    )


def _map_run(db, *, binding_version, run_id, page_id, acknowledged_version, desired_version, state, create_state,
             error_category=None):
    """Write one run mirror row exactly as the store would persist it (test-only fixture)."""
    db.execute("DELETE FROM notion_run_mirrors WHERE local_run_id=?", (run_id,))
    db.execute(
        """INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,create_state,
             desired_version,desired_hash,desired_snapshot,acknowledged_version,acknowledged_hash,state,error_category,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (binding_version, run_id, page_id, f"ailab:qa:synthetic:run:{binding_version}:{run_id}", create_state,
         desired_version, "0" * 64, '{"qa":"synthetic-notion-fixture"}', acknowledged_version,
         "1" * 64 if acknowledged_version is not None else None, state, error_category,
         datetime.now(timezone.utc).isoformat(timespec="microseconds")),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Desktop visual QA for the Notion run mirror panel (offline fixtures)")
    parser.add_argument("--api-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--browser-executable", type=Path)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--screenshots", type=Path, default=PROJECT / ".runtime" / "notion-ui-qa")
    args = parser.parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit("Optional QA dependency missing: install Playwright in this environment") from exc
    api_python = args.api_python if args.api_python.is_absolute() else (PROJECT / args.api_python).resolve()
    if not api_python.is_file():
        raise SystemExit(f"API Python interpreter does not exist: {api_python}")
    args.screenshots.mkdir(parents=True, exist_ok=True)
    # Never take a port owned by another preview server; 8780/8781 are reserved elsewhere.
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in {8780, 8781}:
            break
    origin = f"http://127.0.0.1:{port}"
    temp = Path(tempfile.mkdtemp(prefix="ailab-notion-ui-qa-"))
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "SystemDrive") if key in os.environ}
    env.update({"PYTHONPATH": str(PROJECT), "AGENT_CATALOG_PATH": str(temp / "catalog.sqlite3"),
                "AGENT_AUTH_MODE": "local", "AGENT_LOCAL_USER": "notion-ui-qa", "AGENT_PUBLIC_URL": origin})
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(
        [str(api_python), "-m", "uvicorn", "agent_platform.apps.api.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--no-access-log"],
        cwd=PROJECT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
    )

    def stop():
        if process.poll() is None:
            process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    try:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Owned API process exited during startup")
            try:
                _request(origin + "/health")
                break
            except (OSError, urllib.error.URLError):
                time.sleep(.1)
        else:
            raise TimeoutError("Owned API did not become healthy")
        cli_env = dict(env)

        def cli(*command):
            result = subprocess.run(
                [str(api_python), "-m", "agent_platform.apps.cli", "--project", str(PROJECT), "--api", origin, "--json", *command],
                cwd=temp, env=cli_env, capture_output=True, text=True, timeout=30,
            )
            if result.returncode:
                raise RuntimeError(f"CLI {' '.join(command)} failed: {result.stdout} {result.stderr}")
            return json.loads(result.stdout)

        workspace = cli("workspace", "create", "Notion mirror QA", "notion-mirror-qa")["id"]
        experiment = _request(
            origin + f"/v1/workspaces/{workspace}/experiments", "POST",
            {"name": "Notion mirror QA run", "objective": "exercise the cached Notion mirror panel",
             "code_ref": "local",
             "config": {"recipe": "training.linear_synthetic", "run_config": {"steps": 12, "seed": 0, "preflight": True}}},
        )
        started = cli("--workspace", workspace, "run", "start", experiment["id"], "--provider", "local",
                      "--steps", "12", "--seed", "0", "--preflight", "--idempotency-key", "notion-ui-qa-run")
        run_id = started["id"]
        deadline = time.monotonic() + 60
        record = None
        while time.monotonic() < deadline:
            record = _request(origin + f"/v1/workspaces/{workspace}/runs/{run_id}")
            if record["status"] in {"SUCCEEDED", "FAILED", "TIMED_OUT"}:
                break
            time.sleep(.2)
        if not record or record["status"] != "SUCCEEDED":
            raise AssertionError(f"Real local run did not succeed: {record}")
        run_version = record["version"]
        if run_version < 2:
            raise AssertionError(f"QA fixture needs a run version of at least 2 to show a stale acknowledgement: {run_version}")

        from agent_platform.infrastructure.persistence.catalog import Catalog
        from agent_platform.infrastructure.persistence.session import connect, transaction

        catalog = Catalog(Path(env["AGENT_CATALOG_PATH"]))
        workspace_db = catalog.workspace_path(workspace)

        def seed(write):
            db = connect(workspace_db)
            try:
                with transaction(db):
                    write(db)
            finally:
                db.close()

        # ---- Local-only route interception state (no external destination is ever reachable). ----
        state = {"member": False, "fail_run_read": False, "fail_write": False, "blocked": []}

        def handle_route(route):
            request = route.request
            parsed = urllib.parse.urlparse(request.url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme in {"http", "https"} and host not in {"127.0.0.1", "localhost"}:
                state["blocked"].append(request.url)
                route.abort()
                return
            if state["fail_run_read"] and request.method == "GET" and parsed.path.endswith(f"/runs/{run_id}/notion"):
                route.fulfill(status=503, content_type="application/json",
                              body=json.dumps({"detail": "Synthetic local QA read failure"}))
                return
            if state["fail_write"] and request.method == "PUT" and parsed.path.endswith("/notion"):
                route.fulfill(status=503, content_type="application/json",
                              body=json.dumps({"detail": "Synthetic local QA write refusal"}))
                return
            if state["member"] and request.method == "GET" and parsed.path == "/v1/workspaces":
                payload = route.fetch().json()
                for row in payload:
                    row["role"] = "member"
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
                return
            route.continue_()

        shots = []
        observed = {}
        page_errors = []

        def shot(page, name):
            path = args.screenshots / f"notion-{args.width}-{name}.png"
            page.screenshot(path=str(path), full_page=True)
            panel = args.screenshots / f"notion-{args.width}-{name}-panel.png"
            locator = page.locator(".notion-panel")
            locator.scroll_into_view_if_needed(timeout=10000)
            locator.screenshot(path=str(panel))
            shots.append(str(path))
            return path

        def open_run(page):
            """Reload the app and open the run inspector so the panel performs a fresh cached read."""
            page.reload(wait_until="networkidle", timeout=30000)
            page.locator("#workspace").wait_for(timeout=15000)
            row = page.get_by_role("button", name=re.compile(re.escape(run_id[:16]))).first
            row.wait_for(timeout=20000)
            row.click()
            page.locator(".notion-panel").wait_for(timeout=20000)
            # Either the cached state chip (successful read) or the read-error alert must settle.
            page.locator(".notion-panel .notion-state, .notion-panel .alert").first.wait_for(timeout=20000)

        def panel_text(page):
            return page.locator(".notion-panel").inner_text()

        with sync_playwright() as playwright:
            launch = {"headless": True}
            if args.browser_executable:
                launch["executable_path"] = str(args.browser_executable)
            browser = playwright.chromium.launch(**launch)
            page = browser.new_page(viewport={"width": args.width, "height": 1000}, color_scheme="dark")
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.route("**/*", handle_route)

            # (a) Default state: mirroring is off and honestly says so.
            page.goto(origin, wait_until="networkidle", timeout=30000)
            open_run(page)
            text = panel_text(page)
            assert "Off · needs setup" in text, text
            assert "Notion mirroring is currently off" in text, text
            assert "Local v" in text and "currently off" in text, text
            # Off is a local fact only; it must never assert that remote pages are absent.
            assert "may still exist in Notion" in text, text
            assert page.locator(".notion-panel a").count() == 0, "No link may render while the mirror is off"
            controls = page.locator(".notion-owner-controls")
            assert controls.count() == 1, "Owner controls are missing for an owner"
            assert page.get_by_role("button", name="Save parent page").is_disabled()
            assert page.get_by_role("button", name="Initialize collection").is_disabled()
            assert page.get_by_role("button", name="Sync workspace runs").is_disabled()
            observed["off"] = text.replace("\n", " | ")
            shot(page, "01-off-disabled")

            # (b) Mapped + SYNCED with a validated page link and collection link.
            seed(lambda db: (_configure_binding(db, version=1, collection_state="READY", database_url=SYNTHETIC_COLLECTION_URL),
                             _map_run(db, binding_version=1, run_id=run_id, page_id=SYNTHETIC_PAGE,
                                      acknowledged_version=run_version, desired_version=run_version,
                                      state="SYNCED", create_state="ACK")))
            open_run(page)
            text = panel_text(page)
            assert "Synced" in text, text
            assert f"Local v{run_version} · acknowledged v{run_version}" in text, text
            assert "local version newer than Notion" not in text, text
            links = page.locator(".notion-panel a")
            hrefs = [links.nth(index).get_attribute("href") for index in range(links.count())]
            assert hrefs == [SYNTHETIC_PAGE_URL, SYNTHETIC_COLLECTION_URL], hrefs
            assert page.get_by_role("button", name="Collection ready").is_disabled()
            observed["synced"] = text.replace("\n", " | ")
            shot(page, "02-synced-mapped")

            # Owner write surface: a refused write must surface an error and leave the panel usable.
            state["fail_write"] = True
            page.get_by_role("button", name="Save parent page").click()
            page.get_by_text("Synthetic local QA write refusal", exact=False).wait_for(timeout=10000)
            page.get_by_role("button", name="Save parent page").wait_for(timeout=10000)
            assert not page.get_by_role("button", name="Save parent page").is_disabled()
            assert not page.locator(".notion-panel").get_attribute("aria-busy") == "true"
            shot(page, "03-owner-write-refused")
            state["fail_write"] = False
            open_run(page)
            assert "Synthetic local QA write refusal" not in panel_text(page)

            # (c) Local version newer than the acknowledged version.
            seed(lambda db: _map_run(db, binding_version=1, run_id=run_id, page_id=SYNTHETIC_PAGE,
                                    acknowledged_version=run_version - 1, desired_version=run_version,
                                    state="PENDING", create_state="ACK"))
            open_run(page)
            text = panel_text(page)
            assert "Sync pending" in text, text
            assert f"Local v{run_version} · acknowledged v{run_version - 1}" in text, text
            assert "local version newer than Notion" in text, text
            assert f"Mirror revision v{run_version}" in text, text
            assert page.get_by_role("button", name="Sync workspace runs").is_enabled()
            observed["pending"] = text.replace("\n", " | ")
            shot(page, "04-pending-local-dirty")

            # (d) Forced cached-read failure, then the working recovery action.
            state["fail_run_read"] = True
            open_run(page)
            text = panel_text(page)
            assert "Cached Notion status could not be read" in text, text
            assert "Synthetic local QA read failure" in text, text
            observed["error"] = text.replace("\n", " | ")
            shot(page, "05-error-retry")
            state["fail_run_read"] = False
            page.get_by_role("button", name="Retry read").click()
            page.locator(".notion-panel .notion-state-pending").first.wait_for(timeout=15000)
            text = panel_text(page)
            assert "Cached Notion status could not be read" not in text, text
            assert f"acknowledged v{run_version - 1}" in text, text

            # STALE_BINDING: the cached page belongs to a superseded binding, so no link is offered.
            seed(lambda db: _configure_binding(db, version=2, collection_state="CONFIGURED", database_url=None))
            open_run(page)
            text = panel_text(page)
            assert "Older binding" in text, text
            assert "belongs to binding v1" in text and "binding is now v2" in text, text
            assert "page belongs to an older binding" in text, text
            assert page.locator(".notion-panel a").count() == 0, "A stale binding must not offer a page link"
            assert page.get_by_role("button", name="Sync workspace runs").is_disabled(), "Sync requires an initialized collection"
            observed["stale_binding"] = text.replace("\n", " | ")
            shot(page, "06-stale-binding")

            # UNCERTAIN: an ambiguous page create needs an explicit owner confirmation before a re-sync.
            def make_uncertain(db):
                _configure_binding(db, version=2, collection_state="READY", database_url=SYNTHETIC_COLLECTION_URL)
                db.execute("DELETE FROM notion_run_mirrors WHERE local_run_id=?", (run_id,))
                db.execute(
                    """INSERT INTO notion_run_mirrors(binding_version,local_run_id,remote_page_id,create_marker,create_state,
                         desired_version,desired_hash,desired_snapshot,acknowledged_version,acknowledged_hash,state,error_category,updated_at)
                       VALUES(2,?,NULL,?,'UNCERTAIN',?,?,?,NULL,NULL,'WAITING_USER','QA_SYNTHETIC_UNCERTAIN',?)""",
                    (run_id, f"ailab:qa:synthetic:run:2:{run_id}", run_version, "0" * 64,
                     '{"qa":"synthetic-notion-fixture"}', datetime.now(timezone.utc).isoformat(timespec="microseconds")),
                )

            seed(make_uncertain)
            open_run(page)
            text = panel_text(page)
            assert "Page create uncertain" in text, text
            assert "not yet acknowledged" in text, text
            assert "local version newer than Notion" in text, text
            assert "Reported category: QA_SYNTHETIC_UNCERTAIN" in text, text
            hrefs = [page.locator(".notion-panel a").nth(i).get_attribute("href") for i in range(page.locator(".notion-panel a").count())]
            assert hrefs == [SYNTHETIC_COLLECTION_URL], hrefs
            sync_button = page.get_by_role("button", name="Sync workspace runs")
            assert sync_button.is_disabled(), "An uncertain page create must not re-sync without confirmation"
            page.get_by_label(re.compile("I inspected the run collection")).check()
            assert sync_button.is_enabled()
            observed["uncertain"] = text.replace("\n", " | ")
            shot(page, "07-uncertain-confirm")

            # Member/viewer: cached state is visible, but no write CTA exists at all.
            state["member"] = True
            open_run(page)
            text = panel_text(page)
            assert "Only workspace owners can change the Notion binding" in text, text
            assert "Page create uncertain" in text, text
            assert page.locator(".notion-owner-controls").count() == 0, "A member must not receive owner controls"
            assert page.locator(".notion-panel input").count() == 0, "A member must not receive write inputs"
            assert page.locator(".notion-panel button").count() == 0, "A member must not receive write CTAs"
            observed["member"] = text.replace("\n", " | ")
            shot(page, "08-member-readonly")
            state["member"] = False

            # Cross-check the member view against the owner view of the same cached state.
            open_run(page)
            assert page.locator(".notion-owner-controls").count() == 1

            dimensions = page.evaluate("({scroll:document.documentElement.scrollWidth,client:document.documentElement.clientWidth})")
            assert dimensions["scroll"] <= dimensions["client"], f"Desktop horizontal overflow: {dimensions}"
            assert not state["blocked"], f"Non-loopback browser destinations were attempted: {state['blocked']}"
            assert not page_errors, f"Browser errors: {page_errors}"
            browser.close()
        print(json.dumps({
            "result": "PASS", "workspace_id": workspace, "run_id": run_id, "run_version": run_version,
            "viewport_width": args.width, "horizontal_overflow": False, "page_errors": page_errors,
            "external_requests_blocked": state["blocked"], "states": sorted(observed),
            "main_screenshot": str((args.screenshots / f"notion-{args.width}-02-synced-mapped.png").resolve()),
            "screenshots": shots, "screenshots_dir": str(args.screenshots.resolve()), "api_python": str(api_python),
        }))
        return 0
    finally:
        stop()
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
