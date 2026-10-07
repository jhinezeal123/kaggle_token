"""Legacy remove_account MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def remove_account(account: str, delete_profile: bool = False) -> str:
        """Gỡ account khỏi registry. delete_profile=True cũng xóa profile dir.
        KHÔNG xóa token file (token file gốc v.v.)."""
        return json.dumps(pool.remove_account_core(account, delete_profile=delete_profile, delete_token=False),
                          ensure_ascii=False)
