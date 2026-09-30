"""Thin MCP adapter.

MCP deliberately talks to the public Application API instead of importing Kaggle
internals. Low-level cookie/session/token operations stay private to providers.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from mcp.server.fastmcp import FastMCP


API = os.environ.get("AGENT_PLATFORM_API", "http://127.0.0.1:8780").rstrip("/")
mcp = FastMCP("ai-lab-agent-platform")


def _call(method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API {exc.code}: {raw}") from exc


@mcp.tool()
def workspace_list() -> str:
    return json.dumps(_call("GET", "/v1/workspaces"), ensure_ascii=False, indent=2)


@mcp.tool()
def experiment_create(
    workspace_id: str,
    name: str,
    objective: str,
    actor_id: str,
    change_summary: str = "",
    notebook_path: str | None = None,
    code_ref: str | None = None,
    validation_scope: str = "unspecified",
) -> str:
    payload = {
        "workspace_id": workspace_id,
        "name": name,
        "objective": objective,
        "actor_id": actor_id,
        "change_summary": change_summary,
        "notebook_path": notebook_path,
        "code_ref": code_ref,
        "validation_scope": validation_scope,
    }
    return json.dumps(_call("POST", "/v1/experiments", payload), ensure_ascii=False, indent=2)


@mcp.tool()
def experiment_run(
    experiment_id: str,
    actor_id: str,
    provider: str = "kaggle",
    account_ref: str | None = None,
    accelerator: str | None = None,
) -> str:
    payload = {
        "actor_id": actor_id,
        "provider": provider,
        "account_ref": account_ref,
        "accelerator": accelerator,
    }
    return json.dumps(_call("POST", f"/v1/experiments/{experiment_id}/runs", payload), ensure_ascii=False, indent=2)


@mcp.tool()
def run_list(workspace_id: str = "") -> str:
    suffix = "?workspace_id=" + urllib.parse.quote(workspace_id) if workspace_id else ""
    return json.dumps(_call("GET", "/v1/runs" + suffix), ensure_ascii=False, indent=2)


@mcp.tool()
def run_get(run_id: str) -> str:
    return json.dumps(_call("GET", f"/v1/runs/{run_id}"), ensure_ascii=False, indent=2)


@mcp.tool()
def run_cancel(run_id: str, actor_id: str) -> str:
    return json.dumps(
        _call("POST", f"/v1/runs/{run_id}/cancel", {"actor_id": actor_id}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def compute_status() -> str:
    return json.dumps(_call("GET", "/v1/compute/providers"), ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run()
