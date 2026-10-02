"""Hard-bounded process boundary for the optional pinned W&B public reader."""
from __future__ import annotations

import json
from importlib import metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from agent_platform.application.tracking_service import TrackingReadError
from agent_platform.execution.supervisor import (
    _assign_suspended_to_job,
    _resume_primary_thread,
    _terminate_job_handle,
)
from agent_platform.infrastructure.wandb_sdk_contract import SDK_VERSION
from agent_platform.ports.tracking import TrackingBatch, TrackingReadiness


HARD_DEADLINE_SECONDS = 25
MAX_REQUEST_BYTES = 16_384
MAX_RESPONSE_BYTES = 1_500_000
JOB_MEMORY_LIMIT_BYTES = 512 * 1024 * 1024


class WandbSdkProcessReader:
    """The optional SDK is never imported into the coordinator process."""

    def __init__(self, *, enabled: bool = False, api_key_provider=None,
                 timeout_seconds: int = HARD_DEADLINE_SECONDS, process_factory=subprocess.Popen,
                 package_version_provider=None):
        self.enabled = bool(enabled)
        self._api_key_provider = api_key_provider or (lambda: os.environ.get("AGENT_WANDB_API_KEY", ""))
        self._package_version_provider = package_version_provider or metadata.version
        self.timeout_seconds = min(float(timeout_seconds), HARD_DEADLINE_SECONDS)
        if self.timeout_seconds <= 0:
            raise ValueError("W&B child deadline must be positive")
        self._process_factory = process_factory
        self._readiness = self._probe_readiness()

    def readiness(self) -> TrackingReadiness:
        """Return the startup capability snapshot without importing or starting the SDK."""
        return self._readiness

    def _probe_readiness(self) -> TrackingReadiness:
        if not self.enabled:
            return TrackingReadiness("DISABLED")
        try:
            api_key = self._api_key_provider()
        except Exception:
            api_key = ""
        if not isinstance(api_key, str) or not api_key:
            return TrackingReadiness("CREDENTIALS_MISSING")
        try:
            installed = self._package_version_provider("wandb")
        except metadata.PackageNotFoundError:
            return TrackingReadiness("SDK_MISSING")
        except Exception:
            return TrackingReadiness("SDK_MISSING")
        if installed != SDK_VERSION:
            return TrackingReadiness("SDK_VERSION_MISMATCH")
        return TrackingReadiness("READY")

    def read(self, binding, cursor):
        if not self.enabled:
            raise TrackingReadError("CONFIGURED_UNAVAILABLE")
        api_key = self._api_key_provider()
        if not isinstance(api_key, str) or not api_key:
            raise TrackingReadError("CONFIGURED_UNAVAILABLE")
        scratch = Path(tempfile.mkdtemp(prefix="ailab-wandb-reader-")).resolve()
        try:
            if os.name != "nt":
                os.chmod(scratch, 0o700)
            for name in ("config", "cache", "data", "run"):
                (scratch / name).mkdir()
            payload = {
                "entity": binding.entity,
                "project": binding.project,
                "remote_run_id": binding.remote_run_id,
                "history_traversed_end": cursor.history_traversed_end,
                "artifact_cursor": cursor.artifact_cursor if cursor.artifact_has_more else None,
            }
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(encoded) > MAX_REQUEST_BYTES:
                raise TrackingReadError("INVALID_RESPONSE")
            command = [sys.executable, "-m", "agent_platform.infrastructure.wandb_sdk_worker"]
            env = self._child_environment(scratch, api_key)
            output = self._run_bounded(command, cwd=scratch, env=env, request=encoded)
            result = json.loads(output.decode("utf-8"))
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise TrackingReadError("INVALID_RESPONSE")
            if not result["ok"]:
                category = result.get("category")
                if category not in {"CONFIGURED_UNAVAILABLE", "DEPENDENCY_MISSING", "TIMEOUT", "REMOTE_AUTH",
                                    "RATE_LIMITED", "INVALID_RESPONSE", "REMOTE_UNAVAILABLE", "BUDGET_EXHAUSTED"}:
                    category = "REMOTE_UNAVAILABLE"
                raise TrackingReadError(category)
            expected = {"ok", "summary", "history", "artifacts", "history_traversed_end", "history_complete",
                        "artifact_cursor", "artifact_has_more"}
            if set(result) != expected:
                raise TrackingReadError("INVALID_RESPONSE")
            return TrackingBatch(
                summary=tuple((item[0], item[1]) for item in result["summary"]),
                history=tuple((item[0], item[1], item[2]) for item in result["history"]),
                artifacts=tuple(result["artifacts"]),
                history_traversed_end=result["history_traversed_end"],
                history_complete=result["history_complete"],
                artifact_cursor=result["artifact_cursor"],
                artifact_has_more=result["artifact_has_more"],
            )
        except TrackingReadError:
            raise
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise TrackingReadError("REMOTE_UNAVAILABLE") from None
        finally:
            # This is the exact scratch directory created above. It never
            # points inside a workspace, project, or user W&B cache.
            try:
                shutil.rmtree(scratch)
            except OSError:
                pass

    @staticmethod
    def _child_environment(scratch: Path, api_key: str):
        env = {"PATH": os.environ.get("PATH", "")}
        for name in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            value = os.environ.get(name)
            if value:
                env[name] = value
        if os.name == "nt":
            env["TEMP"] = str(scratch / "run")
            env["TMP"] = str(scratch / "run")
            env["USERPROFILE"] = str(scratch)
            env["APPDATA"] = str(scratch / "config")
        else:
            env["HOME"] = str(scratch)
            env["TMPDIR"] = str(scratch / "run")
        project_root = Path(__file__).resolve().parents[2]
        env.update({
            "PYTHONPATH": str(project_root),
            "AGENT_WANDB_API_KEY": api_key,
            "WANDB_BASE_URL": "https://api.wandb.ai",
            "WANDB_CONFIG_DIR": str(scratch / "config"),
            "WANDB_CACHE_DIR": str(scratch / "cache"),
            "WANDB_DATA_DIR": str(scratch / "data"),
            "WANDB_DIR": str(scratch / "run"),
            "WANDB_SILENT": "true",
            "WANDB_CONSOLE": "off",
        })
        return env

    def _run_bounded(self, command, *, cwd: Path, env: dict[str, str], request: bytes) -> bytes:
        started = time.monotonic()
        deadline = started + self.timeout_seconds
        creationflags = 0
        popen_options = {"cwd": cwd, "env": env, "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                         "stderr": subprocess.DEVNULL, "bufsize": 0, "close_fds": True}
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)
            popen_options["creationflags"] = creationflags
        else:
            popen_options["start_new_session"] = True
        child = self._process_factory(command, **popen_options)
        job_handle = None
        if os.name == "nt":
            try:
                job_handle = _assign_suspended_to_job(
                    child, "Local\\AILAB_WANDB_" + uuid.uuid4().hex,
                    return_handle=True, memory_limit_bytes=JOB_MEMORY_LIMIT_BYTES,
                )
                _resume_primary_thread(child)
            except BaseException:
                if job_handle:
                    try:
                        _terminate_job_handle(job_handle, 1)
                    except OSError:
                        pass
                    job_handle = None
                try:
                    child.kill()
                    child.wait(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    pass
                raise

        output = bytearray()
        overflow = threading.Event()
        drain_error = []

        def drain():
            try:
                while True:
                    block = child.stdout.read(8192)
                    if not block:
                        return
                    if len(output) + len(block) > MAX_RESPONSE_BYTES:
                        overflow.set()
                    elif not overflow.is_set():
                        output.extend(block)
            except OSError as exc:
                drain_error.append(type(exc).__name__)

        def send_request():
            try:
                child.stdin.write(request)
                child.stdin.flush()
                child.stdin.close()
            except (BrokenPipeError, OSError):
                try:
                    child.stdin.close()
                except OSError:
                    pass

        reader = threading.Thread(target=drain, name="wandb-sdk-output-drain", daemon=True)
        writer = threading.Thread(target=send_request, name="wandb-sdk-request-writer", daemon=True)
        reader.start()
        writer.start()
        timed_out = False
        try:
            while True:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if child.poll() is not None:
                    break
                if overflow.is_set():
                    break
                time.sleep(0.01)
        finally:
            # Always terminate the whole child tree, even after a valid result:
            # W&B Core can outlive the Python API process.
            self._terminate_child_tree(child, job_handle)
            job_handle = None
        writer.join(timeout=1)
        reader.join(timeout=2)
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._terminate_child_tree(child, None)
            raise TrackingReadError("TIMEOUT")
        if timed_out:
            raise TrackingReadError("TIMEOUT")
        if overflow.is_set() or len(output) > MAX_RESPONSE_BYTES:
            raise TrackingReadError("BUDGET_EXHAUSTED")
        if reader.is_alive() or writer.is_alive() or drain_error:
            raise TrackingReadError("TIMEOUT")
        if child.returncode != 0:
            raise TrackingReadError("REMOTE_UNAVAILABLE")
        return bytes(output)

    @staticmethod
    def _terminate_child_tree(child, job_handle):
        if os.name == "nt":
            if job_handle:
                try:
                    _terminate_job_handle(job_handle, 1)
                except OSError:
                    # Closing a configured KILL_ON_JOB_CLOSE handle is the
                    # last-resort tree cleanup; also reap the primary handle.
                    try:
                        child.kill()
                    except OSError:
                        pass
            else:
                try:
                    child.kill()
                except OSError:
                    pass
        else:
            import signal
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    child.kill()
                except OSError:
                    pass
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
                child.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
