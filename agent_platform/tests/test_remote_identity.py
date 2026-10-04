"""Focused tests for the optional observed remote identity on a run.

Covers the port default, the Kaggle adapter's gate discipline, the generic
execution service's persistence/immutability/idempotency rules and that the local
adapter plus collection-before-success are untouched. Platform tests use a real
temporary SQLite catalog and workspace file through the shared fixture.
"""
from __future__ import annotations
import hashlib, time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.execution.bundle import create_bundle
from agent_platform.infrastructure.local_notebook_env import LocalNotebookEnv
from agent_platform.ports.notebook_env import (
    LogDelta, MonitorPolicy, OutputManifest, RunObservation)

PROJECT = Path(__file__).resolve().parents[2]
NOW = datetime.now(timezone.utc)


def _observed(**kw):
    kw.setdefault("state", "RUNNING")
    return RunObservation(observed_at=NOW, **kw)


def _spec(run_id):
    source = PROJECT / "agent_platform" / "workloads" / "training_linear.py"
    return {"recipe": "training.linear_synthetic",
            "source_path": "agent_platform/workloads/training_linear.py",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "workspace_id": "ws_fixture", "experiment_id": "exp_fixture",
            "notebook_type": "TRAINING", "task_subtype": "Training",
            "config": {"seed": 17, "steps": 20},
            "evaluation": {"schema": "synthetic_mse", "version": "1", "metric": "mse",
                           "direction": "minimize", "dataset": "synthetic",
                           "split": "held-out", "scope": "one point", "seed": 17,
                           "synthetic_data_policy": "synthetic only"}}


def _running_run(runtime, ws, run_id, actor_id, **fields):
    """A real persisted RUNNING run attached to a durable execution record."""
    experiment = runtime.experiments.create(
        workspace_id=ws.id, name=f"Identity {run_id[-6:]}", objective="prove observed identity",
        actor_id=actor_id)
    run = Run(id=run_id, workspace_id=ws.id, experiment_id=experiment.id, provider="kaggle",
              requested_by=actor_id,
              spec_snapshot={"execution_spec": {"evaluation": {"metric": "mse"}}}, **fields)
    run.transition(RunStatus.QUEUED); run.transition(RunStatus.STARTING); run.transition(RunStatus.RUNNING)
    runtime.run_repository.save(run)
    return run


class _DetachedEnv:
    """Detached provider whose observation and output collection are injected."""

    def __init__(self, observation, collect=None):
        self._observation = observation
        self._collect = collect

    def monitor_policy(self, _handle):
        return MonitorPolicy(detached=True, initial_poll_seconds=.02, maximum_poll_seconds=.05)

    def pull_logs(self, _handle, cursor, limit, *, final=False):
        return LogDelta("fixture-generation", cursor, (), False, datetime.now(timezone.utc))

    def inspect(self, _handle):
        return self._observation() if callable(self._observation) else self._observation

    def collect(self, _handle):
        if self._collect is None:
            raise AssertionError("collect must not be reached by this fixture")
        return self._collect()

    def collect_checkpoint(self, _handle):
        return None


def _drive(runtime, run_id, env, tmp_path, handle_name="identity-handle"):
    handle = f'{{"adapter":"fixture-{handle_name}"}}'
    manifest_sha = "a" * 64
    bundle_ref = str(tmp_path / handle_name)
    runtime.workbench.save_execution(run_id, "RUNNING", handle,
                                     manifest_sha256=manifest_sha, bundle_ref=bundle_ref)
    runtime.execution.notebook_env = env
    runtime.execution.monitor(run_id, handle, None, manifest_sha, bundle_ref)


def _events(runtime, ws, run_id, name):
    return [event for event in runtime.events.list(ws.id, aggregate_id=run_id)
            if event.event_type == name]


# ---------------------------------------------------------------- port default

