"""Legacy get_quota MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def get_quota() -> str:
        """Xem quota GPU/TPU tuần của TẤT CẢ account trong pool (giờ đã dùng / còn lại / tổng).
        Chạy song song, dùng KaggleApi cache theo account."""
        return json.dumps(pool.quota_all(), indent=1, ensure_ascii=False)
