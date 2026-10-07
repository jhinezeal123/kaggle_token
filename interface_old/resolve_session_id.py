"""Legacy resolve_session_id MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def resolve_session_id(account: str, kernel_ref: str, version_number: int = 0, wait_seconds: int = 120) -> str:
        """Resolve kernel_session_id (= run.id của version) qua web-session cookie (/api/i/).
        Cookie THIẾU/HẾT HẠN sẽ TỰ get_web_session headless trước (hồi phục); chỉ khi
        profile cũng không còn login mới cần login_account. Kèm cookie_expires +
        cookie_refresh_needed để biết trước khi nào cần đăng nhập lại.
        version_number=0 chỉ lấy kernel_id."""
        return json.dumps(pool.resolve_session_core(account, kernel_ref, version_number, wait_seconds),
                          indent=1, ensure_ascii=False)
