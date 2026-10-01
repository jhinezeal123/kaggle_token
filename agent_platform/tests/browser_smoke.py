"""Optional real-browser acceptance against disposable SQLite and a local CPU job.

Install Playwright as a QA-only dependency, build agent_platform/frontend, then run:
  python -m agent_platform.tests.browser_smoke --api-python .venv/Scripts/python.exe
The script is desktop-only, starts/stops only its own API process, and never calls an external provider.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PROJECT = Path(__file__).resolve().parents[2]


def _request(url, method="GET", body=None):
    data=json.dumps(body).encode() if body is not None else None
    request=urllib.request.Request(url,data=data,method=method,headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(request,timeout=8) as response:return json.loads(response.read())


def main(argv=None):
    parser=argparse.ArgumentParser(description="Desktop browser smoke using temporary SQLite and offline account fixtures")
    parser.add_argument("--api-python",type=Path,default=Path(sys.executable),help="Python interpreter for the owned API process")
    parser.add_argument("--browser-channel",help="Playwright desktop channel, for example msedge or chrome")
    parser.add_argument("--browser-executable",type=Path,help="Explicit desktop browser executable path")
    parser.add_argument("--width",type=int,choices=(1366,1440),default=1440)
    parser.add_argument("--screenshots",type=Path,default=PROJECT/".runtime"/"browser-smoke")
    args=parser.parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:raise SystemExit("Optional QA dependency missing: install Playwright in this environment") from exc
    api_python=args.api_python if args.api_python.is_absolute() else (PROJECT/args.api_python).resolve()
    if not api_python.is_file():raise SystemExit(f"API Python interpreter does not exist: {api_python}")
    args.screenshots.mkdir(parents=True,exist_ok=True)
    with socket.socket() as sock:sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    origin=f"http://127.0.0.1:{port}"
    temp=Path(tempfile.mkdtemp(prefix="ailab-browser-smoke-"))
    env={key:os.environ[key] for key in ("PATH","SystemRoot","WINDIR","TEMP","TMP","SystemDrive") if key in os.environ}
    env.update({"PYTHONPATH":str(PROJECT),"AGENT_CATALOG_PATH":str(temp/"catalog.sqlite3"),"AGENT_AUTH_MODE":"local","AGENT_LOCAL_USER":"browser-smoke","AGENT_PUBLIC_URL":origin})
    options={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {"start_new_session":True}
    process=subprocess.Popen([str(api_python),"-m","uvicorn","agent_platform.apps.api.main:app","--host","127.0.0.1","--port",str(port),"--no-access-log"],cwd=PROJECT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**options)
    def stop():
        if process.poll() is None:
            process.send_signal(signal.CTRL_BREAK_EVENT if os.name=="nt" else signal.SIGTERM)
            try:process.wait(timeout=8)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
    try:
        deadline=time.monotonic()+25
        while time.monotonic()<deadline:
            if process.poll() is not None:raise RuntimeError("Owned API process exited during startup")
            try:
                _request(origin+"/health");break
            except (OSError,urllib.error.URLError):time.sleep(.1)
        else:raise TimeoutError("Owned API did not become healthy")
        cli_env=dict(env)
        def cli(*command):
            result=subprocess.run([str(api_python),"-m","agent_platform.apps.cli","--project",str(PROJECT),"--api",origin,"--json",*command],cwd=temp,env=cli_env,capture_output=True,text=True,timeout=30)
            if result.returncode:raise RuntimeError(f"CLI {' '.join(command)} failed: {result.stdout} {result.stderr}")
            return json.loads(result.stdout)
        ws=cli("workspace","create","Browser acceptance","browser-acceptance");workspace=ws["id"]
        experiment=_request(origin+f"/v1/workspaces/{workspace}/experiments","POST",{"name":"Browser CPU sample","objective":"verify real local browser path","code_ref":"local","config":{"recipe":"training.linear_synthetic","run_config":{"steps":12,"seed":0,"preflight":True}}})
        started=cli("--workspace",workspace,"run","start",experiment["id"],"--provider","local","--steps","12","--seed","0","--preflight","--idempotency-key","browser-smoke-local-run")
        run_id=started["id"]
        deadline=time.monotonic()+40;record=None
        while time.monotonic()<deadline:
            record=_request(origin+f"/v1/workspaces/{workspace}/runs/{run_id}")
            if record["status"] in {"SUCCEEDED","FAILED","TIMED_OUT"}:break
            time.sleep(.2)
        if not record or record["status"]!="SUCCEEDED":raise AssertionError(f"Real local run did not succeed: {record}")
        from agent_platform.infrastructure.persistence.catalog import Catalog
        catalog=Catalog(Path(env["AGENT_CATALOG_PATH"]))
        with catalog._connect() as connection:
            connection.execute("DELETE FROM account_snapshots")
        catalog.save_local_account_snapshot({"account_ref":"browser-fixture.txt","provider":"kaggle","alias":"browser-fixture",
            "username":None,"credential_present":False,"identity_verified":False,"state":"CREDENTIAL_MISSING",
            "required_action":"Restore the registered Kaggle API token through the existing account setup flow",
            "capabilities":{"remote_execution":"DISABLED_UNTIL_G1","checkpoint":"UNVERIFIED","live_logs":"UNVERIFIED","cancel":"UNVERIFIED"}})
        account_cache=_request(origin+"/v1/accounts")
        assert account_cache and all(not row.get("identity_verified") and row.get("capabilities",{}).get("remote_execution")!="AVAILABLE" for row in account_cache),account_cache
        page_errors=[]
        with sync_playwright() as playwright:
            launch={"headless":True}
            if args.browser_channel:launch["channel"]=args.browser_channel
            if args.browser_executable:launch["executable_path"]=str(args.browser_executable)
            browser=playwright.chromium.launch(**launch);page=browser.new_page(viewport={"width":args.width,"height":1000},color_scheme="dark")
            page.on("pageerror",lambda error:page_errors.append(str(error)))
            page.goto(origin,wait_until="networkidle",timeout=30000)
            page.locator("#workspace").wait_for(timeout=15000)
            row=page.get_by_role("button",name=re.compile(re.escape(run_id[:16])))
            row.wait_for(timeout=20000);row.click()
            page.get_by_text("SUCCEEDED",exact=True).first.wait_for(timeout=20000)
            page.get_by_text("Measured results",exact=True).wait_for(timeout=10000)
            page.get_by_text("report.md",exact=False).wait_for(timeout=10000)
            page.get_by_role("button",name="Resources").click()
            page.get_by_text("browser-fixture.txt",exact=False).wait_for(timeout=10000)
            page.get_by_text("Credential missing",exact=True).wait_for(timeout=10000)
            page.get_by_role("button",name="Refresh cached view").click()
            page.get_by_role("button",name="Experiments").click()
            enabled=page.locator('option[value="kaggle"]').evaluate("element=>element.disabled")
            assert enabled,"Kaggle selector enabled without a verified ready account"
            assert page.get_by_label("Run provider").input_value()=="local"
            page.get_by_role("button",name="Switch to light theme").click()
            page.screenshot(path=str(args.screenshots/f"desktop-{args.width}-light.png"),full_page=True)
            page.get_by_role("button",name="Switch to dark theme").click()
            page.screenshot(path=str(args.screenshots/f"desktop-{args.width}-dark.png"),full_page=True)
            dimensions=page.evaluate("({scroll:document.documentElement.scrollWidth,client:document.documentElement.clientWidth})")
            assert dimensions["scroll"]<=dimensions["client"],f"Desktop horizontal overflow: {dimensions}"
            assert not page_errors, f"Browser errors: {page_errors}"
            browser.close()
        print(json.dumps({"result":"PASS","workspace_id":workspace,"run_id":run_id,"run_status":record["status"],"viewport_width":args.width,"horizontal_overflow":False,"page_errors":page_errors,"screenshots":str(args.screenshots.resolve()),"api_python":str(api_python)}))
        return 0
    finally:
        stop()
        import shutil
        shutil.rmtree(temp,ignore_errors=True)


if __name__=="__main__":raise SystemExit(main())
