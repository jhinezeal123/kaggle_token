"""Legacy get_session_logs MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def get_session_logs(account: str, kernel_session_id: int = None, kernel_ref: str = None, wait_seconds: int = 30) -> str:
        """Đọc logs REAL-TIME của session (không phải đợi chạy xong):
          - kernel_ref (owner/slug): resolve session id bằng web cookie (~1s, cả interactive/draft)
            rồi stream live;
          - kernel_session_id: stream live trực tiếp.
        Stream bằng Bearer token thẳng kaggle.com (cookie/401 không stream được). Footer kèm
        [status=.. sid=.. via=.. live=.. possibly_hung=..] — possibly_hung=yes nghĩa là session
        vẫn RUNNING nhưng không có log mới trong khoảng thời gian chờ."""
        return _out(pool.get_session_logs_core(account, kernel_session_id, kernel_ref, wait_seconds))
