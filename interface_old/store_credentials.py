"""Legacy store_credentials MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def store_credentials(account: str, kaggle_username: str = None,
                          kaggle_password: str = None) -> str:
        """Lưu credential auto-login cho account (chỉ ghi những field khác None).
        kaggle_username+kaggle_password: để tự đăng nhập Kaggle khi cookie hết hạn."""
        return json.dumps(pool.store_credentials_core(account, kaggle_username, kaggle_password),
                          ensure_ascii=False)
