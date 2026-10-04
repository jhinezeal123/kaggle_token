"""Workspace launch authorization over account grants plus injected membership.

The policy answers exactly one question: may this actor start a run in this
workspace with this provider and account reference? It owns no storage, no SQL,
no HTTP and no vendor code — grants arrive through the narrow
`WorkspaceAccountGrants` port and the actor's workspace role through an injected
reader. It never mutates a grant, so it cannot grant itself anything, and it
never infers the coordinator identity from a workspace role, an actor prefix or
a request body. The requested account reference is passed through untouched: the
policy never rewrites credentials, aliases or references.
"""
from __future__ import annotations

from typing import Callable

from agent_platform.ports.errors import PermissionDeniedError
from agent_platform.ports.grants import WorkspaceAccountGrants

# Providers a workspace member may use, and only with an exact grant for the
# requested account reference in this same workspace.
MEMBER_PROVIDERS = ("kaggle",)
# Providers the configured coordinator may use, still requiring write membership.
COORDINATOR_PROVIDERS = ("kaggle", "local")
# Only these roles may start work; viewers and unknown membership fail closed.
WRITE_ROLES = frozenset({"owner", "member"})

RoleReader = Callable[[str, str], "str | None"]

_NO_WORKSPACE = "A workspace identity is required to authorize a launch"
_NO_ACTOR = "An actor identity is required to authorize a launch"
_UNSUPPORTED_PROVIDER = "This provider is not supported for workspace launches"
_NO_WRITE_ROLE = "Workspace membership does not allow launching runs here"
_COORDINATOR_ONLY = "Only the configured coordinator can launch this provider"
_NO_GRANT = "This workspace has no account grant for the requested account"
_OWNER_APPROVAL = "Only the configured coordinator with current ownership of this workspace may execute an owner-approved proposal"


class LaunchAccessPolicy:
    """Narrow launch gate used by the run command and the submit worker."""

    def __init__(self, grants: WorkspaceAccountGrants, role_reader: RoleReader, *, coordinator_actor_id: str) -> None:
        if (not isinstance(coordinator_actor_id, str) or not coordinator_actor_id.strip()
                or coordinator_actor_id != coordinator_actor_id.strip()):
            raise ValueError("A launch access policy needs one configured coordinator identity")
        if not callable(role_reader):
            raise ValueError("A launch access policy needs one workspace role reader")
        if not callable(getattr(grants, "is_granted", None)):
            raise ValueError("A launch access policy needs one granted-account reader")
        self._grants = grants
        self._role_reader = role_reader
        self._coordinator = coordinator_actor_id

    def require_launch(self, workspace_id: str, actor_id: str, provider: str,
                       account_ref: str | None = None) -> None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise PermissionDeniedError(_NO_WORKSPACE)
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PermissionDeniedError(_NO_ACTOR)
        if not isinstance(provider, str) or provider not in COORDINATOR_PROVIDERS:
            raise PermissionDeniedError(_UNSUPPORTED_PROVIDER)
        if self._role_reader(workspace_id, actor_id) not in WRITE_ROLES:
            raise PermissionDeniedError(_NO_WRITE_ROLE)
        if actor_id == self._coordinator:
            # The configured coordinator still needs write membership above, and
            # the provider policy and allowance remain mandatory elsewhere.
            return
        if provider not in MEMBER_PROVIDERS:
            raise PermissionDeniedError(_COORDINATOR_ONLY)
        if not isinstance(account_ref, str) or not account_ref.strip():
            raise PermissionDeniedError(_NO_GRANT)
        try:
            granted = self._grants.is_granted(workspace_id, account_ref)
        except ValueError as exc:
            # A reference outside the canonical shape can never match a grant;
            # it is refused without being echoed back into the message.
            raise PermissionDeniedError(_NO_GRANT) from exc
        if granted is not True:
            raise PermissionDeniedError(_NO_GRANT)

    def require_owner_approval(self, workspace_id: str, actor_id: str) -> None:
        """The narrower owner question: still the configured coordinator, still an owner here.

        Launching here allows a workspace member with a grant, which is exactly why this cannot reuse
        `require_launch`: an approval made by the machine and workspace owner must not be executable
        by a member after the owner is demoted, and a member must not be able to ride a recorded
        owner approval. Both halves are read from what this policy already holds -- the configured
        coordinator identity and the injected current workspace role reader -- so a revoked or
        reduced membership fails closed with no new storage, table or ACL.
        """
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise PermissionDeniedError(_NO_WORKSPACE)
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PermissionDeniedError(_NO_ACTOR)
        if actor_id != self._coordinator or self._role_reader(workspace_id, actor_id) != "owner":
            raise PermissionDeniedError(_OWNER_APPROVAL)
