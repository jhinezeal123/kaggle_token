"""Workspace-scoped account access over durable grants and cached snapshots.

The service answers two separate questions and never conflates them:

* **authorization** -- what this actor may do in this workspace (capabilities), derived
  from catalog membership plus the configured coordinator identity only;
* **operational readiness** -- whether one exact granted account could actually be
  launched right now (`launch_ready`), derived from the cached identity snapshot and the
  injected local launch policy.

Reads touch only the durable grants table and the cached account snapshot: one grant read
and one snapshot read per workspace response, no discovery, no credential read, no refresh
side effect and no provider or network call.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable

from agent_platform.application.account_service import _credential_shaped
from agent_platform.ports.accounts import AccountSafeSnapshot, WorkspaceAccountAccess
from agent_platform.ports.errors import NotFoundError, PermissionDeniedError

READ_ROLES = frozenset({"owner", "member", "viewer"})
WRITE_ROLES = frozenset({"owner", "member"})
# Canonical cached quota hours, exactly as AccountService._safe_snapshot emits them.
_ACCELERATORS = ("gpu", "tpu")
_HOUR_KEYS = ("used_h", "remaining_h", "total_h")
_MAX_HOURS = 1_000_000.0
_MAX_TEXT = 320
_UNKNOWN_UNIT = {"available": False, "unit": "unknown"}
_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def _safe_text(value: Any) -> str | None:
    """Keep short printable metadata; raw control characters are rejected before trimming.

    Credential-shaped text is dropped through the same business rule the account service already
    uses when it writes a snapshot, so a malformed cached alias or username can never be echoed
    back to a member through this projection.
    """
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    if _credential_shaped(value):
        return None
    text = value.strip()
    return text or None


def _safe_username(value: Any) -> str | None:
    """A canonical short Kaggle identity, or nothing."""
    text = _safe_text(value)
    return text if text is not None and _USERNAME.match(text) else None


def _safe_hours(value: Any) -> float | None:
    if type(value) not in {int, float} or isinstance(value, bool):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > _MAX_HOURS:
        return None
    return number


def _safe_quota(value: Any) -> dict[str, Any] | None:
    """Report canonical hour triples only; any other shape is labelled, never converted."""
    if not isinstance(value, dict):
        return None
    safe: dict[str, Any] = {}
    for accelerator in _ACCELERATORS:
        item = value.get(accelerator)
        if not isinstance(item, dict):
            continue
        hours = {key: _safe_hours(item.get(key)) for key in _HOUR_KEYS}
        if any(number is None for number in hours.values()):
            # Legacy counters, malformed numbers or unknown units carry no hour meaning.
            safe[accelerator] = dict(_UNKNOWN_UNIT)
            continue
        if abs(hours["remaining_h"] - max(0.0, hours["total_h"] - hours["used_h"])) > 0.05:
            safe[accelerator] = {"available": False, "unit": "hours",
                                 "reason": "The cached quota snapshot is inconsistent"}
            continue
        safe[accelerator] = {key: round(number, 3) for key, number in hours.items()}
    return safe or None


def _safe_active_sessions(cached: dict[str, Any]) -> int | None:
    """Aggregate count only: per-session kernel and notebook identities never cross this port."""
    count = cached.get("session_count")
    if type(count) is int and not isinstance(count, bool) and 0 <= count <= 1_000_000:
        return count
    sessions = cached.get("sessions")
    return len(sessions) if isinstance(sessions, list) else None


class WorkspaceAccountAccessService(WorkspaceAccountAccess):
    """Membership-scoped read plus coordinator-owner administration of grants."""

    def __init__(self, grants, role_reader: Callable[[str, str], "str | None"],
                 snapshots_reader: Callable[[], list[dict[str, Any]]], *,
                 coordinator_actor_id: str,
                 launch_readiness: Callable[[str], bool] | None = None) -> None:
        if (not isinstance(coordinator_actor_id, str) or not coordinator_actor_id.strip()
                or coordinator_actor_id != coordinator_actor_id.strip()):
            raise ValueError("Workspace account access needs one configured coordinator identity")
        for name, candidate in (("role reader", role_reader), ("snapshot reader", snapshots_reader)):
            if not callable(candidate):
                raise ValueError(f"Workspace account access needs one injected {name}")
        if launch_readiness is not None and not callable(launch_readiness):
            raise ValueError("Workspace account access needs a callable launch readiness policy")
        for method in ("grant", "revoke", "is_granted", "list_grants"):
            if not callable(getattr(grants, method, None)):
                raise ValueError("Workspace account access needs one granted-account store")
        self._grants, self._roles, self._snapshots = grants, role_reader, snapshots_reader
        self._coordinator = coordinator_actor_id
        self._launch_readiness = launch_readiness

    # -- authorization (role is always read from catalog membership, never a prefix)

    def _role(self, workspace_id: str, actor_id: str) -> str | None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise PermissionDeniedError("A workspace identity is required to read workspace accounts")
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PermissionDeniedError("An actor identity is required to read workspace accounts")
        return self._roles(workspace_id, actor_id)

    def read_role(self, workspace_id: str, actor_id: str) -> str:
        role = self._role(workspace_id, actor_id)
        if role not in READ_ROLES:
            raise PermissionDeniedError("Workspace membership is required to read this workspace")
        return role

    def require_admin(self, workspace_id: str, actor_id: str) -> None:
        if not isinstance(actor_id, str) or actor_id != self._coordinator:
            raise PermissionDeniedError(
                "Account administration is limited to the configured coordinator owner")
        if self._role(workspace_id, actor_id) != "owner":
            raise PermissionDeniedError("Account administration requires ownership of this workspace")

    # -- cached reads (one grant read, one snapshot read, policy only for granted refs)

    def _granted_rows(self, workspace_id: str, *, role: str, with_policy: bool) -> list[AccountSafeSnapshot]:
        grants = self._grants.list_grants(workspace_id)
        cached = self._snapshots()
        by_ref = {row.get("account_ref"): row for row in cached
                  if isinstance(row, dict) and row.get("provider") == "kaggle"}
        return [self._project(item["account_ref"], by_ref.get(item["account_ref"]),
                              role=role, with_policy=with_policy) for item in grants]

    def _snapshot_for(self, account_ref: str) -> dict[str, Any] | None:
        for row in self._snapshots():
            if (isinstance(row, dict) and row.get("account_ref") == account_ref
                    and row.get("provider") == "kaggle"):
                return row
        return None

    def _project(self, account_ref: str, cached: dict[str, Any] | None, *,
                 role: str, with_policy: bool) -> AccountSafeSnapshot:
        if cached is None:
            return AccountSafeSnapshot(
                account_ref=account_ref, provider="kaggle", state="unavailable",
                identity_verified=False, launch_ready=False,
                unavailable_reason="No cached account snapshot is available for this grant",
                capabilities=())
        verified = cached.get("identity_verified") is True
        stale = cached.get("stale") is True
        username = _safe_username(cached.get("username"))
        ready = False
        reason = None
        if role not in WRITE_ROLES:
            # A viewer row keeps its cached metadata state but never implies an ability to submit.
            reason = "Viewer access is read-only"
        elif not verified:
            reason = "Account identity is not verified in the cached snapshot"
        elif stale:
            reason = "The cached account snapshot is stale; a coordinator refresh is required"
        elif username is None:
            reason = "The cached account identity has no canonical username"
        elif not with_policy:
            reason = "Launch readiness is evaluated on the workspace account read"
        elif self._launch_readiness is None:
            # Fail closed: without local readiness evidence nothing is advertised.
            reason = "Local launch readiness is not configured for this account"
        elif not bool(self._launch_readiness(account_ref)):
            reason = "Local launch policy is not ready for this account"
        else:
            ready = True
        return AccountSafeSnapshot(
            account_ref=account_ref, provider="kaggle",
            state="unavailable" if not verified else "stale" if stale else "ready",
            identity_verified=verified, launch_ready=ready,
            alias=_safe_text(cached.get("alias")), username=username,
            observed_at=_safe_text(cached.get("observed_at") or cached.get("quota_observed_at")
                                   or cached.get("sessions_observed_at")),
            stale=stale, quota_stale=cached.get("quota_stale") is True,
            sessions_stale=cached.get("sessions_stale") is True,
            quota=_safe_quota(cached.get("quota")),
            active_sessions=_safe_active_sessions(cached),
            unavailable_reason=reason, capabilities=("launch.kaggle",) if ready else ())

    # -- server capabilities are authorization, never per-account readiness

    def _capabilities(self, role: str, actor_id: str, *, has_grants: bool) -> dict[str, bool]:
        is_coordinator = actor_id == self._coordinator
        is_writer = role in WRITE_ROLES
        is_workspace_owner = role == "owner"
        return {
            "can_admin_accounts": bool(is_coordinator and is_workspace_owner),
            "can_admin_integrations": bool(is_coordinator and is_workspace_owner),
            "can_run_local": bool(is_coordinator and is_writer),
            "can_use_local_agent": bool(is_coordinator and is_writer),
            "can_create_workspace": is_coordinator,
            "can_launch_kaggle": bool(is_writer and (is_coordinator or has_grants)),
            "can_edit_workload": bool(is_coordinator and is_writer),
            "can_cancel_own_run": is_writer,
        }

    def capabilities(self, workspace_id: str, actor_id: str) -> dict[str, bool]:
        role = self.read_role(workspace_id, actor_id)
        return self._capabilities(role, actor_id, has_grants=bool(self._grants.list_grants(workspace_id)))

    def workspace_accounts(self, workspace_id: str, actor_id: str) -> dict[str, Any]:
        role = self.read_role(workspace_id, actor_id)
        rows = self._granted_rows(workspace_id, role=role, with_policy=True)
        return {"workspace_id": workspace_id, "role": role,
                "accounts": [row.as_dict() for row in rows],
                "capabilities": self._capabilities(role, actor_id, has_grants=bool(rows))}

    # -- administration (never discovers, never reads credentials, never calls upstream,
    #    and never consults the provider launch policy)

    def grant(self, workspace_id: str, actor_id: str, account_ref: str) -> dict[str, Any]:
        self.require_admin(workspace_id, actor_id)
        try:
            cached = self._snapshot_for(account_ref)
        except ValueError as exc:                     # non-canonical reference: refuse, never echo
            raise NotFoundError("No cached Kaggle account matches that reference") from exc
        if cached is None:
            raise NotFoundError("No cached Kaggle account matches that reference")
        return self._grant_view(workspace_id, self._grants.grant(workspace_id, account_ref, actor_id), cached)

    def revoke(self, workspace_id: str, actor_id: str, account_ref: str) -> dict[str, Any]:
        self.require_admin(workspace_id, actor_id)
        try:
            record = self._grants.revoke(workspace_id, account_ref, actor_id)
        except ValueError as exc:
            raise NotFoundError("No workspace grant matches that reference") from exc
        return self._grant_view(workspace_id, record, self._snapshot_for(record.get("account_ref")))

    def _grant_view(self, workspace_id: str, record: dict[str, Any],
                    cached: dict[str, Any] | None) -> dict[str, Any]:
        """Latest durable grant metadata from the store, not claim or audit history."""
        account_ref = record.get("account_ref")
        return {"workspace_id": workspace_id, "account_ref": account_ref,
                "state": record.get("state"), "granted_by": _safe_text(record.get("granted_by")),
                "granted_at": _safe_text(record.get("granted_at")),
                "revoked_by": _safe_text(record.get("revoked_by")),
                "revoked_at": _safe_text(record.get("revoked_at")),
                "account": self._project(account_ref, cached, role="owner", with_policy=False).as_dict()}
