"""Thin, authenticated client of workspace-scoped application APIs."""
import json
import os
import urllib.parse

from mcp.server.fastmcp import FastMCP
from agent_platform.sdk.client import ApiClient

mcp = FastMCP("ai-experiment-workspace")
client = ApiClient(session=os.environ.get("AGENT_PLATFORM_SESSION"), csrf=os.environ.get("AGENT_PLATFORM_CSRF"))


def _scope(workspace_id):
    return "/v1/workspaces/" + urllib.parse.quote(workspace_id, safe="")


def _call(method, path, body=None):
    return json.dumps(client.call(method, path, body), ensure_ascii=False)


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
