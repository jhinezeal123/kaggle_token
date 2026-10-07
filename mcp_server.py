"""Stable MCP entrypoint: legacy tools and the small AI Scientist SSH interface."""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP('kaggle-accounts')

def _ensure_proxy():
    from proxy_control import ensure_proxy
    ensure_proxy()


from interface_old.tools import register
register(mcp)
from interface_ai_scientist.mcp_tools import register as register_ai_scientist
register_ai_scientist(mcp)

if __name__ == "__main__":
    _ensure_proxy()
    mcp.run()
