"""Register unchanged legacy tool contracts."""
from . import list_accounts, add_account, store_credentials, login_account, get_web_session, remove_account, get_quota, list_sessions, resolve_session_id, cancel_session, push_notebook, get_session_logs
from .workbench import register_mvp0_tools

def register(mcp):
    list_accounts.register(mcp)
    add_account.register(mcp)
    store_credentials.register(mcp)
    login_account.register(mcp)
    get_web_session.register(mcp)
    remove_account.register(mcp)
    get_quota.register(mcp)
    list_sessions.register(mcp)
    resolve_session_id.register(mcp)
    cancel_session.register(mcp)
    push_notebook.register(mcp)
    get_session_logs.register(mcp)
    register_mvp0_tools(mcp)
