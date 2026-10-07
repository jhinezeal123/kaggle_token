"""One MCP tool prepares a Kaggle SSH session and waits for connection readiness."""
from types import SimpleNamespace
from pathlib import Path
from . import session


def register(mcp):
    @mcp.tool()
    def kaggle_ssh_start(account: str, ttl_seconds: int = 480, accelerator: str = 'cpu',
                         competition_sources: list[str] | None = None,
                         dataset_sources: list[str] | None = None, wait_seconds: int = 240,
                         session_id: str | None = None) -> dict:
        """Submit one private Kaggle bootstrap, wait for SSH, and return its terminal command.

        Accelerators: cpu, NvidiaTeslaT4 (T4 x2), TpuV5E8, TpuV6E8.
        gpu/NvidiaT4 select T4; tpu selects v5e-8. Tokyo is the selected relay.
        With session_id, ONLY wait/reconnect to that saved session, never submit.
        Its accelerator, TTL and sources remain the saved values. Account must match.
        On PENDING or UNKNOWN, reuse the returned session_id in this tool.
        A new call without session_id starts a new session; no automatic resubmission.
        Code, logs, files and STOP marker are handled in the persistent SSH terminal.
        """
        if type(ttl_seconds) is not int or ttl_seconds < 60:
            raise ValueError('Choose a bootstrap TTL of at least 60 seconds')
        if type(wait_seconds) is not int or wait_seconds < 1:
            raise ValueError('SSH wait must be a positive number of seconds')
        accelerator = session.accelerator_name(accelerator)
        for sources in (competition_sources or [], dataset_sources or []):
            if not isinstance(sources, list) or any(not isinstance(item, str) or not item
                    or len(item) > 500 or any(c in item for c in '\r\n') for item in sources):
                raise ValueError('Invalid Kaggle source references')
        if session_id is not None:
            state = session.state_for(session_id)
            selected_account, _ = session.account_store.resolve(account)
            if state['account'] != selected_account:
                raise ValueError('Saved SSH session belongs to another account')
            if not (Path(state['root']) / 'submit-intent.json').is_file():
                return {**session.descriptor(state), 'submission_status': 'NOT_SUBMITTED',
                        'ssh_status': 'NOT_STARTED', 'required_action': 'This saved session has not been submitted.'}
        else:
            args = SimpleNamespace(account=account, config=None, state_root=session.DEFAULT_STATE,
                                   ttl=ttl_seconds, accelerator=accelerator,
                                   competition_sources=competition_sources or [], dataset_sources=dataset_sources or [])
            state = session.prepare(args)
            try:
                session.push(state)
            except Exception as exc:
                attempted = (Path(state['root']) / 'submit-intent.json').is_file()
                return {**session.descriptor(state),
                        'submission_status': 'UNKNOWN' if attempted else 'NOT_SUBMITTED',
                        'ssh_status': 'NOT_CHECKED',
                        'error_type': type(exc).__name__,
                        'required_action': ('Call kaggle_ssh_start with this session_id to check SSH without submitting again.'
                                            if attempted else 'Resolve the local SDK/proxy error before submitting.')}
        result = {**session.descriptor(state),
                  'submission_status': state.get('submission_status', 'UNKNOWN')}
        try:
            return {**result, **session.connect(state, wait_seconds)}
        except (TimeoutError, OSError, RuntimeError) as exc:
            return {**result, 'ssh_status': 'PENDING' if isinstance(exc, TimeoutError) else 'UNAVAILABLE',
                    'error_type': type(exc).__name__,
                    'required_action': 'Call kaggle_ssh_start with this session_id to check SSH without submitting again.'}
