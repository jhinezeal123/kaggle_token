from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus


def test_bounded_cpu_recipe_delay_is_real_and_checkpointable(tmp_path):
    from agent_platform.workloads.training_linear import run

    output = tmp_path / "output"
    output.mkdir()
    started = time.monotonic()
    result = run({
        "run_id": "run_" + "d" * 32,
        "config": {"steps": 1, "seed": 17, "step_delay_seconds": 0.5},
        "output_dir": str(output),
        "source_sha256": "a" * 64,
        "data_sha256": "b" * 64,
        "evaluation_sha256": "c" * 64,
        "compatibility_sha256": "d" * 64,
        "environment": {"python": "3.12.13"},
    })

    assert time.monotonic() - started >= 0.5
    assert result["payload"]["steps"] == 1
    assert (output / "checkpoint.json").is_file()


def _seed_logged_kaggle_run(platform: Platform):
    workspace = platform.workspaces.create(
        name="M3 MCP log paging", slug="m3-mcp-log-paging", actor_id=platform.settings.local_user,
    )
    runtime = platform.workspace(workspace.id)
    experiment = runtime.experiments.create(
        workspace_id=workspace.id, name="Pinned Kaggle attempt", objective="read durable log pages",
        actor_id=platform.settings.local_user,
    )
    runtime.experiments.attach_code(
        experiment.id, code_ref="fixture:already-pinned", notebook_path=None,
        actor_id=platform.settings.local_user,
    )
    run = Run(
        workspace_id=workspace.id, experiment_id=experiment.id, provider="kaggle",
        account_ref="owner.txt", requested_by=platform.settings.local_user,
        remote_ref="owner/diagnostic", remote_run_id="354410823",
    )
    run.transition(RunStatus.QUEUED)
    runtime.run_repository.save(run)
    initial_cursor = runtime.workbench.log_cursor(run.id)
    entries = tuple({"text": line, "level": "INFO"} for line in ("repeat", "middle", "repeat"))
    assert runtime.workbench.ingest_log_delta(
        run.id, initial_cursor, "kaggle:owner/diagnostic:v1:s354410823", "3", entries,
    )
    # Replaying the committed source cursor is idempotent, even when lines repeat.
    assert not runtime.workbench.ingest_log_delta(
        run.id, initial_cursor, "kaggle:owner/diagnostic:v1:s354410823", "3", entries,
    )
    return workspace.id, run.id


def test_mcp_run_get_paginates_real_sqlite_logs_after_restart_without_provider_reads(tmp_path, monkeypatch):
    """The MCP log section is a paged API view over durable per-run SQLite rows."""
    import agent_platform.apps.mcp.server as mcp_server

    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3")
    first = Platform(settings)
    second = None
    try:
        first.initialize()
        workspace_id, run_id = _seed_logged_kaggle_run(first)
        first.close()

        second = Platform(settings)
        second.initialize()

        def unexpected_provider_read(*_args, **_kwargs):
            raise AssertionError("run_get must read persisted state without contacting Kaggle")

        second.kaggle_env.inspect = unexpected_provider_read
        second.kaggle_env.pull_logs = unexpected_provider_read
        second.accounts.inventory.discover = unexpected_provider_read
        assert second.workspace(workspace_id).workbench.log_cursor(run_id).cursor == "3"

        class ApiBridge:
            def __init__(self, http: TestClient):
                self.http = http

            def call(self, method, path, body=None):
                response = self.http.request(method, path, json=body)
                assert response.status_code < 400, response.text
                return response.json()

        with TestClient(
            create_app(platform=second), base_url="http://127.0.0.1", client=("127.0.0.1", 54321),
        ) as http:
            monkeypatch.setattr(mcp_server, "client", ApiBridge(http))
            first_page = json.loads(mcp_server.run_get(
                workspace_id, run_id, sections="logs", log_after=0, log_limit=2,
            ))
            assert [row["text"] for row in first_page["logs"]["items"]] == ["repeat", "middle"]
            assert first_page["logs"]["next_cursor"] == first_page["logs"]["items"][-1]["sequence"]
            assert first_page["logs"]["has_more"] is True

            independent_reader = json.loads(mcp_server.run_get(
                workspace_id, run_id, sections="logs", log_after=0, log_limit=1,
            ))
            assert [row["text"] for row in independent_reader["logs"]["items"]] == ["repeat"]
            assert independent_reader["logs"]["next_cursor"] == 1

            second_page = json.loads(mcp_server.run_get(
                workspace_id, run_id, sections="logs", log_after=first_page["logs"]["next_cursor"],
                log_limit=2,
            ))
            assert [row["text"] for row in second_page["logs"]["items"]] == ["repeat"]
            assert second_page["logs"]["has_more"] is False
            assert second_page["logs"]["next_cursor"] == second_page["logs"]["items"][-1]["sequence"]

            assert json.loads(mcp_server.account_list()) == []
    finally:
        if second is not None:
            second.close()
        elif first._initialized:
            first.close()


