"""Thin, authenticated client of workspace-scoped application APIs."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from mcp.server.fastmcp import FastMCP

API = os.environ.get("AGENT_PLATFORM_API", "http://127.0.0.1:8780").rstrip("/")
mcp = FastMCP("ai-experiment-workspace")


def _scope(workspace_id):
    return "/v1/workspaces/" + urllib.parse.quote(workspace_id, safe="")


def _call(method, path, body=None):
    headers = {"Content-Type": "application/json"}
    if os.environ.get("AGENT_PLATFORM_SESSION"):
        headers["Cookie"] = "__Host-ailab_session=" + os.environ["AGENT_PLATFORM_SESSION"]
    if os.environ.get("AGENT_PLATFORM_CSRF"):
        headers["X-AI-Lab-CSRF"] = os.environ["AGENT_PLATFORM_CSRF"]
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(API + path, data=data, method=method, headers=headers), timeout=10) as response:
            return json.dumps(json.loads(response.read()), ensure_ascii=False)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API {exc.code}: {raw}") from exc


@mcp.tool()
def workspace_list() -> str:
    """List workspaces visible to the authenticated user."""
    return _call("GET", "/v1/workspaces")


@mcp.tool()
def experiments_list(workspace_id: str) -> str:
    return _call("GET", _scope(workspace_id) + "/experiments")


@mcp.tool()
def run_list(workspace_id: str) -> str:
    return _call("GET", _scope(workspace_id) + "/runs")


@mcp.tool()
def run_get(workspace_id: str, run_id: str) -> str:
    return _call("GET", _scope(workspace_id) + "/runs/" + urllib.parse.quote(run_id, safe=""))


@mcp.tool()
def run_cancel(workspace_id: str, run_id: str) -> str:
    """Request cancellation. CANCEL_REQUESTED still awaits terminal confirmation."""
    return _call("POST", _scope(workspace_id) + "/runs/" + urllib.parse.quote(run_id, safe="") + "/cancel")


if __name__ == "__main__":
    mcp.run()
