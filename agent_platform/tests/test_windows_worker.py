"""Regression for request workers launched below a hidden stdio server."""
import os
from pathlib import Path
import subprocess
import sys
import pytest


@pytest.mark.skipif(os.name != 'nt', reason='Windows hidden process startup')
def test_hidden_parent_can_start_bounded_worker_and_return_binary():
    code = (
        'from agent_platform.infrastructure.kaggle_sdk_client import _bounded_child_call; '
        "assert _bounded_child_call('builtins:bytes', (257239,), 5) == (True, bytes(257239)); "
        "assert _bounded_child_call('builtins:int', ('invalid',), 5) == (False, 'ValueError'); "
        "print('ok')"
    )
    result = subprocess.run([sys.executable, '-c', code],
                            cwd=Path(__file__).resolve().parents[2],
                            capture_output=True, timeout=15,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert result.stdout.strip() == b'ok'
