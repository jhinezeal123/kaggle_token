"""Start the existing local account proxy explicitly and wait for readiness."""
from pathlib import Path
import socket
import subprocess
import sys
import time


def ensure_proxy():
    def ready():
        try:
            with socket.create_connection(('127.0.0.1', 80), timeout=0.5):
                return True
        except OSError:
            return False
    if ready():
        return
    root = Path(__file__).resolve().parent
    logs = root / 'logs'
    logs.mkdir(exist_ok=True)
    with (logs / 'proxy.log').open('ab') as output:
        process = subprocess.Popen([sys.executable, str(root / 'proxy.py'), '80'], cwd=root,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if ready():
            return
        if process.poll() is not None:
            break
        time.sleep(0.1)
    raise RuntimeError('Kaggle account proxy did not become ready; read logs/proxy.log')
