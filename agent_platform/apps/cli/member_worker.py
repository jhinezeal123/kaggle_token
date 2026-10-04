"""Foreground member connector: run this project's member-local stage jobs on this machine.

The coordinator only ever opens one durable stage job per role and waits for a receipt, so this
worker is the member half of that protocol: it claims one job, verifies the frozen context it
claimed, runs the locally configured agent CLI exactly once, and reports one bounded receipt.

Nothing here resumes, requeues or replays an attempt. One CLI call per lease, raw agent output
stays in this project's ``.runtime/member/<job>/worker.log``, and the process exits with no
background thread or child left behind.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agent_platform.application.member_job_service import DEFAULT_RESULT_MAX_BYTES, canonical_digest, safe_relative_name
from agent_platform.domain.text_safety import SECRET_TEXT
from agent_platform.ports.agent_runtime import (RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress,
                                                RuntimeRequest, RuntimeResult, RuntimeUncertain)
from agent_platform.sdk.client import ApiClient, ApiError

# One idle connector sleeps this long between empty claims instead of spinning on the API.
IDLE_SECONDS = 5.0
# Lease renewal and cancellation check while one local call is active.
HEARTBEAT_SECONDS = 3.0
HTTP_TIMEOUT_SECONDS = 20.0
# One frozen receipt may be re-sent; a re-send never repeats the local CLI call.
RECEIPT_ATTEMPTS = 3
RECEIPT_RETRY_SECONDS = 2.0
# The server bounds the whole receipt body, so the payload keeps a margin for its envelope.
RECEIPT_MARGIN_BYTES = 4096
RECEIPT_BUDGET_BYTES = DEFAULT_RESULT_MAX_BYTES - RECEIPT_MARGIN_BYTES
CONTEXT_FIELDS = ("max_output_bytes", "prompt", "request_id", "role", "timeout_seconds")
JOB_DIR_PARTS = (".runtime", "member")
CONNECTOR_STATES = {"cancelling", "cancelled", "quarantined", "done"}
EXIT_OK, EXIT_UNCERTAIN, EXIT_LOCAL, EXIT_REFUSED, EXIT_INTERRUPTED = 0, 1, 2, 4, 130


def member_work(*, project: Path, api_url: str | None, workspace_id: str | None, profile: str,
                as_json: bool) -> int:
    """Validate the whole local setup before any network or native call, then serve one workspace."""
    if not api_url:
        raise ValueError("No coordinator URL: pass --api <coordinator URL> or save one with 'config --set-api'")
    if not workspace_id:
        raise ValueError("No workspace: pass --workspace <id> or select one with 'workspace use <id>'")
    if not profile:
        raise ValueError("Pass --profile <profile>: the local agent CLI profile this project is configured with")
    from agent_platform.apps.bootstrap import resolve_agent_runtime
    from agent_platform.apps.settings import Settings
    settings = Settings.from_env(project_root=project)
    decision = resolve_agent_runtime(settings)
    if decision.runtime is None:
        raise ValueError("This project has no authorized local agent CLI to run "
                         f"({decision.unavailable_reason}); configure AGENT_CLI_EXECUTABLE or the Codex CLI first")
    if decision.profile != profile:
        raise ValueError(f"--profile {profile} is not this project's local agent CLI profile "
                         f"({decision.profile}); the coordinator never supplies an executable, argv or model")
    worker = MemberWorker(workspace_id=workspace_id, profile=profile, runtime=decision.runtime,
                          client=ApiClient(api_url, timeout=HTTP_TIMEOUT_SECONDS,
                                           session=os.environ.get("AGENT_PLATFORM_SESSION"),
                                           csrf=os.environ.get("AGENT_PLATFORM_CSRF"),
                                           origin=api_url),
                          project=Path(project), as_json=as_json)
    return worker.serve()


class MemberWorker:
    """One foreground connector for one workspace: claim, run once, report, repeat."""

    def __init__(self, *, workspace_id: str, profile: str, runtime, client: ApiClient, project: Path,
                 as_json: bool, out=None) -> None:
        self._workspace_id, self._profile, self._runtime = workspace_id, profile, runtime
        self._client, self._project, self._as_json = client, project, as_json
        self._out = out if out is not None else sys.stdout
        # `_stop` ends the connector, `_interrupted` is the operator stop and is monotonic: it is never
        # cleared, so a Ctrl+C that lands between a claim and the local call can never be erased.
        self._stop = threading.Event()
        self._interrupted = threading.Event()
        self._job_stop = threading.Event()
        self._beat_stop = threading.Event()
        self._reason: str | None = None
        self._heartbeat: threading.Thread | None = None
        self._beat_job: str | None = None
        self._uncertain = False
        self._job: dict | None = None
        self._log_path: Path | None = None

    # -- lifecycle --------------------------------------------------------------
    def serve(self) -> int:
        """Poll this workspace until the operator interrupts the connector."""
        self._check_enabled()
        self._install_sigint()
        self._say("connected", f"member connector for workspace {self._workspace_id} using local profile "
                               f"{self._profile}; one stage at a time, Ctrl+C to stop")
        while not self._stop.is_set():
            try:
                claimed = self._client.member_claim(self._workspace_id)
            except ApiError as exc:
                if exc.status in (401, 403, 404):
                    self._say("refused", f"the coordinator refused this connector (HTTP {exc.status})")
                    return EXIT_REFUSED
                self._say("waiting", f"claim failed (HTTP {exc.status}); retrying in {IDLE_SECONDS:g}s")
                self._stop.wait(IDLE_SECONDS)
                continue
            except OSError as exc:
                self._say("waiting", f"coordinator unreachable ({type(exc).__name__}); retrying in {IDLE_SECONDS:g}s")
                self._stop.wait(IDLE_SECONDS)
                continue
            job = (claimed or {}).get("job")
            if not isinstance(job, dict):
                self._say("idle", f"no stage queued; polling every {IDLE_SECONDS:g}s")
                self._stop.wait(IDLE_SECONDS)
                continue
            if self._run_job(job) == "uncertain":
                return EXIT_UNCERTAIN
        # The operator stop is monotonic and survives the per-job reason reset, so it decides the code.
        return EXIT_INTERRUPTED if self._interrupted.is_set() else EXIT_OK

    def _check_enabled(self) -> None:
        identity = self._client.call("GET", "/v1/me")
        if not isinstance(identity, dict) or identity.get("member_cli_enabled") is not True:
            raise ValueError("The coordinator has not enabled the member connector: its owner must set "
                             "MEMBER_CLI_ENABLED=true and restart it before any stage can be served")

    def _install_sigint(self) -> None:
        """Ctrl+C (and Ctrl+Break on Windows) stops the active CLI and proves it dead first."""
        def handler(signum, frame):
            self._halt("interrupt")
        for name in ("SIGINT", "SIGBREAK"):
            number = getattr(signal, name, None)
            if number is not None:
                signal.signal(number, handler)

    def _halt(self, reason: str) -> None:
        if self._reason is None:
            self._reason = reason
        self._job_stop.set()
        self._beat_stop.set()
        if reason == "interrupt":
            # The operator stop is monotonic: it survives the next job's per-job reset.
            self._interrupted.set()
        self._stop.set()

    # -- one leased job ---------------------------------------------------------
    def _run_job(self, job: dict) -> str:
        """Run one claimed stage and answer the outcome whose receipt was sent, or "uncertain"."""
        self._job_stop.clear()
        self._beat_stop.clear()
        self._reason = None
        job_id, role, nonce = str(job.get("job_id") or ""), str(job.get("role") or ""), str(job.get("lease_nonce") or "")
        self._job = job
        if self._interrupted.is_set() or self._stop.is_set():
            # A stop that arrived after the claim but before this boundary must never be erased, and no
            # local agent call is made for it: the lease is left to its deadline instead.
            self._log("a foreground stop arrived before this stage was invoked; no local agent call was made")
            self._say("stopped", "the stop arrived before this stage started; no local agent call was made")
            return "stopped"
        self._say("working", f"claimed stage {role} of job {job_id}")
        try:
            context, workdir, request = self._prepare(job, role)
        except (OSError, ValueError, TimeoutError) as exc:
            code = "cli_timeout" if isinstance(exc, TimeoutError) else "invalid_output"
            self._log(f"refused to run this stage: {exc}")
            self._receipt(job, {"outcome": "failed", "nonce": nonce, "context_digest": job.get("context_digest"),
                                "error": {"code": code, "message": ""}})
            return "failed"
        self._log_path = workdir / "worker.log"
        self._log(f"stage {role} of request {context['request_id']} prepared in {workdir.name}")
        self._heartbeat = self._start_heartbeat(job, nonce)
        outcome: tuple[str, str | None] | str
        result = None
        try:
            result = self._runtime.run(request, self._progress, self._cancelled)
            outcome = "done"
        except RuntimeUncertain as exc:
            # The local CLI could not be confirmed stopped: nothing is acknowledged and no receipt is
            # sent, because an attempt that may still be running has no known result.
            self._log(f"the local agent CLI could not be confirmed stopped: {exc}")
            self._say("uncertain", "the local agent process could not be confirmed stopped; no cancellation "
                                   "was acknowledged and no result was reported")
            outcome = "uncertain"
        except RuntimeCancelled as exc:
            self._log(f"the local agent CLI stopped: {exc}")
            if self._reason == "deadline":
                outcome = ("failed", "cli_timeout")
            elif self._reason == "connector":
                outcome = ("stopped", None)
            else:
                # The coordinator or the operator asked for this stop and the runtime proved the
                # process is dead, so the stop itself may be acknowledged.
                outcome = ("cancelled", None)
        except TimeoutError:
            self._log("the local agent CLI passed this stage's timeout")
            outcome = ("failed", "cli_timeout")
        except RuntimePermissionRequired:
            self._log("the local agent CLI asked for a permission decision this worker cannot make")
            outcome = ("failed", "worker_error")
        except (ValueError, RuntimeError) as exc:
            # The exception type alone is logged: a local CLI message may embed raw output, and no
            # raw agent text may reach the console, a row, an event, the job log or the coordinator.
            code = "invalid_output" if isinstance(exc, ValueError) else "cli_exit"
            self._log(f"the local agent CLI failed ({code}: {type(exc).__name__})")
            outcome = ("failed", code)
        if not self._stop_heartbeat():
            # A heartbeat thread that outlives its stage could still renew or halt this lease and its
            # late callback must never land on another stage, so nothing is reported and nothing else
            # is claimed: the connector exits uncertain instead.
            self._uncertain = True
            self._log("the stage heartbeat did not stop within its bound; no result was reported")
            self._say("uncertain", "the lease heartbeat did not finish in time: no result was reported "
                                   "and no further stage will be claimed")
            return "uncertain"
        if isinstance(outcome, tuple):
            kind, code = outcome
            if kind == "cancelled":
                self._receipt(job, {"outcome": "cancelled", "nonce": nonce})
                return "cancelled"
            if kind == "stopped":
                return "stopped"
            self._receipt_failed(job, code)
            return "failed"
        if outcome != "done":
            return outcome
        refusal = self._refuse_payload(role, result)
        if refusal is not None:
            self._log(f"the finished stage result was not sent: {refusal}")
            self._receipt_failed(job, "invalid_output")
            return "failed"
        payload = {"role": role, "text": result.text,
                   "files": {name: base64.b64encode(content).decode("ascii")
                             for name, content in result.files.items()}}
        sent = self._receipt(job, {"outcome": "done", "nonce": nonce,
                                   "context_digest": job.get("context_digest"), "payload": payload})
        return "done" if sent else "stopped"

    def _receipt_failed(self, job: dict, code: str) -> bool:
        """One documented failure code with an empty message: raw local output never travels."""
        return self._receipt(job, {"outcome": "failed", "nonce": job.get("lease_nonce"),
                                   "context_digest": job.get("context_digest"),
                                   "error": {"code": code, "message": ""}})

    def _prepare(self, job: dict, role: str) -> tuple[dict, Path, RuntimeRequest]:
        """Verify the frozen stage context and build the one local request this lease authorizes."""
        context = self._frozen_context(job, role)
        remaining = self._deadline_seconds(job)
        workdir = self._job_dir(str(job.get("job_id")))
        timeout = max(1, min(int(context["timeout_seconds"]), remaining))
        budget = min(int(context["max_output_bytes"]), RECEIPT_BUDGET_BYTES)
        return context, workdir, RuntimeRequest(context["request_id"], role, context["prompt"], workdir,
                                                timeout_seconds=timeout, max_output_bytes=budget)

    @staticmethod
    def _frozen_context(job: dict, role: str) -> dict:
        """The claimed stage must be exactly the frozen context its digest covers, or nothing runs."""
        raw = job.get("prompt")
        try:
            context = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            context = None
        if not isinstance(context, dict) or tuple(sorted(context)) != CONTEXT_FIELDS:
            raise ValueError("the claimed stage context is not the frozen shape this worker runs")
        if context.get("role") != role or not isinstance(context.get("prompt"), str) or not context["prompt"]:
            raise ValueError("the claimed stage context does not match its own role and prompt")
        if not isinstance(context.get("request_id"), str) or not context["request_id"]:
            raise ValueError("the claimed stage context has no request identity")
        for name in ("timeout_seconds", "max_output_bytes"):
            value = context.get(name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"the claimed stage context has an invalid {name}")
        if canonical_digest(context) != job.get("context_digest"):
            raise ValueError("the claimed stage context does not match its frozen digest")
        return context

    @staticmethod
    def _deadline_seconds(job: dict) -> int:
        deadline = _moment(job.get("deadline_at"), "the claimed stage has no valid absolute deadline")
        remaining = int((deadline - datetime.now(timezone.utc)).total_seconds())
        if remaining < 1:
            raise TimeoutError("the claimed stage deadline had already passed")
        return remaining

    def _job_dir(self, job_id: str) -> Path:
        """One isolated working directory per job, always inside this project's runtime tree."""
        if not job_id or "/" in job_id or "\\" in job_id or job_id in {".", ".."}:
            raise ValueError("the claimed stage has no usable job identity")
        root = self._project.joinpath(*JOB_DIR_PARTS).resolve()
        workdir = (root / job_id).resolve()
        if root not in workdir.parents:
            raise ValueError("the member job directory escaped this project")
        workdir.mkdir(parents=True, exist_ok=True)
        return workdir

    # -- local call, lease and receipts -----------------------------------------
    def _cancelled(self) -> bool:
        """The runtime's cancellation signal: coordinator stop, operator interrupt or stage deadline."""
        if not self._job_stop.is_set() and not self._interrupted.is_set():
            job = self._job if isinstance(self._job, dict) else {}
            try:
                expired = _moment(job.get("deadline_at"), "invalid deadline") <= datetime.now(timezone.utc)
            except ValueError:
                expired = False
            if expired:
                self._halt("deadline")
        return self._job_stop.is_set() or self._interrupted.is_set()

    def _progress(self, event: RuntimeProgress) -> None:
        self._log(f"{event.stage}: {event.message}")

    def _start_heartbeat(self, job: dict, nonce: str) -> threading.Thread:
        """Renew the lease while the local call runs, and stop it if the coordinator says so."""
        job_id = str(job.get("job_id"))
        self._beat_job = job_id

        def beat():
            while not self._beat_stop.wait(HEARTBEAT_SECONDS):
                # Every halt is bound to the stage this thread was started for: a late callback can
                # never stop a stage that came after it.
                if self._beat_job != job_id:
                    return
                try:
                    state = self._client.member_heartbeat(self._workspace_id, job_id, nonce)
                except ApiError as exc:
                    if self._beat_job != job_id:
                        return
                    self._halt("connector")
                    self._log(f"lease renewal refused (HTTP {exc.status}); stopping the local CLI")
                    return
                except OSError as exc:
                    if self._beat_job != job_id:
                        return
                    self._halt("connector")
                    self._log(f"the coordinator became unreachable ({type(exc).__name__}); stopping the local CLI")
                    return
                if state.get("cancel_requested") or state.get("state") in CONNECTOR_STATES:
                    if self._beat_job != job_id:
                        return
                    self._halt("coordinator")
                    self._log("the coordinator asked this stage to stop; stopping the local CLI")
                    return
        thread = threading.Thread(target=beat, name="member-heartbeat", daemon=True)
        thread.start()
        return thread

    def _stop_heartbeat(self) -> bool:
        """Stop the stage heartbeat and report whether it really finished.

        The join is bounded by the heartbeat's own HTTP timeout plus one interval, so a renewal that
        is blocked in the client is either waited out or reported as unfinished. An unfinished
        heartbeat is never treated as stopped: the caller reports nothing and claims nothing.
        """
        self._beat_stop.set()
        thread, self._heartbeat = self._heartbeat, None
        self._beat_job = None
        if thread is None:
            return True
        thread.join(timeout=HTTP_TIMEOUT_SECONDS + HEARTBEAT_SECONDS + 2.0)
        return not thread.is_alive()

    def _receipt(self, job: dict, body: dict) -> bool:
        """Send one frozen receipt. Retries reuse the same body; the local CLI is never re-run."""
        for attempt in range(RECEIPT_ATTEMPTS):
            try:
                self._client.member_result(self._workspace_id, str(job.get("job_id")), body)
                self._log(f"receipt {body.get('outcome')} accepted")
                return True
            except ApiError as exc:
                if exc.status in (401, 403, 409):
                    self._log(f"receipt {body.get('outcome')} refused (HTTP {exc.status}); no rerun of the stage")
                    return False
                self._log(f"receipt attempt {attempt + 1} failed (HTTP {exc.status})")
            except OSError as exc:
                self._log(f"receipt attempt {attempt + 1} could not reach the coordinator ({type(exc).__name__})")
            if attempt + 1 < RECEIPT_ATTEMPTS:
                time.sleep(RECEIPT_RETRY_SECONDS)
        self._log("the receipt could not be delivered; the stage stays leased and needs review")
        return False

    @staticmethod
    def _refuse_payload(role: str, result: RuntimeResult) -> str | None:
        """The one local reason this result must not travel, or None. Never the content itself."""
        if any(not safe_relative_name(name) for name in result.files):
            return "a produced file name is outside this contract"
        if SECRET_TEXT.search(result.text) or any(
                SECRET_TEXT.search(content.decode("utf-8", errors="ignore")) for content in result.files.values()):
            return "the output appears to carry a credential"
        payload = {"role": role, "text": result.text,
                   "files": {name: base64.b64encode(content).decode("ascii")
                             for name, content in result.files.items()}}
        try:
            body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            size = len(body.encode("utf-8"))
        except (TypeError, ValueError, UnicodeEncodeError):
            return "the output could not be encoded for transfer"
        return "the output exceeds the bounded transfer budget" if size > RECEIPT_BUDGET_BYTES else None

    # -- operator output --------------------------------------------------------
    def _say(self, state: str, message: str) -> None:
        if self._as_json:
            print(json.dumps({"state": state, "workspace_id": self._workspace_id, "profile": self._profile,
                              "message": message}), file=self._out, flush=True)
        else:
            print(f"member: {state}: {message}", file=self._out, flush=True)

    def _log(self, message: str) -> None:
        """Local private job log: never sent anywhere, never printed as agent output."""
        line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}\n"
        if self._log_path is not None:
            try:
                with self._log_path.open("a", encoding="utf-8") as stream:
                    stream.write(line)
            except OSError:
                pass
        if not self._as_json:
            print(f"member: {message}", file=self._out, flush=True)


def _moment(value: object, message: str) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(message) from exc
    if moment.tzinfo is None:
        raise ValueError(message)
    return moment
