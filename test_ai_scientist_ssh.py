"""Offline bootstrap admission and real local Bash protocol checks."""
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from interface_ai_scientist import mcp_tools, session, terminal_remote


@pytest.fixture
def tool(tmp_path, monkeypatch):
    monkeypatch.setattr(session, 'DEFAULT_STATE', tmp_path)
    monkeypatch.setattr(session.account_store, 'resolve', lambda account: (account, {'username': 'fixture-owner'}))
    class Registry:
        def tool(self):
            def capture(fn):
                self.start = fn
                return fn
            return capture
    registry = Registry()
    mcp_tools.register(registry)
    return registry.start


def test_request_id_submits_once_and_reuses_saved_session(tool, tmp_path, monkeypatch):
    calls = []
    def prepare(args):
        root = tmp_path / args.request_id
        root.mkdir()
        state = {'run_id': args.request_id, 'root': str(root), 'account': args.account,
                 'kernel_ref': 'fixture-owner/ai-scientist-ssh-' + args.request_id[:12]}
        session.save(root / 'state.json', state)
        return state
    def push(state):
        calls.append(state['run_id'])
        session.save(Path(state['root']) / 'submit-intent.json', {'submitted': True})
    monkeypatch.setattr(session, 'prepare', prepare)
    monkeypatch.setattr(session, 'push', push)
    monkeypatch.setattr(session, 'descriptor', lambda state: {'session_id': state['run_id']})
    monkeypatch.setattr(session, 'connect', lambda state, wait: {'ssh_status': 'READY'})
    first = tool('fixture', request_id='a' * 32)
    assert tool('fixture', request_id='a' * 32) == first
    assert tool('fixture', session_id='a' * 32) == first
    assert calls == ['a' * 32]
    with pytest.raises(ValueError, match='another account'):
        tool('different', request_id='a' * 32)


def test_cancellation_before_admission_prevents_late_submit(tool, tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError('Cancelled bootstrap cannot submit')
    monkeypatch.setattr(session, 'prepare', forbidden)
    monkeypatch.setattr(session, 'push', forbidden)
    receipt = session.control('stop', 'b' * 32, 'fixture')
    assert receipt['stopped'] and receipt['status'] == 'not_submitted'
    assert tool('fixture', request_id='b' * 32)['submission_status'] == 'NOT_SUBMITTED'
    assert session.control('status', 'b' * 32, 'fixture')['stopped']


def test_submit_uncertainty_is_not_replayed(tool, tmp_path, monkeypatch):
    root = tmp_path / ('c' * 32)
    root.mkdir()
    session.save(root / 'state.json', {'run_id': 'c' * 32, 'account': 'fixture', 'root': str(root)})
    session.save(root / 'submit-intent.json', {'outcome': 'UNKNOWN'})
    monkeypatch.setattr(session, 'descriptor', lambda state: {'session_id': state['run_id']})
    monkeypatch.setattr(session, 'connect', lambda state, wait: {'ssh_status': 'READY'})
    monkeypatch.setattr(session, 'push', lambda state: pytest.fail('Must not replay'))
    assert tool('fixture', request_id='c' * 32)['ssh_status'] == 'READY'


def bash_path():
    for path in (Path('/bin/bash'), Path('C:/Program Files/Git/bin/bash.exe')):
        if path.is_file():
            return str(path)
    pytest.skip('Local Bash unavailable; do not create Kaggle for this test')


def test_persistent_bash_cwd_exports_env_files_and_redaction(tmp_path, monkeypatch):
    messages = []
    monkeypatch.setattr(terminal_remote, 'send', messages.append)
    monkeypatch.setenv('KAGGLE_TEST_TOKEN', 'fixture-secret-value')
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES', '0,1')
    terminal = terminal_remote.Terminal(tmp_path, shell=bash_path())
    def execute(command):
        return terminal.execute({'id': 'fixture', 'command': command, 'timeout': 5})
    try:
        assert execute('export MY_WORKING_VALUE=hello; cd source')['returncode'] == 0
        assert execute('printf "%s|%s|%s|%s\\n" "$MY_WORKING_VALUE" "${PWD##*/}" "$CUDA_VISIBLE_DEVICES" "$KAGGLE_TEST_TOKEN"')['returncode'] == 0
        text = ''.join(message['text'] for message in messages)
        assert 'hello|source|0,1|<redacted>' in text
        assert 'fixture-secret-value' not in text
        data = base64.b64encode(b'id,prediction\n1,7\n').decode()
        assert terminal.dispatch({'action': 'write', 'path': 'output/test.csv', 'data': data})['bytes'] == 18
        manifest = terminal.manifest(100)
        assert manifest['command_count'] == 2 and manifest['files'][0]['path'] == 'output/test.csv'
        assert terminal.dispatch({'action': 'read', 'path': 'output/test.csv'})['data'] == data
        assert terminal.dispatch({'action': 'stop'})['stop_requested']
        assert (tmp_path / 'STOP').exists()
        with pytest.raises(ValueError):
            terminal.path('../escape')
    finally:
        terminal.terminate()


def test_bash_timeout_kills_workload_and_does_not_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal_remote, 'send', lambda message: None)
    terminal = terminal_remote.Terminal(tmp_path, shell=bash_path())
    try:
        result = terminal.execute({'id': 'fixture', 'command': 'sleep 10', 'timeout': 1})
        assert result['timed_out'] and terminal.shell.poll() is not None
        with pytest.raises(RuntimeError, match='cannot be replayed'):
            terminal.execute({'id': 'fixture', 'command': 'echo replay', 'timeout': 1})
    finally:
        terminal.terminate()


def test_manifest_optional_budget_above_old_training_limit_and_chunked_hash(tmp_path):
    # File operations only; no shell, network, account or Kaggle session.
    terminal = terminal_remote.Terminal.__new__(terminal_remote.Terminal)
    terminal.root, terminal.command_count = tmp_path, 0
    (tmp_path / 'source').mkdir()
    (tmp_path / 'output').mkdir()
    data = b'x' * 10_000_001
    (tmp_path / 'output/model.bin').write_bytes(data)
    for limit in (None, 20_000_000):
        result = terminal.manifest(limit)
        assert result['total_bytes'] == len(data)
        assert result['files'][0]['sha256'] == __import__('hashlib').sha256(data).hexdigest()
    with pytest.raises(ValueError, match='budget'):
        terminal.manifest(100)
    for limit in (0, True, '100'):
        with pytest.raises(ValueError):
            terminal.manifest(limit)