def test_run_observation_identity_fields_are_optional_and_positional_calls_still_work():
    # The exact positional shape old and local adapters already use.
    positional = RunObservation("SUCCEEDED", NOW, None, None, None, "detail")
    assert positional.remote_ref is None and positional.remote_run_id is None
    minimal = RunObservation("RUNNING", NOW)
    assert minimal.remote_ref is None and minimal.remote_run_id is None
    assert minimal.detail is None


# ------------------------------------------------------------- kaggle adapter

def _kaggle_env(tmp_path, monkeypatch, *, credential=True, actual_ref=None, snapshot=None,
                value_overrides=None):
    """A Kaggle adapter whose remote view is injected; only the receipt WRITE is stubbed."""
    import agent_platform.infrastructure.kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv

    run_id = "run_" + "1" * 32
    title = "ailab-" + "1" * 32
    package = tmp_path / "packages" / "attempt"
    package.mkdir(parents=True, exist_ok=True)
    (package / "intent.json").write_text("{}", encoding="utf-8")
    cookie = tmp_path / "cookie.json"; cookie.write_text("{}", encoding="utf-8")
    value = {"run_id": run_id, "version": 7, "account_ref": "alice.txt",
             "username": "alice", "new_title": title,
             "actual_ref": actual_ref or f"alice/{title}",
             "package_path": str(package / "intent.json"),
             "kernel_id": None, "script_version_id": None, "session_id": None}
    value.update(value_overrides or {})
    view = snapshot if snapshot is not None else {
        "status": "SUCCEEDED", "kernel_id": 91, "script_version_id": 7123, "kernel_session_id": 812}
    monkeypatch.setattr(adapter, "_bounded_remote_call", lambda *a, **k: view)
    credentials = (lambda ref: {"api_token": "fixture", "cookie_file": str(cookie)}) if credential \
        else (lambda ref: None)
    env = KaggleNotebookEnv(tmp_path / "packages", lambda ref: None, credentials)
    env._handle = lambda raw: dict(value)
    receipts = []
    monkeypatch.setattr(env, "_save_receipt", lambda path, receipt: receipts.append(receipt))
    return env, receipts, f"alice/{title}", "812"


def test_kaggle_inspect_emits_exact_identity_only_after_every_gate_passes(tmp_path, monkeypatch):
    env, receipts, ref, session = _kaggle_env(tmp_path, monkeypatch)
    observed = env.inspect("opaque")
    assert observed.state == "SUCCEEDED"
    # Emitted only together with the durable receipt that the same gates produced.
    assert observed.remote_ref == ref and observed.remote_run_id == session
    assert receipts and receipts[0]["actual_ref"] == ref and receipts[0]["session_id"] == 812


@pytest.mark.parametrize("gate", ["no_account_session", "ref_not_allowed", "incomplete_session",
                                  "identity_changed", "unrecognized_status"])
def test_kaggle_inspect_emits_no_identity_when_any_gate_fails(tmp_path, monkeypatch, gate):
    kwargs = {}
    if gate == "no_account_session":
        kwargs["credential"] = False
    elif gate == "ref_not_allowed":
        kwargs["actual_ref"] = "mallory/ailab-" + "1" * 32
    elif gate == "incomplete_session":
        kwargs["snapshot"] = {"status": "SUCCEEDED", "kernel_id": 91, "script_version_id": 7123}
    elif gate == "identity_changed":
        # The durable value already proved session 812; the fresh view claims 999.
        kwargs["value_overrides"] = {"session_id": 812}
        kwargs["snapshot"] = {"status": "SUCCEEDED", "kernel_id": 91,
                              "script_version_id": 7123, "kernel_session_id": 999}
    else:
        kwargs["snapshot"] = {"status": "SOMETHING_NEW", "kernel_id": 91,
                              "script_version_id": 7123, "kernel_session_id": 812}
    env, receipts, _ref, _session = _kaggle_env(tmp_path, monkeypatch, **kwargs)
    observed = env.inspect("opaque")
    assert observed.state == "UNKNOWN"
    # An UNKNOWN observation proves no exact attempt, so it emits no identity even
    # when the version and session ids themselves resolved.
    assert observed.remote_ref is None and observed.remote_run_id is None
    if gate != "unrecognized_status":
        assert not receipts, "an unproven observation must not persist a receipt"


