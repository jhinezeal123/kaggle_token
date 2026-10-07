"""Legacy list_sessions MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def list_sessions(account: str, include_finished: bool = False) -> str:
        """Session đang hoạt động của account — nguồn chuẩn là Kaggle ListKernelSessions (đúng cái
        Kaggle dùng để áp trần session), KHÔNG gom nhóm theo kernel và KHÔNG chỉ lấy version mới
        nhất, nên thấy cả session của version CŨ đang chạy (bug cũ: 1 dòng/kernel -> che mất session
        đang chiếm slot). Trả {total_count, quota_limits, sessions:[{ref, title,
        kernel_session_id, kernel_version_number, version_type(BATCH|INTERACTIVE), accelerator,
        status, last_run_time}]}; quota_limits.gpuBatch chính là con số trong lỗi 'Maximum batch GPU
        session count of N reached'. include_finished=True: quét thêm lịch sử mọi run của mọi kernel
        (chậm hơn nhiều) vào 'finished' để chẩn đoán; run đã kết thúc KHÔNG chiếm slot."""
        return json.dumps(pool.running_sessions(account, include_finished), indent=1, ensure_ascii=False)
