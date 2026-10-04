"""Narrow launch-authorization contract for one workspace command.

The contract carries no storage, transport or vendor knowledge: an adapter
decides whether this actor may start a run in this workspace with this provider
and account reference, and refuses with a permission error otherwise. Callers
pass the persisted run fields they already own.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class LaunchAccess(Protocol):
    def require_launch(self, workspace_id: str, actor_id: str, provider: str,
                       account_ref: str | None = None) -> None:
        """Return None when the launch is authorized, else raise PermissionDeniedError."""
        ...


@runtime_checkable
class OwnerApprovalAccess(Protocol):
    """The narrower question an owner-approved proposal asks again at execution time.

    Launching is open to a workspace owner and to a member with a grant. Approving another
    member's proposal is not: it spends a resource that belongs to the coordinator's owner, so the
    actor who approved must still be the configured coordinator *and* still hold ownership of that
    workspace. A member who could launch something must never ride an owner's recorded approval, and
    a coordinator demoted to member must not keep executing one.
    """

    def require_owner_approval(self, workspace_id: str, actor_id: str) -> None:
        """Return None when this actor is still the coordinator owner here, else raise."""
        ...
