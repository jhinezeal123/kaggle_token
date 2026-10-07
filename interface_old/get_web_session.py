"""Legacy get_web_session MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def get_web_session(account: str, headless: bool = True) -> str:
        """Lấy/làm mới web-session cookie cho account từ browser profile riêng (mặc định HEADLESS)."""
        return json.dumps(pool.get_web_session_core(account, headless), indent=1, ensure_ascii=False)
