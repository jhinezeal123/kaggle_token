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


from interface_old.tools import register
register(mcp)

if __name__ == "__main__":
    mcp.run()
