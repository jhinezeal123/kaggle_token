"""Launch authorization: policy, run command and submit worker.

Real temporary SQLite state (catalog for grants, workspace database for runs,
jobs, events and evidence) plus an offline notebook/bundle fixture. No vendor
client, no provider request and no live policy or credential is read.
"""
import ast
import hashlib
import json
import socket
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_platform.application.run_execution_service import RunExecutionService
from agent_platform.application.run_service import RunService
from agent_platform.application.workspace_account_access import LaunchAccessPolicy
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.enums import ExperimentStatus, RunStatus
from agent_platform.infrastructure.persistence.grants import WorkspaceAccountGrantStore
from agent_platform.ports.errors import ConflictError, PermissionDeniedError
from agent_platform.ports.notebook_env import LaunchReceipt, MonitorPolicy
from agent_platform.ports.workbench import PreparedBundle

COORDINATOR = "coordinator-1"
ACCOUNT = "team-account.txt"


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch):
    """Fail hard on any real network attempt in these offline fixtures."""
    def _blocked(*args, **kwargs):
        raise AssertionError("these fixtures must never open a network connection")
    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def _roles(entries):
    """Injected membership reader; the policy never queries SQL for a role."""
    table = dict(entries)
    return lambda workspace_id, actor_id: table.get((workspace_id, actor_id))


def _policy(grants, roles, **overrides):
    return LaunchAccessPolicy(grants, _roles(roles), coordinator_actor_id=overrides.pop("coordinator", COORDINATOR))


# --------------------------------------------------------------------------- policy

def test_policy_denies_unsupported_providers_and_non_write_roles(tmp_path):
    grants = _granted_store(tmp_path, {})
    workspace = "ws_" + "a" * 32
    policy = _policy(grants, {(workspace, COORDINATOR): "owner", (workspace, "viewer-1"): "viewer"})
    for provider in ("github", "wandb", "", None, "local "):
        with pytest.raises(PermissionDeniedError, match="not supported"):
            policy.require_launch(workspace, COORDINATOR, provider, None)
    # A viewer and an unknown actor fail closed even for a supported provider.
    for actor in ("viewer-1", "absent-actor"):
        with pytest.raises(PermissionDeniedError, match="membership"):
            policy.require_launch(workspace, actor, "kaggle", ACCOUNT)
    with pytest.raises(PermissionDeniedError, match="workspace identity"):
        policy.require_launch("", COORDINATOR, "kaggle", ACCOUNT)
    with pytest.raises(PermissionDeniedError, match="actor identity"):
        policy.require_launch(workspace, "  ", "kaggle", ACCOUNT)


def test_configured_coordinator_needs_write_membership_but_no_account_grant(tmp_path):
    workspace = "ws_" + "a" * 32
    grants = _granted_store(tmp_path, {})
    owner = _policy(grants, {(workspace, COORDINATOR): "owner"})
    member = _policy(grants, {(workspace, COORDINATOR): "member"})
    # No grant exists at all, yet the configured coordinator may launch the
    # supported providers where the same identity holds write membership.
    owner.require_launch(workspace, COORDINATOR, "kaggle", ACCOUNT)
    member.require_launch(workspace, COORDINATOR, "local", None)
    # A viewer membership is still refused, and a similar-looking actor is never
    # promoted to coordinator by a prefix.
    for entries in ({(workspace, COORDINATOR): "viewer"}, {(workspace, COORDINATOR + "-x"): "owner"}):
        with pytest.raises(PermissionDeniedError):
            _policy(grants, entries).require_launch(workspace, COORDINATOR, "local", None)


