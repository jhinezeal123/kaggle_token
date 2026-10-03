from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Protocol


class AccountDiscoveryError(RuntimeError):
    """Safe, actionable local registry errors; never contains file contents."""


class AccountInventory(Protocol):
    """Read-only local account metadata plus explicit bounded refresh boundary."""
    def discover(self) -> list[dict[str, Any]]: ...
    def refresh(self, account_ref: str) -> dict[str, Any]: ...


class AccountSnapshotStore(Protocol):
    def account_snapshots(self) -> list[dict[str, Any]]: ...
    def save_local_account_snapshot(self, snapshot: dict[str, Any]) -> None: ...
    def mark_account_missing(self, account_ref: str) -> None: ...
    def mark_account_discovery_stale(self, safe_reason: str) -> None: ...
    def enqueue_account_refresh(self, account_ref: str) -> str: ...
    def account_refresh_job(self, job_id: str) -> dict[str, Any] | None: ...
    def account_refresh_jobs(self, limit: int = 50) -> list[dict[str, Any]]: ...
    def claim_account_refresh(self) -> dict[str, str] | None: ...
    def finish_account_refresh(self, job_id: str, account_ref: str, lease_token: str, snapshot: dict[str, Any]) -> bool: ...
    def fail_account_refresh(self, job_id: str, lease_token: str, message: str) -> bool: ...


@dataclass(frozen=True)
class AccountSafeSnapshot:
    """Server-derived account view for one workspace member or viewer.

    The allowlist is explicit: no credential paths, raw provider errors, global
    registry entries or other-workspace session identities can cross this port.
    """

    account_ref: str
    provider: str
    state: str
    identity_verified: bool
    launch_ready: bool
    alias: str | None = None
    username: str | None = None
    observed_at: str | None = None
    stale: bool = False
    quota_stale: bool = False
    sessions_stale: bool = False
    quota: dict[str, Any] | None = None
    active_sessions: int | None = None
    unavailable_reason: str | None = None
    capabilities: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "account_ref": self.account_ref, "provider": self.provider, "state": self.state,
            "identity_verified": self.identity_verified, "launch_ready": self.launch_ready,
            "alias": self.alias, "username": self.username, "observed_at": self.observed_at,
            "stale": self.stale, "quota_stale": self.quota_stale, "sessions_stale": self.sessions_stale,
            "unavailable_reason": self.unavailable_reason,
            "capabilities": list(self.capabilities),
        }
        if self.quota is not None:
            row["quota"] = self.quota
        if self.active_sessions is not None:
            row["active_sessions"] = self.active_sessions
        return row


class WorkspaceAccountAccess(Protocol):
    """Read and administer the exact account references granted to one workspace."""

    def workspace_accounts(self, workspace_id: str, actor_id: str) -> dict[str, Any]: ...
    def capabilities(self, workspace_id: str, actor_id: str) -> dict[str, bool]: ...
    def grant(self, workspace_id: str, actor_id: str, account_ref: str) -> dict[str, Any]: ...
    def revoke(self, workspace_id: str, actor_id: str, account_ref: str) -> dict[str, Any]: ...
