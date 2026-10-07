"""Legacy list_accounts MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def list_accounts() -> str:
        """Liệt kê tất cả account Kaggle trong pool (token KGAT) kèm trạng thái
        browser profile + web-session cookie."""
        return json.dumps(pool.list_accounts_public(), indent=1, ensure_ascii=False)