def test_exact_kaggle_cancel_ack_collects_stopped_checkpoint_through_sqlite_api_and_mcp(
    tmp_path, monkeypatch,
):
    """A cancel ACK stays nonterminal until exact CANCELLED status and checkpoint collection."""
    import hashlib
    import agent_platform.apps.mcp.server as mcp_server
    import agent_platform.infrastructure.kaggle_notebook_env as kaggle_adapter
    from agent_platform.execution.bundle import load_verified
    from agent_platform.infrastructure.kaggle_notebook_env import _normalized_notebook_sha256

    settings = Settings(catalog_path=tmp_path / "catalog.sqlite3")
    first = Platform(settings)
    second = None
    try:
        first.initialize()
        first.scheduler.stop()
        workspace = first.workspaces.create(
            name="M3 stopped checkpoint", slug="m3-stopped-checkpoint", actor_id=settings.local_user,
        )
        runtime = first.workspace(workspace.id)
        experiment = runtime.experiments.create(
            workspace_id=workspace.id, name="Exact Kaggle cancellation",
            objective="collect a pinned stopped checkpoint", actor_id=settings.local_user,
        )
        source = Path(__file__).resolve().parents[1] / "workloads" / "training_linear.py"
        run_id = "run_" + "e" * 32
        spec = {
            "recipe": "training.linear_synthetic",
            "source_path": "agent_platform/workloads/training_linear.py",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "workspace_id": workspace.id,
            "experiment_id": experiment.id,
            "provider": "kaggle",
            "account_username": "fixture-user",
            "notebook_type": "TRAINING",
            "task_subtype": "Training",
            "config": {"seed": 17, "steps": 10},
            "evaluation": {
                "schema": "synthetic_mse", "version": "1", "metric": "mse",
                "direction": "minimize", "dataset": "synthetic", "split": "held-out",
                "scope": "one point", "seed": 17, "synthetic_data_policy": "synthetic only",
            },
            "target_runtime": {"provider": "kaggle", "python": "3.12"},
            "preflight": True,
            "timeout_seconds": 60,
            "max_output_bytes": 1_000_000,
        }
        run = Run(
            id=run_id, workspace_id=workspace.id, experiment_id=experiment.id,
            provider="kaggle", account_ref="fixture-account.txt",
            requested_by=settings.local_user, spec_snapshot={"execution_spec": spec},
        )
        run.transition(RunStatus.QUEUED)
        run.transition(RunStatus.STARTING)
        run.transition(RunStatus.RUNNING)
        runtime.run_repository.save(run)

        runtime.jobs.enqueue("run.submit", {"run_id": run.id, "execution_spec": spec},
                             dedup_key=f"submit:{run.id}")
        accepted_job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        assert accepted_job is not None
        runtime.jobs.ack(accepted_job)

        prepared = runtime.execution.bundles.create(run.id, {**spec, "provider": "kaggle"})
        runtime.workbench.save_execution(
            run.id, "PREPARING", "", manifest_sha256=prepared.manifest_sha256,
            bundle_ref=prepared.ref,
        )

        adapter = first.kaggle_env
        account = {
            "account_ref": "fixture-account.txt", "provider": "kaggle",
            "username": "fixture-user", "identity_verified": True,
        }
        cookie = tmp_path / "fixture-cookie.json"
        cookie.write_text("fixture only", encoding="utf-8")
        adapter.account_snapshot = lambda account_ref: account if account_ref == account["account_ref"] else None
        adapter.credential_resolver = lambda account_ref: {
            "verified_username": "fixture-user", "api_token": "fixture-token",
            "cookie_file": str(cookie),
        }

        manifest = load_verified(Path(prepared.ref), prepared.manifest_sha256)
        remote_output = tmp_path / "remote-output"
        remote_output.mkdir()
        from agent_platform.workloads.training_linear import run as run_training
        run_training({
            "run_id": run.id,
            "config": {**manifest["config"], "steps": 5},
            "output_dir": str(remote_output),
            "source_sha256": manifest["source"]["sha256"],
            "data_sha256": manifest["data_sha256"],
            "evaluation_sha256": manifest["evaluation_sha256"],
            "compatibility_sha256": manifest["compatibility_sha256"],
            "environment": {"python": "3.12.13"},
        })
        checkpoint_bytes = (remote_output / "checkpoint.json").read_bytes()

        call_log = []
        session_records = [
            {"stream_name": "stdout", "time": 1.0, "data": "checkpoint step 5 persisted"},
            {"stream_name": "stdout", "time": 2.0, "data": "cancel acknowledged"},
        ]

        class FixtureAccountClient:
            def identity(self):
                return {"active": True, "username": "fixture-user"}

            def cancel_session(self, session_id):
                call_log.append(("cancel", session_id))

            def session_logs(self, session_id):
                call_log.append(("logs", session_id))
                return list(session_records)

            def download_output(self, url, *, max_bytes):
                assert url == "fixture://exact-checkpoint"
                assert max_bytes <= 1_000_000
                call_log.append(("download", url))
                return checkpoint_bytes

            def close(self):
                pass

        adapter.client_factory = lambda *_args: FixtureAccountClient()
        prepared_handle = adapter.prepare(
            prepared.ref, run.id, prepared.manifest_sha256,
            {"account_ref": account["account_ref"], "account_username": account["username"]},
        )
        handle_value = json.loads(prepared_handle)
        intent_path = Path(handle_value["package_path"]).parent / "intent.json"
        actual_ref = handle_value["slug"]
        session_id, kernel_id, script_version_id = 354410823, 136662768, 215678890
        adapter._save_receipt(intent_path, {
            "version": 1,
            "script_version_id": script_version_id,
            "kernel_id": kernel_id,
            "session_id": session_id,
            "actual_ref": actual_ref,
            "receipt_source_sha256": _normalized_notebook_sha256(
                Path(handle_value["package_path"]).read_text(encoding="utf-8"),
            ),
        })
        exact_handle_value = {
            **handle_value,
            "actual_ref": actual_ref,
            "version": 1,
            "script_version_id": script_version_id,
            "kernel_id": kernel_id,
            "session_id": session_id,
        }
        exact_handle = json.dumps(exact_handle_value, sort_keys=True, separators=(",", ":"))

        snapshot = {
            "status": "CANCELLED",
            "kernel_id": kernel_id,
            "script_version_id": script_version_id,
            "kernel_session_id": session_id,
            "files": [{
                "full_path": "ailab_bundle/output/checkpoint.json",
                "url": "fixture://exact-checkpoint",
                "size": len(checkpoint_bytes),
            }],
        }

        def exact_remote_view(target, args, timeout):
            assert target == "agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view"
            assert args[1:] == ("fixture-user", actual_ref, 1, kernel_id)
            assert timeout == 7
            call_log.append(("exact-view", args[3]))
            return snapshot

        monkeypatch.setattr(kaggle_adapter, "_bounded_remote_call", exact_remote_view)
        runtime.workbench.save_execution(
            run.id, "RUNNING", exact_handle, manifest_sha256=prepared.manifest_sha256,
            bundle_ref=prepared.ref,
        )
        assert json.loads(runtime.workbench.execution(run.id).handle)["session_id"] == session_id
        runtime.runs.request_cancel(run.id, actor_id=settings.local_user)
        assert runtime.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED
        cancel_job = runtime.jobs.dequeue(kind="run.cancel")
        assert cancel_job is not None
        runtime.execution.process_cancel(cancel_job)

        # Kaggle's accepted stop request is persisted, but it is not terminal.
        assert runtime.workbench.cancel_operation_state(run.id) == "ACKNOWLEDGED"
        assert runtime.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED
        assert call_log.count(("cancel", session_id)) == 1

        snapshot["status"] = "CANCEL_ACKNOWLEDGED"
        acknowledged = adapter.inspect(exact_handle)
        assert acknowledged.state == "RUNNING"
        runtime.execution.monitor(
            run.id, exact_handle, None, prepared.manifest_sha256, prepared.ref,
        )
        assert runtime.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED

        # Exact-looking terminal strings cannot settle the run when they name
        # a different session or script version than the durable receipt.
        snapshot.update(status="CANCELED", kernel_session_id=session_id + 1)
        assert adapter.inspect(exact_handle).state == "UNKNOWN"
        runtime.execution.monitor(
            run.id, exact_handle, None, prepared.manifest_sha256, prepared.ref,
        )
        assert runtime.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED
        snapshot.update(kernel_session_id=session_id, script_version_id=script_version_id + 1)
        assert adapter.inspect(exact_handle).state == "UNKNOWN"
        runtime.execution.monitor(
            run.id, exact_handle, None, prepared.manifest_sha256, prepared.ref,
        )
        assert runtime.runs.require(run.id).status == RunStatus.CANCEL_REQUESTED

        snapshot.update(script_version_id=script_version_id)
        exact_observation = adapter.inspect(exact_handle)
        assert exact_observation.state == "CANCELLED", exact_observation.detail
        snapshot["status"] = "CANCELED"
        alias_observation = adapter.inspect(exact_handle)
        assert alias_observation.state == "CANCELLED", alias_observation.detail

        runtime.execution.monitor(
            run.id, exact_handle, None, prepared.manifest_sha256, prepared.ref,
        )

        assert runtime.runs.require(run.id).status == RunStatus.CANCELLED
        assert runtime.workbench.cancel_operation_state(run.id) == "TERMINAL"
        saved_execution = runtime.workbench.execution(run.id)
        assert saved_execution.state == "CANCELLED"
        assert json.loads(saved_execution.handle)["session_id"] == session_id
        artifacts = runtime.workbench.artifacts(run.id)
        assert artifacts, runtime.workbench.logs(run.id)
        checkpoint_artifact = next(item for item in artifacts if item["kind"] == "checkpoint")
        assert checkpoint_artifact["relative_path"] == "output/checkpoint.json"
        assert (Path(prepared.ref) / "output" / "checkpoint.json").read_bytes() == checkpoint_bytes
        assert len([event for event in runtime.events.list(workspace.id, aggregate_id=run.id)
                    if event.event_type == "run.cancelled"]) == 1
        with runtime.session.connection() as db:
            submit_row = db.execute(
                "SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",
                (run.id,),
            ).fetchone()
        assert tuple(submit_row) == ("done", 1)
        assert call_log.count(("cancel", session_id)) == 1
        assert any(item[0] == "download" for item in call_log)

        first.close()
        second = Platform(settings)
        second.initialize()
        second.scheduler.stop()

        class ApiBridge:
            def __init__(self, http):
                self.http = http

            def call(self, method, path, body=None):
                response = self.http.request(method, path, json=body)
                assert response.status_code < 400, response.text
                return response.json()

        with TestClient(
            create_app(platform=second), base_url="http://127.0.0.1", client=("127.0.0.1", 54322),
        ) as http:
            prefix = f"/v1/workspaces/{workspace.id}/runs/{run.id}"
            api_run = http.get(prefix).json()
            assert api_run["status"] == "CANCELLED"
            api_artifacts = http.get(prefix + "/artifacts").json()
            assert any(item["kind"] == "checkpoint" for item in api_artifacts)
            api_logs = http.get(prefix + "/logs").json()
            assert any("checkpoint step 5 persisted" in item["text"] for item in api_logs["items"])

            monkeypatch.setattr(mcp_server, "client", ApiBridge(http))
            mcp_run = json.loads(mcp_server.run_get(
                workspace.id, run.id, sections="artifacts,logs,timeline", log_limit=20,
            ))
            assert mcp_run["run"]["status"] == "CANCELLED"
            assert any(item["kind"] == "checkpoint" for item in mcp_run["artifacts"])
            assert any("cancel acknowledged" in item["text"] for item in mcp_run["logs"]["items"])
            assert any(item["event_type"] == "run.cancelled" for item in mcp_run["timeline"])
    finally:
        if second is not None:
            second.close()
        elif first._initialized:
            first.close()
