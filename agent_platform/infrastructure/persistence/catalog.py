"""SQLite catalog and validated routing to one physical DB per workspace."""

from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3

from agent_platform.domain.entities import Workspace, utcnow
from agent_platform.ports.errors import ConflictError, NotFoundError, PermissionDeniedError
from .schema import CATALOG_VERSION, WORKSPACE_VERSION, migrate_catalog, migrate_workspace
from .session import connect, transaction

_WORKSPACE_ID = re.compile(r"ws_[0-9a-f]{32}\Z")


def _stamp(value):
    return value.isoformat(timespec="microseconds")


class Catalog:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000):
        self.path = Path(path).expanduser().resolve()
        self.data_dir = self.path.parent
        self.workspace_dir = self.data_dir / "workspaces"
        self.busy_timeout_ms = busy_timeout_ms

    def _connect(self):
        return connect(self.path, busy_timeout_ms=self.busy_timeout_ms)

    def initialize(self):
        with closing(self._connect()) as connection:
            migrate_catalog(connection)
        with closing(self._connect()) as connection:
            known = connection.execute(
                "SELECT id,provisioning_state,schema_version FROM workspaces ORDER BY created_at, id"
            ).fetchall()
        for row in known:
            try:
                if (row["schema_version"] is not None
                        and row["provisioning_state"] in {"READY", "FAILED"}
                        and not self._generated_path(row["id"]).is_file()):
                    # Never turn a lost READY database into an empty replacement.
                    with closing(self._connect()) as connection, transaction(connection):
                        connection.execute(
                            "UPDATE workspaces SET provisioning_state='FAILED' WHERE id=? AND provisioning_state='READY'",
                            (row["id"],),
                        )
                    continue
                self.provision(row["id"])
            except (OSError, sqlite3.Error, RuntimeError):
                # Leave this workspace visibly unavailable; other workspaces remain usable.
                continue

    def ping(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("SELECT 1").fetchone()

    @staticmethod
    def _workspace(row):
        return Workspace(
            id=row["id"], name=row["name"], slug=row["slug"], created_by=row["created_by"],
            description=row["description"], created_at=datetime.fromisoformat(row["created_at"]),
            archived=bool(row["archived"]), metadata=json.loads(row["metadata"]),
        )

    def get(self, workspace_id):
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
        return self._workspace(row) if row else None

    def list(self):
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT * FROM workspaces ORDER BY created_at, id").fetchall()
        return [self._workspace(row) for row in rows]

    def ready_workspace_ids(self):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id FROM workspaces WHERE provisioning_state='READY' ORDER BY created_at, id"
            ).fetchall()
        return [row["id"] for row in rows]

    def visible_workspaces(self, actor_id):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT w.* FROM workspaces AS w JOIN workspace_members AS m ON m.workspace_id=w.id
                   WHERE m.user_id=? ORDER BY w.created_at, w.id""", (actor_id,),
            ).fetchall()
        return [self._workspace(row) for row in rows]

    def ensure_user(self, user_id, display_name):
        with closing(self._connect()) as connection:
            with transaction(connection):
                connection.execute(
                    """INSERT INTO users(id,display_name,created_at) VALUES(?,?,?)
                       ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name""",
                    (user_id, display_name, _stamp(utcnow())),
                )

    def save(self, workspace: Workspace):
        if not _WORKSPACE_ID.fullmatch(workspace.id):
            raise ValueError("Workspace IDs must be server-generated UUID identifiers")
        self.ensure_user(workspace.created_by, workspace.created_by)
        database_name = f"workspaces/{workspace.id}.sqlite3"
        try:
            with closing(self._connect()) as connection:
                with transaction(connection):
                    connection.execute(
                        """INSERT INTO workspaces
                           (id,slug,name,created_by,description,created_at,archived,metadata,database_name,
                            provisioning_state,schema_version)
                           VALUES(?,?,?,?,?,?,?,?,?,'CREATING',NULL)""",
                        (workspace.id, workspace.slug, workspace.name, workspace.created_by, workspace.description,
                         _stamp(workspace.created_at), int(workspace.archived),
                         json.dumps(workspace.metadata, sort_keys=True, allow_nan=False), database_name),
                    )
                    connection.execute(
                        "INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,'owner')",
                        (workspace.id, workspace.created_by),
                    )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Workspace slug or ID already exists") from exc
        self.provision(workspace.id)
        return workspace

    def _record(self, workspace_id):
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
            raise NotFoundError("workspace not found")
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        if row is None:
            raise NotFoundError("workspace not found")
        expected = f"workspaces/{workspace_id}.sqlite3"
        if row["database_name"] != expected:
            raise ValueError("Invalid generated workspace database path")
        return row

    def _generated_path(self, workspace_id):
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
            raise NotFoundError("workspace not found")
        workspace_root = self.workspace_dir.resolve()
        path = (workspace_root / f"{workspace_id}.sqlite3").resolve()
        if path.parent != workspace_root:
            raise ValueError("Workspace database path escapes the configured data directory")
        return path

    def provision(self, workspace_id):
        record = self._record(workspace_id)
        path = self._generated_path(workspace_id)
        if record["schema_version"] is not None and not path.is_file():
            raise ConflictError("Previously initialized workspace database is missing; restore it before recovery")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(connect(path, busy_timeout_ms=self.busy_timeout_ms)) as connection:
                migrate_workspace(connection)
            with closing(self._connect()) as connection:
                with transaction(connection):
                    connection.execute(
                        "UPDATE workspaces SET provisioning_state='READY', schema_version=? WHERE id=?",
                        (WORKSPACE_VERSION, workspace_id),
                    )
        except BaseException:
            with closing(self._connect()) as connection:
                with transaction(connection):
                    connection.execute(
                        "UPDATE workspaces SET provisioning_state='FAILED' WHERE id=?", (workspace_id,)
                    )
            raise

    def workspace_path(self, workspace_id) -> Path:
        record = self._record(workspace_id)
        if record["provisioning_state"] != "READY":
            raise ConflictError("Workspace database needs provisioning/recovery")
        path = self._generated_path(workspace_id)
        if not path.is_file():
            raise ConflictError("Workspace database is missing; run workspace recovery")
        return path

    def role(self, workspace_id, actor_id):
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",
                (workspace_id, actor_id),
            ).fetchone()
        return row["role"] if row else None

    def authorize(self, workspace_id, actor_id, *, write=False, owner=False):
        role = self.role(workspace_id, actor_id)
        if not role:
            raise NotFoundError("workspace not found")
        if (write and role == "viewer") or (owner and role != "owner"):
            raise PermissionDeniedError("Workspace role does not permit this action")
        return role

    def grant(self, workspace_id, actor_id, user_id, role):
        self.authorize(workspace_id, actor_id, owner=True)
        if role not in {"member", "viewer"}:
            raise ValueError("Grant role must be member or viewer; ownership is not transferred here")
        try:
            with closing(self._connect()) as connection:
                with transaction(connection):
                    if not connection.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
                        raise NotFoundError("Member must sign in before being granted workspace access")
                    current = connection.execute(
                        "SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",
                        (workspace_id, user_id),
                    ).fetchone()
                    if current and current["role"] == "owner":
                        raise ConflictError("Cannot overwrite the workspace owner")
                    connection.execute(
                        """INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)
                           ON CONFLICT(workspace_id,user_id) DO UPDATE SET role=excluded.role""",
                        (workspace_id, user_id, role),
                    )
        except sqlite3.IntegrityError as exc:
            raise NotFoundError("workspace not found") from exc

    def create_session(self, user_id):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with closing(self._connect()) as connection:
            with transaction(connection):
                now = utcnow()
                connection.execute("DELETE FROM sessions WHERE expires_at<=?", (_stamp(now),))
                connection.execute(
                    "INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES(?,?,?,?)",
                    (hashlib.sha256(token.encode()).hexdigest(), user_id, csrf, _stamp(now + timedelta(hours=12))),
                )
        return token

    def create_oauth_flow(self, state, verifier):
        with closing(self._connect()) as connection:
            with transaction(connection):
                now = utcnow()
                connection.execute("DELETE FROM oauth_flows WHERE expires_at<=?", (_stamp(now),))
                connection.execute(
                    "INSERT INTO oauth_flows(state_hash,verifier,expires_at) VALUES(?,?,?)",
                    (hashlib.sha256(state.encode()).hexdigest(), verifier, _stamp(now + timedelta(minutes=10))),
                )

    def consume_oauth_flow(self, state):
        key = hashlib.sha256(state.encode()).hexdigest()
        with closing(self._connect()) as connection:
            with transaction(connection):
                row = connection.execute(
                    "SELECT verifier FROM oauth_flows WHERE state_hash=? AND expires_at>?",
                    (key, _stamp(utcnow())),
                ).fetchone()
                if row:
                    connection.execute("DELETE FROM oauth_flows WHERE state_hash=?", (key,))
        return row["verifier"] if row else None

    def session(self, token):
        if not token:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE token_hash=? AND expires_at>?",
                (hashlib.sha256(token.encode()).hexdigest(), _stamp(utcnow())),
            ).fetchone()
        return dict(row) if row else None

    def revoke_session(self, token):
        with closing(self._connect()) as connection:
            with transaction(connection):
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash=?",
                    (hashlib.sha256(token.encode()).hexdigest(),),
                )
