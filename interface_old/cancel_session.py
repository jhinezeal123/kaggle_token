"""Legacy cancel_session MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def cancel_session(account: str, kernel_session_id: int = None, kernel_ref: str = None, version_number: int = 0) -> str:
        """Hủy (cancel) session — COOKIE-FIRST (web-session), fallback token — và XÁC MINH kết quả:
          - kernel_session_id: hủy đúng session đó (đường đáng tin nhất, nên dùng khi đã có id);
          - kernel_ref + version_number: resolve ĐÚNG run của version đó rồi hủy;
          - kernel_ref (không version): hủy MỌI session đang sống của kernel (mọi version) — đúng
            thao tác 'dọn session cũ trước khi push'.
        'cancelled' là kết quả THẬT từ server (không hardcode); kèm 'verified_gone'
        (true|false|'unverified' — đọc lại trạng thái sau khi hủy), 'noop': true khi session đã
        kết thúc từ trước (không chiếm slot), 'via': 'cookie'|'token'. Khi kernel_ref không có
        session sống, kết quả kèm 'finished' liệt kê các run đã xong."""
        return json.dumps(pool.cancel_core(account, kernel_session_id, kernel_ref, version_number),
                          indent=1, ensure_ascii=False)
