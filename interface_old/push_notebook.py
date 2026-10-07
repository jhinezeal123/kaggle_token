"""Legacy push_notebook MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def push_notebook(account: str, folder: str, accelerator: str = None, timeout: int = None) -> str:
        """Push notebook/script từ folder (kernel-metadata.json + code file) lên account.
        Push vừa save version vừa chạy NON-INTERACTIVE (SAVE_AND_RUN_ALL) — chỉ 1 session.
        Đi bằng TOKEN (SaveKernel không tồn tại trên /api/i/ web — đã probe; không có đường
        cookie cho push). Response là raw JSON của SaveKernel kèm 'via': 'token'.
        Gặp lỗi trần session ('Maximum batch GPU session count...') thì kèm 'blocking_sessions'
        = các session batch đang chiếm slot (có kernel_session_id để hủy ngay) + 'quota_limits'."""
        return _out(pool.push_notebook_core(account, folder, accelerator, timeout))
