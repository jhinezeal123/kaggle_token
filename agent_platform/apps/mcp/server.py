"""Seven read/write tools over the shared local Platform API; import starts no runtime."""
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
def request_submit(workspace_id: str, text: str, task_kind: str = "TRAINING", agent_profile: str = "") -> str:
    """Persist a research request. Unconfigured agent profiles return WAITING_USER with the required action."""
    return _call("POST", _scope(workspace_id) + "/requests", {
        "text": text, "task_kind": task_kind, "agent_profile": agent_profile,
    })


@mcp.tool()
def run_list(workspace_id: str, limit: int = 100) -> str:
    """List a bounded page of saved runs in one workspace."""
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    return _call("GET", _scope(workspace_id) + f"/runs?limit={limit}")


@mcp.tool()
def run_get(workspace_id: str, run_id: str, sections: str = "summary", log_after: int = 0,
            log_limit: int = 100, metadata_after: int = 0, metadata_limit: int = 100) -> str:
    """Read a run and optionally bounded evidence sections; logs use a durable cursor."""
    allowed = {"summary", "artifacts", "comments", "logs", "timeline"}
    requested = {part.strip() for part in sections.split(",") if part.strip()}
    if not requested or requested - allowed:
        raise ValueError("sections must be comma-separated: summary,artifacts,comments,logs,timeline")
    if (not 0<=log_after<=1_000_000_000 or not 1 <= log_limit <= 500
            or not 0<=metadata_after<=1_000_000_000 or not 1 <= metadata_limit <= 500):
        raise ValueError("invalid log or metadata cursor/limit")
    scope, rid = _scope(workspace_id), urllib.parse.quote(run_id, safe="")
    result = {"run": client.call("GET", scope + "/runs/" + rid)}
    if "artifacts" in requested:
        result["artifacts"] = client.call("GET", scope + f"/runs/{rid}/artifacts?after={metadata_after}&limit={metadata_limit}")
    if "comments" in requested:
        result["comments"] = client.call("GET", scope + f"/runs/{rid}/comments?after={metadata_after}&limit={metadata_limit}")
    if "logs" in requested:
        result["logs"] = client.call("GET", scope + f"/runs/{rid}/logs?after={log_after}&limit={log_limit}")
    if "timeline" in requested:
        result["timeline"] = client.call("GET", scope + f"/events?aggregate_id={urllib.parse.quote(run_id,safe='')}&limit=200")
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def run_cancel(workspace_id: str, run_id: str) -> str:
    """Request cancellation; acknowledgement is not terminal confirmation."""
    return _call("POST", _scope(workspace_id) + "/runs/" + urllib.parse.quote(run_id, safe="") + "/cancel")


@mcp.tool()
def account_list() -> str:
    """Read cached account snapshots; this does not contact a provider."""
    return _call("GET", "/v1/accounts")


@mcp.tool()
def account_refresh(account_ref: str) -> str:
    """Queue an explicit refresh; current safe refresh checks local registered metadata only."""
    return _call("POST", "/v1/accounts/refresh", {"account_ref": account_ref})


if __name__ == "__main__":
    mcp.run()
