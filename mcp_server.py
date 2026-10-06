# MCP server quản lý nhiều account Kaggle (token KGAT_ trong thư mục này).
# Mọi request /api/v1/ đi qua proxy local (port 80, KAGGLE_API_ENVIRONMENT=LOCALHOST);
# proxy tôn trọng Authorization client nên đúng account được chọn.
#
# Toàn bộ logic nghiệp vụ nằm trong kaggle_pool.py (dùng chung với ui_server.py).
# File này chỉ là wrapper mỏng: khai báo MCP tools, delegate sang kaggle_pool, giữ
# NGUYÊN tên tool, chữ ký và shape JSON đầu ra.
import json
import os
import socket
import subprocess
import sys
from mcp.server.fastmcp import FastMCP
import kaggle_pool as pool

mcp = FastMCP('kaggle-accounts')

_PROXY_PORT = 80


def _ensure_proxy():
    """Self-heal sau reboot: nếu proxy Kaggle local (port 80) chưa chạy thì
    spawn detached (giống start_kaggle_ui.py) để tool MCP + script repo dùng
    được ngay khi Reasonix mở, không cần thao tác tay nào."""
    try:
        s = socket.socket()
        s.settimeout(1)
        try:
            s.connect(('127.0.0.1', _PROXY_PORT))
            return  # proxy đã chạy
        except OSError:
            pass
        finally:
            s.close()
        base = os.path.dirname(os.path.abspath(__file__))
        log_dir = os.path.join(base, 'logs')
        os.makedirs(log_dir, exist_ok=True)
        log = open(os.path.join(log_dir, 'proxy.log'), 'a', encoding='utf-8', errors='replace')
        flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        subprocess.Popen([sys.executable, os.path.join(base, 'proxy.py'), str(_PROXY_PORT)],
                         cwd=base, creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    except Exception:
        pass  # không bao giờ hạ MCP server vì sidecar


_ensure_proxy()


def _out(x):
    """dict -> JSON string; str -> trả nguyên (giữ shape cũ của MCP tools)."""
    return x if isinstance(x, str) else json.dumps(x, indent=1, ensure_ascii=False)


@mcp.tool()
def list_accounts() -> str:
    """Liệt kê tất cả account Kaggle trong pool (token KGAT) kèm trạng thái
    browser profile + web-session cookie."""
    return json.dumps(pool.list_accounts_public(), indent=1, ensure_ascii=False)


@mcp.tool()
def add_account(token: str, alias: str, browser: str = 'coccoc', timeout_minutes: int = 15,
                kaggle_username: str = None, kaggle_password: str = None) -> str:
    """Thêm account mới: ghi token file, tạo browser profile riêng.
    - CÓ credential (kaggle_username+kaggle_password): lưu cred + thử đăng nhập headless;
      nếu cần xác minh bổ sung hoặc auto-login lỗi thì mở cửa sổ đăng nhập.
    - KHÔNG có credential: mở cửa sổ headed để đăng nhập tay 1 lần."""
    has_creds = bool(kaggle_username and kaggle_password)
    res = pool.add_account_core(token, alias, browser, timeout_minutes, open_login=not has_creds)
    if has_creds:
        key = alias + '.txt'
        pool.store_credentials_core(key, kaggle_username, kaggle_password)
        auto = pool.auto_login_core(key)
        res['auto_login'] = auto
        if auto.get('status') == 'ok':
            res['note'] = 'Đã lưu credential + TỰ đăng nhập thành công. Cookie hết hạn sẽ tự login lại.'
        else:
            res['note'] = ('Đã lưu credential nhưng auto-login chưa xong (%s). '
                           'Mở cửa sổ login tay 1 lần.' % auto.get('status'))
            try:
                pool.login_account_core(key, timeout_minutes)
            except Exception:
                pass
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def store_credentials(account: str, kaggle_username: str = None,
                      kaggle_password: str = None) -> str:
    """Lưu credential auto-login cho account (chỉ ghi những field khác None).
    kaggle_username+kaggle_password: để tự đăng nhập Kaggle khi cookie hết hạn."""
    return json.dumps(pool.store_credentials_core(account, kaggle_username, kaggle_password),
                      ensure_ascii=False)


@mcp.tool()
def login_account(account: str, timeout_minutes: int = 15) -> str:
    """Mở cửa sổ headed 1 lần để đăng nhập Kaggle trong profile riêng của account.
    Tool trả về ngay (cửa sổ mở nền). Sau khi đăng nhập xong chạy get_web_session."""
    return json.dumps(pool.login_account_core(account, timeout_minutes), ensure_ascii=False)


@mcp.tool()
def get_web_session(account: str, headless: bool = True) -> str:
    """Lấy/làm mới web-session cookie cho account từ browser profile riêng (mặc định HEADLESS)."""
    return json.dumps(pool.get_web_session_core(account, headless), indent=1, ensure_ascii=False)


@mcp.tool()
def remove_account(account: str, delete_profile: bool = False) -> str:
    """Gỡ account khỏi registry. delete_profile=True cũng xóa profile dir.
    KHÔNG xóa token file (token file gốc v.v.)."""
    return json.dumps(pool.remove_account_core(account, delete_profile=delete_profile, delete_token=False),
                      ensure_ascii=False)


@mcp.tool()
def get_quota() -> str:
    """Xem quota GPU/TPU tuần của TẤT CẢ account trong pool (giờ đã dùng / còn lại / tổng).
    Chạy song song, dùng KaggleApi cache theo account."""
    return json.dumps(pool.quota_all(), indent=1, ensure_ascii=False)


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


@mcp.tool()
def resolve_session_id(account: str, kernel_ref: str, version_number: int = 0, wait_seconds: int = 120) -> str:
    """Resolve kernel_session_id (= run.id của version) qua web-session cookie (/api/i/).
    Cookie THIẾU/HẾT HẠN sẽ TỰ get_web_session headless trước (hồi phục); chỉ khi
    profile cũng không còn login mới cần login_account. Kèm cookie_expires +
    cookie_refresh_needed để biết trước khi nào cần đăng nhập lại.
    version_number=0 chỉ lấy kernel_id."""
    return json.dumps(pool.resolve_session_core(account, kernel_ref, version_number, wait_seconds),
                      indent=1, ensure_ascii=False)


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


@mcp.tool()
def push_notebook(account: str, folder: str, accelerator: str = None, timeout: int = None) -> str:
    """Push notebook/script từ folder (kernel-metadata.json + code file) lên account.
    Push vừa save version vừa chạy NON-INTERACTIVE (SAVE_AND_RUN_ALL) — chỉ 1 session.
    Đi bằng TOKEN (SaveKernel không tồn tại trên /api/i/ web — đã probe; không có đường
    cookie cho push). Response là raw JSON của SaveKernel kèm 'via': 'token'.
    Gặp lỗi trần session ('Maximum batch GPU session count...') thì kèm 'blocking_sessions'
    = các session batch đang chiếm slot (có kernel_session_id để hủy ngay) + 'quota_limits'."""
    return _out(pool.push_notebook_core(account, folder, accelerator, timeout))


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


from mvp0_mcp_tools import register_mvp0_tools
register_mvp0_tools(mcp)

if __name__ == '__main__':
    mcp.run()
