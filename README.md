# Kaggle account manager and AI Scientist SSH interface

The MCP launch path remains D:\Documents\kaggle_token\mcp_server.py.
Existing tools live in interface_old. The new AI Scientist interface starts
Kaggle SSH through a fixed Tokyo Tailcat relay.

## Layout

```text
kaggle_token/
  mcp_server.py                  # stable MCP entrypoint
  account_store.py               # shared profile token/config access
  proxy.py / proxy_control.py    # account-aware proxy and explicit startup
  interface_old/                 # existing MCP tools and compatibility helpers
  interface_ai_scientist/        # SDK push, Tailcat bootstrap, SSH connection
  auto_login/                    # browser login and cookie recovery
  profiles/
    accounts.json               # account aliases and file paths
    credentials.json            # editable Kaggle username/password
    <profile>/
      token.txt
      web-session.json
      ...                       # browser profile data
```

agent_platform has been removed. Its Codex runtime is now owned by
D:\Documents\AI-Scientist-v2\ai_scientist\workbench\agents.
Root kaggle_pool.py, web_session.py and mvp0_mcp_tools.py remain compatibility
entrypoints; their implementation lives in the interface/login directories.

## Account configuration

Edit D:\Documents\kaggle_token\profiles\credentials.json:

```json
{
  "version": 1,
  "accounts": {
    "jhin_access_token.txt": {
      "username": "huynhtrungcuong",
      "password": "YOUR_KAGGLE_PASSWORD"
    }
  }
}
```

Keep the other account entries. Previously saved passwords were migrated;
accounts without one have an empty string. Recovery reads this file each time,
so edits do not require restarting the server. Kaggle CAPTCHA or additional
verification still requires completing browser login.

Tokens, cookies and configuration remain ignored by Git. Canonical aliases
such as jhin_access_token.txt remain valid after moving tokens into profiles.

## Start

```powershell
Set-Location D:\Documents\kaggle_token
& .\.venv\Scripts\python.exe mcp_server.py
```

The legacy account UI still starts with start_kaggle_ui.py at
http://127.0.0.1:8765/. MCP and the new interface use the same proxy at port 80.

## AI Scientist

| New MCP tool | Action |
|---|---|
| kaggle_ssh_start | Prepare and submit one private bootstrap, wait for SSH, and return a local SSH config and terminal command. With session_id, reconnect to the saved session without submitting. |

Choose accelerator: cpu (default), NvidiaTeslaT4 (T4 x2), TpuV5E8 or TpuV6E8.
GPU/gpu/NvidiaT4 are aliases for T4; TPU/tpu selects v5e-8.
The former kaggle_ssh_connection tool is merged into kaggle_ssh_start.

Keep one SSH terminal open while editing and running the workload. Read logs
and transfer files over SSH/SFTP. Execute the returned stop_command in that
terminal to end the bootstrap; exiting the terminal alone does not end Kaggle.

Users choose each new session; there is no total session count cap. A saved
submission intent prevents replaying an ambiguous request for the same session.

[CLI and connection details](interface_ai_scientist/README.md).
The AI Scientist GUI still uses the compatibility tools. Switching its execution
workflow to the new SSH interface is a separate integration change.
