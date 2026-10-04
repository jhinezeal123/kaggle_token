"""Focused acceptance for exact provider-state recovery and its bounded diagnostics.

Each case starts from a real prepared attempt: a pinned bundle, a durable intent and
the generated private notebook on disk. Only the provider reads are local fixtures, so
no network, vendor client or real credential is involved, and the account fixture is
an obviously fake KGAT value. The exact ids below are the ones an owner-run recovery
returned; they are asserted, never invented.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent_platform.execution.bundle import create_bundle
from agent_platform.infrastructure import kaggle_notebook_env as adapter
from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
from agent_platform.tests import test_kaggle_custom_policy as policy

REPO = policy.REPO
ACCOUNT = policy.ACCOUNT
USERNAME = policy.USERNAME
TOKEN = policy.TOKEN
RUN_ID = "run_" + "a" * 32
REF = f"{USERNAME}/ailab-{RUN_ID[4:]}"
TITLE = f"ailab-{RUN_ID[4:]}"
KERNEL_ID = 137020418
SCRIPT_VERSION_ID = 216410912
SESSION_ID = 355130369
EVALUATION = {"schema": "synthetic_mse", "version": "1", "metric": "mse", "direction": "minimize",
              "dataset": "synthetic", "split": "held-out", "scope": "one point", "seed": 17,
              "synthetic_data_policy": "synthetic only"}


def _spec() -> dict:
    source = REPO / "agent_platform" / "workloads" / "training_linear.py"
    return {"recipe": "training.linear_synthetic", "provider": "kaggle",
            "target_runtime": {"provider": "kaggle", "python": "3.12"},
            "source_path": "agent_platform/workloads/training_linear.py",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "workspace_id": "ws_fixture", "experiment_id": "exp_fixture",
            "notebook_type": "TRAINING", "task_subtype": "Training",
            "config": {"seed": 17, "steps": 20}, "evaluation": EVALUATION}


class RecoveryClient:
    """Local stand-in for the pinned client: it answers the recovery reads and records writes."""

    def __init__(self, username, token, *, source, overrides=None, saves=None):
        self.username = username
        self.token = token
        self.source = source
        self.overrides = overrides or {}
        self.saves = saves if saves is not None else []
        self.closed = False

    def identity(self):
        return {"active": True, "username": self.username}

    def get_kernel(self, owner, slug):
        view = {"ref": f"{owner}/{slug}", "author": USERNAME, "is_private": True,
                "version_number": 1, "source": self.source, "kernel_id": KERNEL_ID}
        view.update(self.overrides)
        return view

    def save_kernel(self, request):  # any call here would be a re-submission
        self.saves.append(request)
        raise AssertionError("recovery must never submit a second provider request")

    def close(self):
        self.closed = True


def prepared(tmp_path: Path, monkeypatch, *, status: str, overrides: dict | None = None,
             cookie: bool = True):
    """A real prepared attempt plus a fixture provider view for the exact version."""
    gate = policy.gate_for(tmp_path)
    bundle, digest = create_bundle(tmp_path / "artifacts", RUN_ID, _spec(), project_root=REPO)
    cookie_file = tmp_path / "web-session.json"
    cookie_file.write_text("{}", encoding="utf-8")
    credential = {"api_token": TOKEN}
    if cookie:
        credential["cookie_file"] = str(cookie_file)
    env = None
    client = None

    def factory(username, token):
        return client

    env = KaggleNotebookEnv(tmp_path / "packages",
                            lambda ref: ({"account_ref": ACCOUNT, "provider": "kaggle",
                                          "username": USERNAME, "identity_verified": True}
                                         if ref == ACCOUNT else None),
                            lambda ref: credential, client_factory=factory, launch_gate=gate)
    handle = env.prepare(str(bundle), RUN_ID, digest,
                         {"account_ref": ACCOUNT, "account_username": USERNAME})
    attempt_root = Path(json.loads(handle)["package_path"]).parent
    client = RecoveryClient(USERNAME, TOKEN,
                            source=(attempt_root / "kernel.ipynb").read_text(encoding="utf-8"),
                            overrides=overrides)
    view = {"kernel_id": KERNEL_ID, "script_version_id": SCRIPT_VERSION_ID,
            "kernel_session_id": SESSION_ID, "version": 1, "status": status,
            "history_status": status, "files": []}

    def remote_call(target, args, timeout):
        assert target == "agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view"
        return view

    monkeypatch.setattr(adapter, "_bounded_remote_call", remote_call)
    return env, handle, client, attempt_root


@pytest.mark.parametrize(("status", "expected"), [
    ("CANCEL_ACKNOWLEDGED", "RUNNING"),
    ("QUEUED", "RUNNING"),
    ("STARTING", "RUNNING"),
    ("RUNNING", "RUNNING"),
    ("NEW_SCRIPT", "RUNNING"),
    ("CANCEL_REQUESTED", "RUNNING"),
    ("COMPLETE", "SUCCEEDED"),
    ("COMPLETED", "SUCCEEDED"),
    ("FAILED", "FAILED"),
    ("CANCELLED", "CANCELLED"),
    ("TIMED_OUT", "TIMED_OUT"),
])
def test_exact_recovery_accepts_only_the_known_provider_states(tmp_path, monkeypatch, status, expected):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status=status)
    observation = env.inspect(handle)
    assert observation.state == expected
    # The exact attempt was recovered and durably recorded: version, script version,
    # kernel and session all come from the provider reads, not from the caller.
    receipt = json.loads((attempt_root / "receipt.json").read_text(encoding="utf-8"))
    assert (receipt["version"], receipt["script_version_id"], receipt["kernel_id"],
            receipt["session_id"]) == (1, SCRIPT_VERSION_ID, KERNEL_ID, SESSION_ID)
    assert receipt["actual_ref"] == REF
    assert receipt["intent_sha256"] and receipt["receipt_source_sha256"]
    assert client.saves == [] and client.closed is True
    assert observation.remote_ref == REF and observation.remote_run_id == str(SESSION_ID)
    if status == "CANCEL_ACKNOWLEDGED":
        # An acknowledged cancel proves the request was seen, never that the session
        # reached a terminal outcome.
        assert observation.state == "RUNNING"
        assert "awaiting exact terminal status" in observation.detail
    else:
        assert observation.state not in {"UNKNOWN"}


@pytest.mark.parametrize("status", ["UNKNOWN", "", "SOMETHING_NEW"])
def test_an_unrecognized_provider_state_is_never_recovered_evidence(tmp_path, monkeypatch, status):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status=status)
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert observation.remote_ref is None and observation.remote_run_id is None
    # The bounded cause is surfaced and the no-resubmission contract is preserved.
    assert "no resubmission was made" in observation.detail
    assert "known version/session state" in observation.detail
    assert "KGAT_" not in observation.detail and "token" not in observation.detail.casefold()
    assert client.saves == []


@pytest.mark.parametrize(("overrides", "cause"), [
    ({"is_private": False}, "does not prove this exact private attempt"),
    ({"author": "someone-else"}, "does not prove this exact private attempt"),
    ({"source": "{}"}, "does not prove this exact private attempt"),
    ({"ref": "someone-else/ailab-" + RUN_ID[4:]}, "does not prove this exact private attempt"),
    ({"version_number": 2}, "unexpected version history"),
])
def test_recovery_refuses_a_foreign_or_changed_source_and_reports_the_cause(
        tmp_path, monkeypatch, overrides, cause):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="RUNNING",
                                                overrides=overrides)
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert cause in observation.detail and "no resubmission was made" in observation.detail
    assert client.saves == []


def test_a_mismatched_or_malformed_exact_identity_never_becomes_a_receipt(tmp_path, monkeypatch):
    # The legacy read is the only source for a kernel id before recovery, so a different
    # positive id is adopted, then refused at the receipt boundary: no receipt, no ids.
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="RUNNING",
                                                 overrides={"kernel_id": KERNEL_ID + 1})
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert "does not prove this version's kernel, script version and session" in observation.detail
    assert observation.remote_ref is None and observation.remote_run_id is None
    assert client.saves == []


@pytest.mark.parametrize("broken", ["script_version_id", "kernel_session_id", "kernel_id", "version"])
def test_malformed_exact_ids_are_refused_before_any_receipt(tmp_path, monkeypatch, broken):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="RUNNING")
    original = adapter._bounded_remote_call

    def remote_call(target, args, timeout):
        view = dict(original(target, args, timeout))
        view[broken] = 0 if broken != "version" else 2
        return view

    monkeypatch.setattr(adapter, "_bounded_remote_call", remote_call)
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert "does not prove this version's kernel, script version and session" in observation.detail
    assert observation.remote_ref is None and observation.remote_run_id is None
    assert client.saves == []


def test_recovery_reports_a_missing_web_session_instead_of_swallowing_it(tmp_path, monkeypatch):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="RUNNING",
                                                cookie=False)
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert "no account web session is available for version recovery" in observation.detail
    assert client.saves == []


def test_cancel_acknowledged_stays_active_for_log_draining(tmp_path, monkeypatch):
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="CANCEL_ACKNOWLEDGED")
    assert env.inspect(handle).state == "RUNNING"
    delta = env.pull_logs(handle, "", 100)
    assert delta.entries == () and delta.has_more is False and delta.gap is False
    assert delta.generation == f"{REF}:v1:s{SESSION_ID}" and delta.next_cursor == ""
    with pytest.raises(RuntimeError, match="exact terminal session observation"):
        env.pull_logs(handle, "", 100, final=True)
    assert (attempt_root / "receipt.json").is_file()


def test_the_previous_accept_set_would_still_refuse_this_exact_state(tmp_path, monkeypatch):
    """Sensitivity: the state a live owner-run recovery actually returned was refused before.

    With the previously shipped accept-set restored, the same exact attempt, source
    proof and provider view are refused into UNKNOWN - so this fixture really does
    detect the defect it covers, and the fix is what lets the recovery succeed.
    """
    legacy = frozenset({"RUNNING", "COMPLETE", "COMPLETED", "SUCCEEDED",
                        "ERROR", "FAILED", "CANCELLED", "CANCELED"})
    monkeypatch.setattr(adapter, "_RECOGNIZED_STATUSES", legacy)
    env, handle, client, attempt_root = prepared(tmp_path, monkeypatch, status="CANCEL_ACKNOWLEDGED")
    observation = env.inspect(handle)
    assert observation.state == "UNKNOWN"
    assert not (attempt_root / "receipt.json").exists()
    assert "known version/session state" in observation.detail
    assert "no resubmission was made" in observation.detail
    assert client.saves == []


def test_one_explicit_status_vocabulary_covers_every_recognized_state():
    assert adapter._RECOGNIZED_STATUSES == adapter._ACTIVE_STATUSES | adapter._TERMINAL_STATUSES
    assert not adapter._ACTIVE_STATUSES & adapter._TERMINAL_STATUSES
    assert "CANCEL_ACKNOWLEDGED" in adapter._ACTIVE_STATUSES
    assert "STARTING" in adapter._ACTIVE_STATUSES
    assert "UNKNOWN" not in adapter._RECOGNIZED_STATUSES
    # Every terminal state has exactly one mapping in inspect, so no recognized state
    # can silently fall through to UNKNOWN.
    mapped = adapter._SUCCESS_STATUSES | adapter._FAILURE_STATUSES | adapter._CANCELLED_STATUSES | {"TIMED_OUT"}
    assert mapped == adapter._TERMINAL_STATUSES
    assert not (adapter._SUCCESS_STATUSES & adapter._FAILURE_STATUSES)
    assert not (adapter._FAILURE_STATUSES & adapter._CANCELLED_STATUSES)
    assert not (adapter._SUCCESS_STATUSES & adapter._CANCELLED_STATUSES)
    # A recovery accepts exactly the recognized states, never an unknown one.
    assert adapter._RECOGNIZED_STATUSES == (adapter._ACTIVE_STATUSES | adapter._TERMINAL_STATUSES)
