from __future__ import annotations

import json
import os
from typing import Sequence

import kaggle_pool as legacy_pool

from agent_platform.ports.compute import (
    ComputeAccount, ComputeHandle, ComputeProvider, ComputeRequest, ComputeState, ComputeStatus,
)


_STATUS_MAP = {
    "QUEUED": ComputeState.QUEUED,
    "RUNNING": ComputeState.RUNNING,
    "COMPLETE": ComputeState.SUCCEEDED,
    "SUCCEEDED": ComputeState.SUCCEEDED,
    "ERROR": ComputeState.FAILED,
    "FAILED": ComputeState.FAILED,
    "CANCELLED": ComputeState.CANCELLED,
    "CANCELED": ComputeState.CANCELLED,
    "CANCEL_ACKNOWLEDGED": ComputeState.CANCELLED,
}


class KaggleComputeProvider(ComputeProvider):
    """Adapter over existing kaggle_pool; legacy behavior remains untouched."""

    @property
    def name(self) -> str:
        return "kaggle"

    def submit(self, request: ComputeRequest) -> ComputeHandle:
        if not request.account_ref:
            raise ValueError("Kaggle requires account_ref")
        folder = request.notebook_path
        if not folder:
            raise ValueError("Kaggle requires experiment.notebook_path to point to a kernel folder")
        if os.path.isfile(folder):
            folder = os.path.dirname(folder)

        result = legacy_pool.push_notebook_core(
            request.account_ref,
            folder,
            request.accelerator,
            request.metadata.get("timeout"),
        )
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:
                result = {"raw": result}
        remote_ref = self._kernel_ref(folder)
        remote_run_id = result.get("kernel_session_id") or result.get("kernelSessionId") or result.get("runId")
        return ComputeHandle(
            provider=self.name,
            account_ref=request.account_ref,
            remote_run_id=str(remote_run_id) if remote_run_id is not None else None,
            remote_ref=remote_ref,
            metadata={"save_response": result},
        )

    def status(self, handle: ComputeHandle) -> ComputeStatus:
        if not handle.account_ref:
            return ComputeStatus(ComputeState.UNKNOWN, message="missing Kaggle account_ref")
        data = legacy_pool.running_sessions(handle.account_ref)
        sessions = data.get("sessions", []) if isinstance(data, dict) else data
        match = None
        for session in sessions or []:
            sid = session.get("kernel_session_id")
            if handle.remote_run_id and sid is not None and str(sid) == str(handle.remote_run_id):
                match = session
                break
            if handle.remote_ref and session.get("ref") == handle.remote_ref:
                match = session
                break
        if match is None:
            return ComputeStatus(ComputeState.UNKNOWN, message="run not present in current Kaggle session list")
        raw = str(match.get("status") or "").upper()
        return ComputeStatus(state=_STATUS_MAP.get(raw, ComputeState.UNKNOWN), message=match.get("note"))

    def cancel(self, handle: ComputeHandle) -> None:
        if not handle.account_ref:
            raise ValueError("missing Kaggle account_ref")
        sid = int(handle.remote_run_id) if handle.remote_run_id and handle.remote_run_id.isdigit() else None
        result = legacy_pool.cancel_core(handle.account_ref, kernel_session_id=sid, kernel_ref=handle.remote_ref)
        if isinstance(result, dict) and result.get("cancelled") is False and not result.get("noop"):
            raise RuntimeError(result.get("error") or "Kaggle cancellation failed")

    def logs(self, handle: ComputeHandle, *, tail: int = 400) -> str:
        if not handle.account_ref:
            raise ValueError("missing Kaggle account_ref")
        sid = int(handle.remote_run_id) if handle.remote_run_id and handle.remote_run_id.isdigit() else None
        text = legacy_pool.get_session_logs_core(
            handle.account_ref,
            kernel_session_id=sid,
            kernel_ref=handle.remote_ref,
            wait_seconds=3,
        )
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False, indent=2)
        return "\n".join(text.splitlines()[-tail:])

    def list_accounts(self) -> Sequence[ComputeAccount]:
        result = []
        for account in legacy_pool.list_accounts_public():
            if account.get("error"):
                continue
            ref = account.get("account") or account.get("alias")
            result.append(ComputeAccount(
                provider=self.name,
                account_ref=ref,
                display_name=account.get("alias") or account.get("username") or ref,
                available=not bool(account.get("cookie_revoked")),
                metadata={
                    "username": account.get("username"),
                    "cookie_expired": account.get("cookie_expired"),
                    "cookie_valid_for_hours": account.get("cookie_valid_for_hours"),
                    "has_profile": account.get("has_profile"),
                },
            ))
        return result

    @staticmethod
    def _kernel_ref(folder: str) -> str | None:
        path = os.path.join(folder, "kernel-metadata.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh).get("id")
        except Exception:
            return None
