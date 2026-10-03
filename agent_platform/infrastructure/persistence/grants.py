"""SQLite storage for workspace-to-account grant permission state.

Only the latest permission state per (workspace, canonical account reference)
is retained: a regrant after revocation overwrites the previous grant/revoke
metadata, so this table is a permission record, not an append-only audit log.
The adapter persists and reads facts; it never authorizes a user, and no method
here takes a role. Credentials, budgets, notebook or run references and raw
provider errors are never stored.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

from agent_platform.ports.errors import ConflictError, NotFoundError
from .session import connect, transaction

# Same canonical shape as the registered account keys in accounts.json and the
# account_snapshots rows: no wildcard, no separator, no absolute path, no
# whitespace and no leading dot. Validation stays in Python, like the catalog's
# existing account-reference check, so the rejecting message is never the row.
_ACCOUNT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
# The whole-actor bound covers a 320-character login plus a 9-character service
# prefix without guessing any current profile length, so it stays deliberately
# loose at 512 whole characters; the adapter never reads application settings.
_MAX_ACTOR_CHARS = 512
_COLUMNS = "workspace_id,account_ref,state,granted_by,granted_at,revoked_by,revoked_at"


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def _canonical(account_ref: object) -> str:
    if not isinstance(account_ref, str) or not _ACCOUNT_REF.fullmatch(account_ref):
        # Static message: a rejected reference is never echoed back.
        raise ValueError("An account grant needs one canonical registered account reference")
    return account_ref


def _actor(actor_id: object) -> str:
    if not isinstance(actor_id, str):
        raise ValueError("An account grant needs one non-empty actor identity")
    # Control characters are refused before any whitespace handling, so NUL, DEL,
    # CR/LF, tab or escape can never be stored or trimmed away unnoticed.
    if any(character < " " or character == "\x7f" for character in actor_id):
        raise ValueError("An account grant needs one non-empty actor identity")
    if not actor_id.strip() or actor_id != actor_id.strip() or len(actor_id) > _MAX_ACTOR_CHARS:
        raise ValueError("An account grant needs one non-empty actor identity")
    return actor_id


def _workspace(workspace_id: object) -> str:
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("An account grant needs one workspace identity")
    return workspace_id


class WorkspaceAccountGrantStore:
    """Short-transaction store over an explicit catalog file; no discovery."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path).expanduser().resolve()
        self.busy_timeout_ms = busy_timeout_ms

    def _connect(self):
        # The catalog must already exist as a regular file: this store never
        # creates the database, its parent directories or a future schema, and
        # it reads no configuration or credentials. Catalog.initialize stays the
        # only creator and migrator.
        if not self.path.exists() or not self.path.is_file():
            raise ConflictError(
                "The catalog database is missing or not a regular file; start the application once"
                " to initialize it"
            )
        return connect(self.path, busy_timeout_ms=self.busy_timeout_ms)

    @staticmethod
    def _project(row: sqlite3.Row) -> dict:
        return {"workspace_id": row["workspace_id"], "account_ref": row["account_ref"],
                "state": row["state"], "granted_by": row["granted_by"],
                "granted_at": row["granted_at"], "revoked_by": row["revoked_by"],
                "revoked_at": row["revoked_at"]}

    @staticmethod
    def _row(connection, workspace_id: str, account_ref: str):
        return connection.execute(
            f"SELECT {_COLUMNS} FROM workspace_account_grants WHERE workspace_id=? AND account_ref=?",
            (workspace_id, account_ref),
        ).fetchone()

    def grant(self, workspace_id: str, account_ref: str, actor_id: str) -> dict:
        workspace, reference, actor = _workspace(workspace_id), _canonical(account_ref), _actor(actor_id)
        now = _stamp(datetime.now(timezone.utc))
        with closing(self._connect()) as connection:
            with transaction(connection):
                row = self._row(connection, workspace, reference)
                if row is None:
                    # Authoritative existence check inside the write transaction;
                    # the foreign key below stays as the storage backstop.
                    if not connection.execute("SELECT 1 FROM workspaces WHERE id=?", (workspace,)).fetchone():
                        raise NotFoundError("The workspace for this account grant does not exist")
                    connection.execute(
                        "INSERT INTO workspace_account_grants"
                        f"({_COLUMNS}) VALUES(?,?,'granted',?,?,NULL,NULL)",
                        (workspace, reference, actor, now),
                    )
                elif row["state"] == "granted":
                    # Idempotent replay: the original grant actor and time stay.
                    return self._project(row)
                else:
                    connection.execute(
                        "UPDATE workspace_account_grants SET state='granted',granted_by=?,granted_at=?,"
                        "revoked_by=NULL,revoked_at=NULL WHERE workspace_id=? AND account_ref=?",
                        (actor, now, workspace, reference),
                    )
                return self._project(self._row(connection, workspace, reference))

    def revoke(self, workspace_id: str, account_ref: str, actor_id: str) -> dict:
        workspace, reference, actor = _workspace(workspace_id), _canonical(account_ref), _actor(actor_id)
        now = _stamp(datetime.now(timezone.utc))
        with closing(self._connect()) as connection, transaction(connection):
            row = self._row(connection, workspace, reference)
            if row is None:
                raise NotFoundError("No account grant is recorded for this workspace and account")
            if row["state"] == "revoked":
                # Idempotent replay: the original revocation actor and time stay.
                return self._project(row)
            connection.execute(
                "UPDATE workspace_account_grants SET state='revoked',revoked_by=?,revoked_at=?"
                " WHERE workspace_id=? AND account_ref=?",
                (actor, now, workspace, reference),
            )
            return self._project(self._row(connection, workspace, reference))

    def is_granted(self, workspace_id: str, account_ref: str) -> bool:
        workspace, reference = _workspace(workspace_id), _canonical(account_ref)
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM workspace_account_grants WHERE workspace_id=? AND account_ref=? AND state='granted'",
                (workspace, reference),
            ).fetchone()
        return row is not None

    def list_grants(self, workspace_id: str) -> list[dict]:
        """Current authorizations only; revoked rows stay stored but are not listed."""
        workspace = _workspace(workspace_id)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"SELECT {_COLUMNS} FROM workspace_account_grants WHERE workspace_id=? AND state='granted'"
                " ORDER BY account_ref",
                (workspace,),
            ).fetchall()
        return [self._project(row) for row in rows]
