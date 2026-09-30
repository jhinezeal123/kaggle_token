import mcp_server, time
print("parent (mcp_server) alive; proxy spawned by _ensure_proxy", flush=True)
time.sleep(40)
print("parent exiting", flush=True)
