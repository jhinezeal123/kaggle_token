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
