"""Narrow storage contract for workspace-to-account grant permission state.

The store records only the latest permission state for one canonical account
reference inside one workspace. It holds no credential, budget, notebook or
provider reference, and it makes no user authorization decision: deciding who
may grant or revoke is composed by the caller from the configured machine owner
and the target workspace role, never by a method on this port.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class WorkspaceAccountGrants(Protocol):
    """Explicit, idempotent grant/revoke plus two read paths.

    `grant`, `revoke` and `is_granted` take no role or permission argument on
    purpose: membership is checked by the API before the store is consulted.
    """

    def grant(self, workspace_id: str, account_ref: str, actor_id: str) -> dict[str, Any]: ...

    def revoke(self, workspace_id: str, account_ref: str, actor_id: str) -> dict[str, Any]: ...

    def is_granted(self, workspace_id: str, account_ref: str) -> bool: ...

    def list_grants(self, workspace_id: str) -> list[dict[str, Any]]: ...
