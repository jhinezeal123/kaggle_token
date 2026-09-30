import pytest

from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus


def test_run_state_machine_rejects_terminal_restart():
    run = Run(workspace_id="ws", experiment_id="exp", provider="kaggle", requested_by="u")
    run.transition(RunStatus.QUEUED)
    run.transition(RunStatus.RUNNING)
    run.transition(RunStatus.SUCCEEDED)
    with pytest.raises(ValueError):
        run.transition(RunStatus.RUNNING)


def test_progress_is_bounded():
    run = Run(workspace_id="ws", experiment_id="exp", provider="kaggle", requested_by="u")
    with pytest.raises(ValueError):
        run.update_progress(1.5)