def test_member_needs_an_exact_grant_in_this_workspace_for_kaggle_only(tmp_path):
    home = "ws_" + "a" * 32
    other = "ws_" + "b" * 32
    grants = _granted_store(tmp_path, {(home, ACCOUNT): "granted", (other, "other-account.txt"): "granted"})
    roles = {(home, "member-1"): "member", (other, "member-1"): "member"}
    policy = _policy(grants, roles)
    policy.require_launch(home, "member-1", "kaggle", ACCOUNT)
    denied = [
        (home, "kaggle", "other-account.txt"),      # a different account reference
        (home, "kaggle", "never-registered.txt"),   # no grant for this reference
        (home, "kaggle", None),                     # no reference at all
        (home, "kaggle", "*.txt"),                  # not canonical: refused, never echoed
        (home, "local", None),                      # own workspace, coordinator-only provider
        (other, "kaggle", ACCOUNT),                 # cross-workspace grant does not apply
    ]
    for workspace, provider, account in denied:
        with pytest.raises(PermissionDeniedError) as refused:
            policy.require_launch(workspace, "member-1", provider, account)
        assert ACCOUNT not in str(refused.value) and "*.txt" not in str(refused.value)
    # A revoked grant stops authorizing immediately.
    grants.revoke(home, ACCOUNT, COORDINATOR)
    with pytest.raises(PermissionDeniedError, match="account grant"):
        policy.require_launch(home, "member-1", "kaggle", ACCOUNT)


def test_policy_requires_a_configured_coordinator_and_injected_readers(tmp_path):
    grants = _granted_store(tmp_path, {})
    for bad in ("", "   ", None, 7):
        with pytest.raises(ValueError, match="coordinator"):
            LaunchAccessPolicy(grants, _roles({}), coordinator_actor_id=bad)
    with pytest.raises(ValueError, match="role reader"):
        LaunchAccessPolicy(grants, None, coordinator_actor_id=COORDINATOR)
    with pytest.raises(ValueError, match="granted-account"):
        LaunchAccessPolicy(object(), _roles({}), coordinator_actor_id=COORDINATOR)


def test_policy_module_imports_no_sql_transport_or_vendor(tmp_path):
    source = Path(__file__).resolve().parents[1] / "application" / "workspace_account_access.py"
    modules = []
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.append(node.module or "")
    denied_roots = {"sqlite3", "sqlalchemy", "psycopg", "fastapi", "httpx", "requests",
                    "kaggle", "kaggle_pool", "wandb", "os", "subprocess", "socket"}
    for module in modules:
        assert module.split(".")[0] not in denied_roots, module
        assert not module.startswith(("agent_platform.infrastructure", "agent_platform.apps",
                                      "agent_platform.providers")), module
        assert module.startswith(("__future__", "typing", "agent_platform.ports")), module


# --------------------------------------------------------------------------- command

def test_denied_member_launch_writes_no_run_job_event_or_experiment_change(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"})
    with pytest.raises(PermissionDeniedError):
        env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="denied-1")
    counts = env.counts()
    assert counts == {"runs": 0, "jobs": 0, "events": 0}
    experiment = env.runtime.experiments.require(env.experiment.id)
    assert experiment.status != ExperimentStatus.ACTIVE
    # The same command through the legacy seam (no checker) still works, and the
    # fixture policy file was never read or written by any of this.
    env.legacy_launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="legacy-1")
    assert env.counts()["runs"] == 1
    assert env.policy_sha() == env.policy_sha_before


def test_granted_member_launch_persists_one_run_job_and_event(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="granted-1")
    assert run.status == RunStatus.QUEUED and run.requested_by == "member-1" and run.account_ref == ACCOUNT
    assert env.counts() == {"runs": 1, "jobs": 1, "events": 1}


def test_replay_after_revocation_returns_the_same_run_without_new_work(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    first = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="replay-1")
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    replayed = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="replay-1")
    assert replayed.id == first.id
    assert env.counts() == {"runs": 1, "jobs": 1, "events": 1}
    # The same key with a different intent is still a conflict, not a replay.
    for changed in ("account_ref_override", "actor"):
        with pytest.raises(ConflictError):
            if changed == "actor":
                env.launch(actor="member-2", provider="kaggle", account_ref=ACCOUNT, request_key="replay-1")
            else:
                env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="replay-1",
                           account_ref_override="other.txt")
    assert env.counts() == {"runs": 1, "jobs": 1, "events": 1}


# --------------------------------------------------------------------------- worker