# ------------------------------------------------------- execution service

def test_observed_identity_is_persisted_once_with_its_own_event(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Observed identity", slug="observed-identity",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "2" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    env = _DetachedEnv(_observed(remote_ref="alice/ailab-x", remote_run_id="812"))
    _drive(runtime, run_id, env, tmp_path)

    stored = runtime.runs.require(run_id)
    assert stored.remote_ref == "alice/ailab-x" and stored.remote_run_id == "812"
    assert stored.status == RunStatus.RUNNING
    assert len(_events(runtime, ws, run_id, "run.remote_identity")) == 1
    version_after_first = stored.version

    # A repeated identical observation adds no duplicate event and no new write.
    _drive(runtime, run_id, env, tmp_path, handle_name="identity-handle")
    again = runtime.runs.require(run_id)
    assert again.remote_ref == "alice/ailab-x" and again.remote_run_id == "812"
    assert again.version == version_after_first
    assert len(_events(runtime, ws, run_id, "run.remote_identity")) == 1


def test_conflicting_identity_fails_closed_without_overwrite_or_success(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Identity conflict", slug="identity-conflict",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "3" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user,
                 remote_ref="alice/ailab-original", remote_run_id="111")
    # The provider now reports a different exact attempt for the same run.
    env = _DetachedEnv(_observed(state="SUCCEEDED", remote_ref="alice/ailab-other",
                                 remote_run_id="999"),
                       collect=lambda: OutputManifest(run_id, {"measurements": {"mse": 0.5}}, ()))
    _drive(runtime, run_id, env, tmp_path)

    stored = runtime.runs.require(run_id)
    assert stored.remote_ref == "alice/ailab-original" and stored.remote_run_id == "111"
    assert stored.status == RunStatus.RUNNING, "a conflicting identity must not record success"
    assert not _events(runtime, ws, run_id, "run.succeeded")
    assert runtime.workbench.execution(run_id).state == "RUNNING"
    log_text = " ".join(item["text"] for item in runtime.workbench.logs(run_id, 0, 50)["items"])
    assert "disagrees with the identity already persisted" in log_text


def test_observation_without_identity_cannot_fill_the_fields(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="No identity", slug="no-identity",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "4" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    env = _DetachedEnv(_observed(progress=0.5))
    _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    assert stored.remote_ref is None and stored.remote_run_id is None
    assert not _events(runtime, ws, run_id, "run.remote_identity")


@pytest.mark.parametrize("bad", ["", "   ", 812, "x" * 301])
def test_malformed_identity_is_refused_rather_than_persisted(platform, tmp_path, bad):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Malformed identity", slug="malformed-identity",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + hashlib.sha256(str(bad).encode()).hexdigest()[:32]
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    env = _DetachedEnv(_observed(remote_ref=bad, remote_run_id="812"))
    _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    assert stored.remote_ref is None and stored.remote_run_id is None
    assert not _events(runtime, ws, run_id, "run.remote_identity")


def test_collection_still_happens_before_success_is_recorded(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Collection first", slug="collection-first",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "5" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)

    def failing_collect():
        raise TimeoutError("injected output outage")

    env = _DetachedEnv(_observed(state="SUCCEEDED", remote_ref="alice/ailab-y",
                                 remote_run_id="777"), collect=failing_collect)
    with pytest.raises(TimeoutError, match="injected output outage"):
        _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    assert stored.status != RunStatus.SUCCEEDED
    assert not _events(runtime, ws, run_id, "run.succeeded")


def test_unknown_observation_carrying_identity_cannot_persist_it(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Unknown identity", slug="unknown-identity",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "9" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    # An adapter that wrongly attaches identity to an unproven observation.
    env = _DetachedEnv(_observed(state="UNKNOWN", remote_ref="alice/ailab-probe",
                                 remote_run_id="4242"))
    _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    assert stored.remote_ref is None and stored.remote_run_id is None
    assert not _events(runtime, ws, run_id, "run.remote_identity")


def test_unknown_identity_is_dropped_before_conflict_handling(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Unknown vs pinned", slug="unknown-vs-pinned",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "a" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user,
                 remote_ref="alice/ailab-original", remote_run_id="111")
    env = _DetachedEnv(_observed(state="UNKNOWN", remote_ref="alice/ailab-other",
                                 remote_run_id="999"))
    _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    # The unproven claim is ignored rather than treated as a conflict: the pin holds
    # and no conflict is reported.
    assert stored.remote_ref == "alice/ailab-original" and stored.remote_run_id == "111"
    log_text = " ".join(item["text"] for item in runtime.workbench.logs(run_id, 0, 50)["items"])
    assert "disagrees with the identity already persisted" not in log_text


@pytest.mark.parametrize("offset_seconds", [-3600, 3600], ids=["stale", "future"])
def test_conflicting_identity_at_the_transactional_reread_fails_closed(
        platform, tmp_path, monkeypatch, offset_seconds):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Identity reread", slug="identity-reread",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + ("b" if offset_seconds < 0 else "c") * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    # The run is unpinned when the cycle starts and a conflicting exact attempt is
    # present at the authoritative transactional reread. The removed
    # out-of-transaction precheck could not decide this race, and the freshness gate
    # used to return before the transaction could decide it either. The pin is
    # therefore introduced only inside the transaction boundary, and only as an
    # in-memory value that is never saved, so it cannot leak into the run object the
    # caller is already holding.
    real_get = runtime.execution.runs.get
    real_transaction = runtime.execution.uow.transaction
    in_transaction = []

    @contextmanager
    def flagging_transaction():
        in_transaction.append(1)
        try:
            with real_transaction():
                yield
        finally:
            in_transaction.pop()

    def pinning_get(current_run_id):
        stored = real_get(current_run_id)
        if current_run_id == run_id and stored is not None and in_transaction:
            stored.remote_ref = "alice/ailab-concurrent"
            stored.remote_run_id = "999"
        return stored

    monkeypatch.setattr(runtime.execution.uow, "transaction", flagging_transaction)
    monkeypatch.setattr(runtime.execution.runs, "get", pinning_get)

    collected = []
    observed = RunObservation("SUCCEEDED", NOW,
                              measurement_at=NOW + timedelta(seconds=offset_seconds),
                              remote_ref="alice/ailab-other", remote_run_id="999")
    env = _DetachedEnv(observed, collect=lambda: collected.append(True) or OutputManifest(
        run_id, {"measurements": {"mse": 0.1}}, ()))
    _drive(runtime, run_id, env, tmp_path)

    stored = runtime.runs.require(run_id)
    # Nothing was ever adopted: the run keeps its original unpinned identity even
    # though two different identities were in play.
    assert stored.remote_ref is None and stored.remote_run_id is None
    assert stored.status == RunStatus.RUNNING, "a conflict must not record success"
    assert not _events(runtime, ws, run_id, "run.succeeded")
    assert not _events(runtime, ws, run_id, "run.remote_identity")
    assert not collected, "a rejected identity must not reach output collection"
    log_text = " ".join(item["text"] for item in runtime.workbench.logs(run_id, 0, 50)["items"])
    assert "disagrees with the identity already persisted" in log_text


def test_there_is_no_out_of_transaction_identity_authority():
    # The transaction is the single authority; the advisory precheck is gone.
    from agent_platform.application.run_execution_service import RunExecutionService
    assert not hasattr(RunExecutionService, "_identity_precheck")


@pytest.mark.parametrize("offset_seconds", [-3600, 3600], ids=["stale", "future"])
def test_valid_identity_with_non_fresh_measurement_records_identity_only(
        platform, tmp_path, offset_seconds):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Identity late", slug="identity-late",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + ("f" if offset_seconds < 0 else "0") * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    observed = RunObservation("RUNNING", NOW, progress=0.75, metrics={"mse": 0.5},
                              measurement_at=NOW + timedelta(seconds=offset_seconds),
                              remote_ref="alice/ailab-late", remote_run_id="4242")
    _drive(runtime, run_id, _DetachedEnv(observed), tmp_path)

    stored = runtime.runs.require(run_id)
    # The proven identity is recorded; the non-fresh sample is discarded as before.
    assert stored.remote_ref == "alice/ailab-late" and stored.remote_run_id == "4242"
    assert stored.progress is None and stored.metrics == {}
    assert len(_events(runtime, ws, run_id, "run.remote_identity")) == 1
    assert not _events(runtime, ws, run_id, "run.observed")
    assert stored.status == RunStatus.RUNNING

    # A repeated identical observation adds no further identity event.
    _drive(runtime, run_id, _DetachedEnv(observed), tmp_path)
    assert len(_events(runtime, ws, run_id, "run.remote_identity")) == 1


def test_stale_metrics_without_a_conflict_keep_the_existing_freshness_behavior(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Stale metrics", slug="stale-metrics",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "d" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    observed = RunObservation("RUNNING", NOW, progress=0.5,
                              measurement_at=NOW - timedelta(seconds=3600))
    _drive(runtime, run_id, _DetachedEnv(observed), tmp_path)
    stored = runtime.runs.require(run_id)
    # Unchanged: a stale sample is simply not recorded, and the cycle still returns.
    assert stored.progress is None and stored.metrics == {} and stored.status == RunStatus.RUNNING


def test_valid_terminal_identity_is_recorded_atomically_with_success(platform, tmp_path):
    platform.scheduler.stop()
    ws = platform.workspaces.create(name="Terminal identity", slug="terminal-identity",
                                    actor_id=platform.settings.local_user)
    runtime = platform.workspace(ws.id)
    run_id = "run_" + "e" * 32
    _running_run(runtime, ws, run_id, platform.settings.local_user)
    observed = RunObservation("SUCCEEDED", NOW, remote_ref="alice/ailab-final",
                              remote_run_id="4242")
    env = _DetachedEnv(observed, collect=lambda: OutputManifest(
        run_id, {"measurements": {"mse": 0.25}}, ()))
    _drive(runtime, run_id, env, tmp_path)
    stored = runtime.runs.require(run_id)
    assert stored.status == RunStatus.SUCCEEDED
    assert stored.remote_ref == "alice/ailab-final" and stored.remote_run_id == "4242"
    assert len(_events(runtime, ws, run_id, "run.remote_identity")) == 1


# ---------------------------------------------------------------- local adapter

def test_local_env_observations_carry_no_identity_and_local_run_is_unaffected(tmp_path):
    run_id = "run_" + "6" * 32
    bundle, digest = create_bundle(tmp_path / "artifacts", run_id, _spec(run_id), project_root=PROJECT)
    env = LocalNotebookEnv(PROJECT, tmp_path / "artifacts", timeout_seconds=30)
    handle = env.prepare(str(bundle), run_id, digest)
    env.submit(handle)
    deadline = time.monotonic() + 30
    observed = env.inspect(handle)
    while time.monotonic() < deadline and observed.state == "RUNNING":
        time.sleep(.05)
        observed = env.inspect(handle)
    assert observed.state == "SUCCEEDED"
    # The widened port stays compatible: a local adapter proves no remote identity.
    assert observed.remote_ref is None and observed.remote_run_id is None
    assert env.collect(handle).result["terminal_outcome"] == "SUCCEEDED"
