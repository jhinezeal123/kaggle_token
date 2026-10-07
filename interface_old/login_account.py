"""Legacy login_account MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def login_account(account: str, timeout_minutes: int = 15) -> str:
        """Mở cửa sổ headed 1 lần để đăng nhập Kaggle trong profile riêng của account.
        Tool trả về ngay (cửa sổ mở nền). Sau khi đăng nhập xong chạy get_web_session."""
        return json.dumps(pool.login_account_core(account, timeout_minutes), ensure_ascii=False)