def test_worker_refuses_a_revoked_grant_before_any_bundle_or_environment_work(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-1")
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    job = env.claim()
    assert job is not None
    env.execution().execute_submission(job)
    assert env.run_status(run.id) == RunStatus.FAILED
    assert env.bundles.created == 0 and env.notebook.prepared == 0 and env.notebook.saves == 0
    assert env.job_row(job.id)["state"] == "failed"
    assert env.claim() is None                      # never retried
    record = env.evidence(run.id)
    assert record is None or record.state == "PREPARING"   # refused before any provider work
    log = env.log_text(run.id)
    assert "account grant" in log


def test_worker_refuses_a_grant_revoked_during_preparation(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-2")
    env.notebook.on_prepare = lambda: env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    job = env.claim()
    env.execution().execute_submission(job)
    assert env.bundles.created == 1 and env.notebook.prepared == 1
    assert env.notebook.submissions == 0 and env.notebook.saves == 0
    assert env.run_status(run.id) == RunStatus.FAILED
    assert env.job_row(job.id)["state"] == "failed" and env.claim() is None
    assert env.evidence(run.id).state == "FAILED"


def test_worker_refuses_a_grant_revoked_at_the_final_launch_boundary(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-3")
    env.notebook.on_submit = lambda: env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    job = env.claim()
    env.execution().execute_submission(job)
    # The boundary callback ran, the Save counter stayed zero, and the refusal is
    # recorded as a known-unsent failure rather than an ambiguous submission.
    assert env.notebook.submissions == 1 and env.notebook.saves == 0
    assert env.run_status(run.id) == RunStatus.FAILED
    assert env.evidence(run.id).state == "FAILED"
    assert env.job_row(job.id)["state"] == "failed"
    assert env.log_text(run.id).count("account grant") >= 1


def test_worker_keeps_a_granted_submission_working_and_ignores_revocation_afterwards(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-4")
    job = env.claim()
    env.execution().execute_submission(job)
    assert env.notebook.prepared == 1 and env.notebook.submissions == 1 and env.notebook.saves == 1
    assert env.run_status(run.id) == RunStatus.RUNNING
    # Revocation after an accepted submission is never rewritten into a failure
    # and never triggers another Save, a retry or an identity change.
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    env.execution().execute_submission(job)
    assert env.run_status(run.id) == RunStatus.RUNNING
    assert env.notebook.saves == 1 and env.notebook.submissions == 1
    assert env.job_row(job.id)["state"] == "done"


def test_worker_never_touches_an_uncertain_run_or_a_cancelled_boundary(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    uncertain = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-5")
    env.runtime.runs.mark_submission_uncertain(uncertain.id, reason="Fixture keeps the launch ambiguous")
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    stale = env.claim()
    if stale is not None:
        env.execution().execute_submission(stale)        # not QUEUED any more: acknowledged, nothing written
    assert env.run_status(uncertain.id) == RunStatus.SUBMISSION_UNCERTAIN
    assert env.notebook.prepared == 0 and env.notebook.saves == 0

    # Cancellation keeps precedence over a revoked grant at the same boundary.
    env.grants.grant(env.workspace_id, ACCOUNT, COORDINATOR)
    other = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-6")
    cancel_job = env.claim()
    env.notebook.on_submit = lambda: (env.runtime.runs.request_cancel(other.id, actor_id="member-1"),
                                      env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR))
    env.execution().execute_submission(cancel_job)
    assert env.run_status(other.id) == RunStatus.CANCELLED
    assert env.notebook.saves == 0


def test_stale_claim_writes_nothing_when_access_is_refused(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="worker-7")
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    job = env.claim()
    job.lease_token = "stale-" + uuid.uuid4().hex          # the lease no longer belongs to this worker
    env.execution().execute_submission(job)
    assert env.run_status(run.id) == RunStatus.QUEUED       # nothing durable was written
    assert env.job_row(job.id)["state"] == "running"        # the claim was left exactly as it was
    assert env.notebook.prepared == 0 and env.notebook.saves == 0


def test_grant_operations_never_touch_a_fixture_policy_file(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    before = env.policy_sha()
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    env.grants.grant(env.workspace_id, ACCOUNT, COORDINATOR)
    assert env.policy_sha() == before


# --------------------------------------------------------------------------- races

def test_cancellation_during_the_first_authorization_check_keeps_cancellation(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="race-1")
    policy = _RacingPolicy(env.policy, on_call=1,
                           action=lambda: env.inject_status(run.id, "CANCEL_REQUESTED"))
    job = env.claim()
    env.execution(policy).execute_submission(job)
    assert env.run_status(run.id) == RunStatus.CANCELLED
    assert env.events_of_type(run.id, "run.cancelled") == 1
    assert env.events_of_type(run.id, "run.failed") == 0
    assert env.job_row(job.id)["state"] == "done"          # acknowledged, never failed for permission
    assert policy.calls == 1                               # one authorization read, no duplicate call
    assert env.bundles.created == 0 and env.notebook.prepared == 0 and env.notebook.saves == 0
    assert env.evidence(run.id) is None                    # nothing prepared, nothing fabricated


def test_cancellation_during_the_post_preparation_check_keeps_cancellation(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="race-2")
    policy = _RacingPolicy(env.policy, on_call=2, error=lambda: _CancellationAfterRollback(
        "This workspace has no account grant for the requested account",
        lambda: env.inject_status(run.id, "CANCEL_REQUESTED")))
    job = env.claim()
    env.execution(policy).execute_submission(job)
    assert env.run_status(run.id) == RunStatus.CANCELLED
    assert env.events_of_type(run.id, "run.cancelled") == 1
    assert env.events_of_type(run.id, "run.failed") == 0
    assert env.job_row(job.id)["state"] == "done"
    assert policy.calls == 2
    assert env.bundles.created == 1 and env.notebook.prepared == 1
    assert env.notebook.submissions == 0 and env.notebook.saves == 0   # never crossed the boundary
    record = env.evidence(run.id)
    assert record.state == "CANCELLED" and record.handle == "fixture-handle-1"
    assert record.manifest_sha256 == "a" * 64


@pytest.mark.parametrize("advanced", ["RUNNING", "SUBMISSION_UNCERTAIN"])
def test_refusal_after_a_durable_advance_is_left_to_recovery(tmp_path, advanced):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key=f"race-{advanced}")
    policy = _RacingPolicy(env.policy, on_call=1, action=lambda: env.inject_status(
        run.id, advanced, evidence_state=advanced, handle="fixture-remote-receipt"))
    job = env.claim()
    env.execution(policy).execute_submission(job)
    assert env.run_status(run.id) == RunStatus(advanced)    # never rewritten into a failure
    assert env.events_of_type(run.id, "run.failed") == 0
    assert env.events_of_type(run.id, "run.cancelled") == 0
    record = env.evidence(run.id)
    assert record.state == advanced and record.handle == "fixture-remote-receipt"
    assert env.job_row(job.id)["state"] == "running"        # claim left exactly as it was
    assert env.bundles.created == 0 and env.notebook.prepared == 0 and env.notebook.saves == 0


def test_refusal_settles_a_prior_preparing_execution_row(tmp_path):
    env = _environment(tmp_path, roles={"member-1": "member"}, granted=(ACCOUNT,))
    run = env.launch(actor="member-1", provider="kaggle", account_ref=ACCOUNT, request_key="race-prior")
    env.runtime.workbench.save_execution(run.id, "PREPARING", "", manifest_sha256="b" * 64,
                                         bundle_ref="fixture-bundle://prior")
    env.grants.revoke(env.workspace_id, ACCOUNT, COORDINATOR)
    job = env.claim()
    env.execution().execute_submission(job)
    assert env.run_status(run.id) == RunStatus.FAILED
    record = env.evidence(run.id)
    assert record.state == "FAILED"                          # terminal row, no fabricated handle
    assert record.manifest_sha256 == "b" * 64 and record.bundle_ref == "fixture-bundle://prior"
    assert env.notebook.prepared == 0 and env.notebook.saves == 0
    assert env.events_of_type(run.id, "run.failed") == 1


# --------------------------------------------------------------------------- fixtures

def _granted_store(tmp_path, grants):
    """A real catalog at schema 4 with a workspace row per referenced workspace."""
    path = tmp_path / "catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "CREATE TABLE workspaces(id TEXT PRIMARY KEY, slug TEXT NOT NULL, name TEXT NOT NULL,"
            " created_by TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,"
            " archived INTEGER NOT NULL DEFAULT 0, metadata TEXT NOT NULL DEFAULT '{}',"
            " database_name TEXT NOT NULL UNIQUE, provisioning_state TEXT NOT NULL, schema_version INTEGER NOT NULL)")
        db.execute(
            "CREATE TABLE workspace_account_grants(workspace_id TEXT NOT NULL REFERENCES workspaces(id)"
            " ON DELETE CASCADE, account_ref TEXT NOT NULL, state TEXT NOT NULL, granted_by TEXT NOT NULL,"
            " granted_at TEXT NOT NULL, revoked_by TEXT, revoked_at TEXT,"
            " PRIMARY KEY (workspace_id, account_ref))")
        db.execute("PRAGMA user_version=4")
        db.commit()
    store = WorkspaceAccountGrantStore(path)
    stamp = "2026-01-01T00:00:00.000000"
    grant_workspaces = {workspace for workspace, _ in grants}
    for index, workspace in enumerate(sorted(grant_workspaces)):
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO workspaces(id,slug,name,created_by,created_at,database_name,provisioning_state,"
                "schema_version) VALUES(?,?,?,'owner',?,?, 'READY',9)",
                (workspace, f"fixture-{index}", "Fixture", stamp, f"fixture-{index}.sqlite3"))
            db.commit()
    for (workspace, account), _state in grants.items():
        store.grant(workspace, account, COORDINATOR)
    return store


class _RacingPolicy:
    """Checker that lets other durable work land immediately before the refusal."""

    def __init__(self, inner, *, on_call, action=None, error=None):
        self.inner = inner
        self.on_call = on_call
        self.action = action
        self.error = error
        self.calls = 0

    def require_launch(self, workspace_id, actor_id, provider, account_ref=None):
        self.calls += 1
        if self.calls == self.on_call:
            if self.action is not None:
                self.action()
            if self.error is not None:
                raise self.error()
            raise PermissionDeniedError("This workspace has no account grant for the requested account")
        self.inner.require_launch(workspace_id, actor_id, provider, account_ref)


class _CancellationAfterRollback(PermissionDeniedError):
    """Refusal whose cancellation commit lands once the worker's transaction is gone.

    A cancellation written inside the worker's own transaction is discarded with
    that transaction's rollback, so a durable cancellation can only arrive after
    the check releases the transaction and before the worker re-reads the run.
    The worker formats this refusal's message exactly in that window.
    """

    def __init__(self, message, action):
        super().__init__(message)
        self._action = action

    def __str__(self):
        action, self._action = self._action, None
        if action is not None:
            action()
        return super().__str__()


class _FakeBundles:
    """Offline bundle fixture; counts creation so a refusal can prove no work started."""

    def __init__(self):
        self.created = 0

    def create(self, run_id, spec):
        self.created += 1
        return PreparedBundle(ref=f"fixture-bundle://{run_id}", manifest_sha256="a" * 64, artifacts=())


class _FakeNotebookEnv:
    """Offline notebook boundary: the Save counter is the mutating boundary."""

    def __init__(self):
        self.prepared = 0
        self.submissions = 0
        self.saves = 0
        self.on_prepare = None
        self.on_submit = None
        self._handle = 0
        self._run_id = ""

    def prepare(self, bundle_ref, run_id, manifest_sha256, context=None):
        self.prepared += 1
        self._run_id = run_id
        self._handle += 1
        if self.on_prepare is not None:
            self.on_prepare()
        return f"fixture-handle-{self._handle}"

    def submit(self, handle, *, before_submit=None):
        self.submissions += 1
        if self.on_submit is not None:
            self.on_submit()
        if before_submit is not None:
            before_submit()
        self.saves += 1
        return LaunchReceipt(run_id=self._run_id, handle=handle, acknowledged_at=datetime.now(timezone.utc))

    def monitor_policy(self, handle):
        return MonitorPolicy(detached=True)


class _Environment:
    """Real temporary platform state with an injected checker and offline fakes."""

    def __init__(self, tmp_path, *, roles, granted=()):
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.settings = Settings(catalog_path=self.data_dir / "catalog.sqlite3")
        self.platform = Platform(self.settings)
        self.platform.catalog.initialize()
        self.workspace = self.platform.workspaces.create(
            name="Access fixture", slug="access-" + uuid.uuid4().hex[:8], actor_id=COORDINATOR)
        self.workspace_id = self.workspace.id
        self.runtime = self.platform.workspace(self.workspace_id)
        self.experiment = self.runtime.experiments.create(
            workspace_id=self.workspace_id, name="Access experiment",
            objective="Exercise launch authorization", actor_id=COORDINATOR)
        self.runtime.experiments.attach_code(
            self.experiment.id, code_ref="fixture-source", notebook_path=None, actor_id=COORDINATOR)
        self.grants = WorkspaceAccountGrantStore(self.settings.catalog_path)
        for account in granted:
            self.grants.grant(self.workspace_id, account, COORDINATOR)
        self.policy = LaunchAccessPolicy(
            self.grants, _roles({(self.workspace_id, actor): role for actor, role in roles.items()}),
            coordinator_actor_id=COORDINATOR)
        self.bundles = _FakeBundles()
        self.notebook = _FakeNotebookEnv()
        self.policy_file = self.data_dir / "kaggle-smoke-policy.json"
        self.policy_file.write_text(json.dumps({"version": 1, "enabled": False}), encoding="utf-8")
        self.policy_sha_before = self.policy_sha()

    # -- services
    def _run_service(self, policy):
        return RunService(self.runtime.run_repository, self.runtime.experiments, self.runtime.jobs,
                          self.runtime.events, self.runtime.session, launch_access=policy)

    def execution(self, policy=None):
        return RunExecutionService(self.runtime.run_repository, self.runtime.jobs, self.runtime.events,
                                   self.runtime.session, self.runtime.workbench, self.bundles,
                                   self.notebook, launch_access=self.policy if policy is None else policy)

    def launch(self, *, actor, provider, account_ref, request_key, account_ref_override=None):
        return self._run_service(self.policy).launch(
            self.experiment.id, provider=provider, actor_id=actor,
            account_ref=account_ref_override or account_ref, request_key=request_key,
            execution_spec={"recipe": "fixture-recipe"})

    def legacy_launch(self, *, actor, provider, account_ref, request_key):
        return self._run_service(None).launch(
            self.experiment.id, provider=provider, actor_id=actor, account_ref=account_ref,
            request_key=request_key, execution_spec={"recipe": "fixture-recipe"})

    # -- real state reads over the temporary workspace database
    def _db(self):
        return closing(sqlite3.connect(self.platform.catalog.workspace_path(self.workspace_id)))

    def counts(self):
        """Run, run.submit job and run event counts for this workspace."""
        with self._db() as db:
            return {
                "runs": db.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "jobs": db.execute("SELECT COUNT(*) FROM jobs WHERE kind='run.submit'").fetchone()[0],
                "events": db.execute("SELECT COUNT(*) FROM events WHERE event_type LIKE 'run.%'").fetchone()[0],
            }

    def run_status(self, run_id):
        with self._db() as db:
            return RunStatus(db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0])

    def job_row(self, job_id):
        with self._db() as db:
            row = db.execute("SELECT state,attempts,last_error FROM jobs WHERE id=?", (job_id,)).fetchone()
        return {"state": row[0], "attempts": row[1], "last_error": row[2]}

    def log_text(self, run_id):
        with self._db() as db:
            return "\n".join(row[0] for row in db.execute(
                "SELECT text FROM run_logs WHERE run_id=? ORDER BY sequence", (run_id,)))

    def evidence(self, run_id):
        return self.runtime.workbench.execution(run_id)

    def claim(self):
        return self.runtime.jobs.dequeue(kind="run.submit", require_execution=True)

    def events_of_type(self, run_id, event_type):
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM events WHERE aggregate_id=? AND event_type=?",
                              (run_id, event_type)).fetchone()[0]

    def inject_status(self, run_id, status, evidence_state=None, handle=""):
        """Durable transition injected through the same session the worker reads."""
        with self.runtime.session.transaction():
            current = self.runtime.run_repository.get(run_id)
            current.transition(RunStatus(status))
            self.runtime.run_repository.save(current)
        if evidence_state is not None:
            self.runtime.workbench.save_execution(run_id, evidence_state, handle,
                                                  manifest_sha256="c" * 64,
                                                  bundle_ref="fixture-bundle://remote")

    def policy_sha(self):
        return hashlib.sha256(self.policy_file.read_bytes()).hexdigest() if self.policy_file.exists() else ""


def _environment(tmp_path, *, roles, granted=()):
    return _Environment(tmp_path, roles=roles, granted=granted)
