# start_kaggle_ui.py — launcher: đảm bảo proxy + UI server chạy rồi mở trình duyệt.
# Dùng cho desktop shortcut (chạy bằng pythonw để không hiện cửa sổ console).
import os
import socket
import subprocess
import sys
import time
import webbrowser

BASE = os.path.dirname(os.path.abspath(__file__))
PROXY_PORT = 80
UI_PORT = 8765
UI_URL = 'http://127.0.0.1:%d/' % UI_PORT
LOG_DIR = os.path.join(BASE, 'logs')
os.makedirs(LOG_DIR, exist_ok=True)


def is_up(port, timeout=1.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def spawn_detached(args, logname):
    """Chạy 1 process tách rời (không phụ thuộc terminal), ghi log vào logs/."""
    log = open(os.path.join(LOG_DIR, logname), 'a', encoding='utf-8', errors='replace')
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    return subprocess.Popen(args, cwd=BASE, creationflags=flags,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)


def main():
    py = sys.executable or 'python'
    started = []
    if not is_up(PROXY_PORT):
        spawn_detached([py, os.path.join(BASE, 'proxy.py'), str(PROXY_PORT)], 'proxy.log')
        started.append('proxy')
    if not is_up(UI_PORT):
        spawn_detached([py, os.path.join(BASE, 'ui_server.py'), str(UI_PORT)], 'ui.log')
        started.append('ui')

    if started:
        print('Đã khởi động:', ', '.join(started))
    else:
        print('proxy + ui đã đang chạy.')

    # Chờ UI server sẵn sàng (tối đa 15s) rồi mở trình duyệt.
    deadline = time.time() + 15
    while time.time() < deadline:
        if is_up(UI_PORT):
            webbrowser.open(UI_URL)
            print('Mở UI:', UI_URL)
            return 0
        time.sleep(0.5)
    print('UI chưa lên sau 15s — xem logs/ui.log', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())