"""Only bootstrap and connection discovery are exposed through MCP."""
import contextlib
import io
from types import SimpleNamespace
from pathlib import Path
from . import session


def register(mcp):
    @mcp.tool()
    def kaggle_ssh_start(account: str, ttl_seconds: int = 480, accelerator: str = 'cpu',
                         competition_sources: list[str] | None = None,
                         dataset_sources: list[str] | None = None) -> dict:
        """Explicitly start one private Kaggle SSH session using the selected account; Tokyo relay.

        No automatic resubmission. Obtain the connection with kaggle_ssh_connection.
        Code, logs, files and STOP marker are handled in the persistent SSH terminal.
        """
        if type(ttl_seconds) is not int or ttl_seconds < 60 or accelerator not in {'cpu', 'gpu'}:
            raise ValueError('Invalid bootstrap TTL or accelerator')
        for sources in (competition_sources or [], dataset_sources or []):
            if not isinstance(sources, list) or any(not isinstance(item, str) or not item
                    or len(item) > 500 or any(c in item for c in '\r\n') for item in sources):
                raise ValueError('Invalid Kaggle source references')
        args = SimpleNamespace(account=account, config=None, state_root=session.DEFAULT_STATE,
                               ttl=ttl_seconds, accelerator=accelerator,
                               competition_sources=competition_sources or [], dataset_sources=dataset_sources or [])
        with contextlib.redirect_stdout(io.StringIO()):
            state = session.prepare(args)
            try:
                session.push(state)
            except Exception as exc:
                attempted = (Path(state['root']) / 'submit-intent.json').is_file()
                return {**session.descriptor(state),
                        'submission_status': 'UNKNOWN' if attempted else 'NOT_SUBMITTED',
                        'error_type': type(exc).__name__,
                        'required_action': ('Inspect this session on Kaggle or try its SSH connection; do not replay its submit.'
                                            if attempted else 'Resolve the local SDK/proxy error before submitting.')}
        return {**session.descriptor(session.load(Path(state['root']) / 'state.json')),
                'submission_status': 'SUBMITTED'}

    @mcp.tool()
    def kaggle_ssh_connection(session_id: str) -> dict:
        """Wait for the existing session's SSH bootstrap and return a local SSH config path.

        Never submits a notebook. Reuse one terminal for the workload. Stop the
        Kaggle bootstrap by executing the returned stop_command in that terminal.
        """
        state = session.state_for(session_id)
        with contextlib.redirect_stdout(io.StringIO()):
            session.connect(state)
        return session.descriptor(state)
