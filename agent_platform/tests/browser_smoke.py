"""Optional real-browser M1 acceptance check using disposable PostgreSQL databases.

Build the frontend first; set AGENT_TEST_DATABASE_URL as for test_postgres.py.
Run: python -m agent_platform.tests.browser_smoke --browser-channel msedge
Test records represent queued intents only; no notebook/provider is executed.
"""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

import httpx
from playwright.sync_api import expect, sync_playwright

from .test_postgres import platform as database_fixture
from agent_platform.apps.mcp import server as mcp_client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-channel", default=None)
    options = parser.parse_args()
    if not os.environ.get("AGENT_TEST_DATABASE_URL"):
        raise SystemExit("Set a dedicated local AGENT_TEST_DATABASE_URL before running the browser check")
    if not Path("agent_platform/frontend/dist/index.html").is_file():
        raise SystemExit("Build agent_platform/frontend before running the browser check")
    artifacts = Path(".runtime/browser-smoke")
    artifacts.mkdir(parents=True, exist_ok=True)
    fixture = database_fixture.__wrapped__()
    platform = next(fixture)
    process = None
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    platform.settings = replace(platform.settings, public_url=origin)
    env = {**os.environ, "AGENT_CATALOG_URL": platform.settings.catalog_url,
           "AGENT_AUTH_MODE": "local", "AGENT_LOCAL_USER": "local-user", "AGENT_PUBLIC_URL": origin}
    with (artifacts / "api.log").open("w", encoding="utf-8") as log:
        def start():
            current = subprocess.Popen([
                sys.executable, "-m", "uvicorn", "agent_platform.apps.api.main:app",
                "--host", "127.0.0.1", "--port", str(port), "--no-access-log",
            ], env=env, stdout=log, stderr=log)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if current.poll() is not None:
                    raise RuntimeError("Test API exited; inspect .runtime/browser-smoke/api.log")
                try:
                    if httpx.get(origin + "/health", timeout=1).status_code == 200:
                        return current
                except httpx.HTTPError:
                    pass
                time.sleep(.1)
            current.terminate()
            current.wait(timeout=5)
            raise RuntimeError("Test API did not become healthy")

        def stop(current):
            current.terminate()
            current.wait(timeout=5)

        try:
            process = start()
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=options.browser_channel, headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 850})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(origin)
                expect(page.get_by_role("heading", name="No workspace yet")).to_be_visible()
                # Add real network latency to verify feedback without replacing API responses.
                cdp = context.new_cdp_session(page)
                cdp.send("Network.enable")
                cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 250,
                         "downloadThroughput": 1_000_000, "uploadThroughput": 1_000_000})
                page.get_by_label("New workspace", exact=True).fill("Browser competition")
                page.get_by_label("Slug", exact=True).fill("browser-competition")
                page.get_by_role("button", name="Create workspace", exact=True).click()
                expect(page.get_by_role("button", name="Creating database…")).to_be_disabled()
                expect(page.get_by_label("Workspace", exact=True)).to_have_value(re.compile(r"ws_[0-9a-f]{32}"))
                cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 0,
                         "downloadThroughput": -1, "uploadThroughput": -1})
                workspace_id = page.get_by_label("Workspace", exact=True).input_value()
                prefix = f"/v1/workspaces/{workspace_id}"
                experiment = context.request.post(origin + prefix + "/experiments", data={
                    "name": "Browser baseline", "objective": "M1 persistence only", "code_ref": "test-fixture",
                    "notebook_path": "fixture.ipynb", "validation_scope": "subset",
                    "change_summary": "Browser test intent; no training performed",
                })
                assert experiment.status == 201
                run = context.request.post(origin + prefix + f"/experiments/{experiment.json()['id']}/runs",
                                           data={"provider": "local", "notes": "Disposable acceptance fixture"})
                assert run.status == 202
                # The browser receives the actual event stream and refreshes without a click.
                expect(page.get_by_role("heading", name="Browser baseline")).to_be_visible(timeout=10000)
                page.get_by_role("button", name="Cancel", exact=True).click()
                expect(page.get_by_role("button", name="Awaiting confirmation")).to_be_disabled(timeout=10000)
                expect(page.get_by_text("CANCEL_REQUESTED", exact=True)).to_be_visible()
                mcp_client.API = origin
                assert json.loads(mcp_client.workspace_list())[0]["id"] == workspace_id
                assert json.loads(mcp_client.experiments_list(workspace_id))[0]["id"] == experiment.json()["id"]
                assert json.loads(mcp_client.run_list(workspace_id))[0]["id"] == run.json()["id"]
                assert json.loads(mcp_client.run_get(workspace_id, run.json()["id"]))["status"] == "CANCEL_REQUESTED"
                assert json.loads(mcp_client.run_cancel(workspace_id, run.json()["id"]))["status"] == "CANCEL_REQUESTED"
                page.get_by_role("button", name="Experiments", exact=True).click()
                expect(page.get_by_role("heading", name="Experiments", exact=True)).to_be_visible()
                expect(page.get_by_role("heading", name="Browser baseline")).to_be_visible()
                page.get_by_label("New workspace", exact=True).fill("Duplicate")
                page.get_by_label("Slug", exact=True).fill("browser-competition")
                page.get_by_role("button", name="Create workspace", exact=True).click()
                expect(page.get_by_role("alert")).to_contain_text("slug")
                page.get_by_role("button", name="Dismiss error").click()
                page.get_by_role("button", name="Overview", exact=True).click()
                page.screenshot(path=str(artifacts / "desktop.png"), full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.get_by_role("button", name="Experiments", exact=True)).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(artifacts / "mobile.png"), full_page=True)
                page.goto("about:blank")
                stop(process)
                process = start()
                page.goto(origin)
                expect(page.get_by_label("Workspace", exact=True)).to_have_value(workspace_id)
                expect(page.get_by_role("heading", name="Browser baseline")).to_be_visible()
                expect(page.get_by_role("button", name="Awaiting confirmation")).to_be_disabled()
                assert not errors, errors
                browser.close()
            print("PASS: real-browser create/pending/errors/SSE/cancel/mobile/API-process-restart + 5 MCP tools; no page errors")
            print("Screenshots: .runtime/browser-smoke/desktop.png and mobile.png (ignored)")
        finally:
            if process and process.poll() is None:
                stop(process)
            fixture.close()


if __name__ == "__main__":
    main()
