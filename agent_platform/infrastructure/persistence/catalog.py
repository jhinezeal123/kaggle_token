from datetime import timedelta
import hashlib
import re
import secrets

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from agent_platform.domain.entities import Workspace, utcnow
from agent_platform.ports.errors import ConflictError, NotFoundError, PermissionDeniedError
from . import schema
from .session import engine_for, migrate


class Catalog:
    def __init__(self, url):
        self.url = make_url(url)
        if self.url.drivername != "postgresql+psycopg":
            raise ValueError("Durable runtime requires a postgresql+psycopg URL")
        self.engine = engine_for(self.url)

    def initialize(self):
        migrate(self.engine, "catalog")

    @staticmethod
    def _workspace(row):
        return Workspace(**{k: row[k] for k in (
            "id", "name", "slug", "created_by", "description", "created_at", "archived", "metadata",
        )})

    def get(self, workspace_id):
        with self.engine.connect() as conn:
            row = conn.execute(select(schema.workspaces).where(schema.workspaces.c.id == workspace_id)).mappings().first()
        return self._workspace(row) if row else None

    def list(self):
        with self.engine.connect() as conn:
            return [self._workspace(row) for row in conn.execute(
                select(schema.workspaces).order_by(schema.workspaces.c.created_at)
            ).mappings()]

    def visible_workspaces(self, actor_id):
        with self.engine.connect() as conn:
            return [self._workspace(row) for row in conn.execute(
                select(schema.workspaces).join(schema.members).where(
                    schema.members.c.user_id == actor_id
                ).order_by(schema.workspaces.c.created_at)
            ).mappings()]

    def ensure_user(self, user_id, display_name):
        with self.engine.begin() as conn:
            conn.execute(insert(schema.users).values(
                id=user_id, display_name=display_name, created_at=utcnow()
            ).on_conflict_do_update(index_elements=[schema.users.c.id], set_={"display_name": display_name}))

    def save(self, workspace: Workspace):
        """Reserve catalog identity before provisioning a physical database."""
        if not re.fullmatch(r"ws_[0-9a-f]{32}", workspace.id):
            raise ValueError("Workspace IDs must be server-generated UUID identifiers")
        self.ensure_user(workspace.created_by, workspace.created_by)
        try:
            with self.engine.begin() as conn:
                conn.execute(insert(schema.workspaces).values(
                    id=workspace.id, name=workspace.name, slug=workspace.slug,
                    created_by=workspace.created_by, description=workspace.description,
                    created_at=workspace.created_at, archived=workspace.archived, metadata=workspace.metadata,
                    database_name="ailab_" + workspace.id, provisioning_state="CREATING", schema_version=None,
                ))
                conn.execute(insert(schema.members).values(
                    workspace_id=workspace.id, user_id=workspace.created_by, role="owner"
                ))
        except IntegrityError as exc:
            raise ConflictError("Workspace slug or ID already exists") from exc
        self.provision(workspace.id)
        return workspace

    def _database_record(self, workspace_id):
        with self.engine.connect() as conn:
            row = conn.execute(select(schema.workspaces).where(schema.workspaces.c.id == workspace_id)).mappings().first()
        if not row:
            raise NotFoundError("workspace not found")
        name = row["database_name"]
        if not re.fullmatch(r"ailab_ws_[0-9a-f]{32}", name):
            raise ValueError("Invalid provisioned database identifier")
        return row

    def provision(self, workspace_id):
        row = self._database_record(workspace_id)
        name = row["database_name"]
        if row["provisioning_state"] == "READY":
            return
        try:
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                # Serialize CREATE DATABASE across API processes; workspace migrations have their own DB lock.
                conn.exec_driver_sql("SELECT pg_advisory_lock(416174)")
                try:
                    exists = conn.exec_driver_sql("SELECT datname FROM pg_database WHERE datname = %s", (name,)).first()
                    if not exists:
                        conn.exec_driver_sql(f'CREATE DATABASE "{name}"')  # validated server-generated identifier
                finally:
                    conn.exec_driver_sql("SELECT pg_advisory_unlock(416174)")
            engine = engine_for(self.url.set(database=name))
            try:
                migrate(engine, "workspace")
            finally:
                engine.dispose()
            with self.engine.begin() as conn:
                conn.execute(update(schema.workspaces).where(schema.workspaces.c.id == workspace_id).values(
                    provisioning_state="READY", schema_version="0001_workspace",
                ))
        except Exception:
            with self.engine.begin() as conn:
                conn.execute(update(schema.workspaces).where(schema.workspaces.c.id == workspace_id).values(
                    provisioning_state="FAILED"
                ))
            raise

    def workspace_url(self, workspace_id):
        row = self._database_record(workspace_id)
        if row["provisioning_state"] != "READY":
            raise ConflictError("Workspace database needs provisioning/recovery")
        return self.url.set(database=row["database_name"])

    def role(self, workspace_id, actor_id):
        with self.engine.connect() as conn:
            return conn.execute(select(schema.members.c.role).where(
                schema.members.c.workspace_id == workspace_id, schema.members.c.user_id == actor_id,
            )).scalar_one_or_none()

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
        with self.engine.begin() as conn:
            if not conn.execute(select(schema.users.c.id).where(schema.users.c.id == user_id)).first():
                raise NotFoundError("Member must sign in before being granted workspace access")
            if self.role(workspace_id, user_id) == "owner":
                raise ConflictError("Cannot overwrite the workspace owner")
            conn.execute(insert(schema.members).values(
                workspace_id=workspace_id, user_id=user_id, role=role,
            ).on_conflict_do_update(
                index_elements=[schema.members.c.workspace_id, schema.members.c.user_id], set_={"role": role},
            ))

    def create_session(self, user_id):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.engine.begin() as conn:
            conn.execute(schema.sessions.delete().where(schema.sessions.c.expires_at <= utcnow()))
            conn.execute(insert(schema.sessions).values(
                token_hash=hashlib.sha256(token.encode()).hexdigest(), user_id=user_id,
                csrf_token=csrf, expires_at=utcnow() + timedelta(hours=12),
            ))
        return token

    def create_oauth_flow(self, state, verifier):
        with self.engine.begin() as conn:
            conn.execute(schema.oauth_flows.delete().where(schema.oauth_flows.c.expires_at <= utcnow()))
            conn.execute(insert(schema.oauth_flows).values(
                state_hash=hashlib.sha256(state.encode()).hexdigest(), verifier=verifier,
                expires_at=utcnow() + timedelta(minutes=10),
            ))

    def consume_oauth_flow(self, state):
        with self.engine.begin() as conn:
            return conn.execute(schema.oauth_flows.delete().where(
                schema.oauth_flows.c.state_hash == hashlib.sha256(state.encode()).hexdigest(),
                schema.oauth_flows.c.expires_at > utcnow(),
            ).returning(schema.oauth_flows.c.verifier)).scalar_one_or_none()

    def session(self, token):
        if not token:
            return None
        with self.engine.connect() as conn:
            return conn.execute(select(schema.sessions).where(
                schema.sessions.c.token_hash == hashlib.sha256(token.encode()).hexdigest(),
                schema.sessions.c.expires_at > utcnow(),
            )).mappings().first()

    def revoke_session(self, token):
        with self.engine.begin() as conn:
            conn.execute(schema.sessions.delete().where(
                schema.sessions.c.token_hash == hashlib.sha256(token.encode()).hexdigest()
            ))
