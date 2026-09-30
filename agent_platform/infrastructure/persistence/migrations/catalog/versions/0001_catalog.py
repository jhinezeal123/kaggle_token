"""Immutable initial catalog schema."""
from alembic import op

revision = "0001_catalog"
down_revision = None


def upgrade():
    op.execute("""
      CREATE TABLE workspaces (
        id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        created_by TEXT NOT NULL, description TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL,
        archived BOOLEAN NOT NULL, metadata JSONB NOT NULL,
        database_name TEXT NOT NULL UNIQUE,
        provisioning_state TEXT NOT NULL CHECK (provisioning_state IN ('CREATING','READY','FAILED')),
        schema_version TEXT
      );
      CREATE TABLE users (id TEXT PRIMARY KEY, display_name TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL);
      CREATE TABLE workspace_members (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id), user_id TEXT NOT NULL REFERENCES users(id),
        role TEXT NOT NULL CHECK (role IN ('owner','member','viewer')),
        PRIMARY KEY (workspace_id, user_id)
      );
      CREATE TABLE sessions (
        token_hash VARCHAR(64) PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
        csrf_token TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL
      );
    """)


def downgrade():
    raise RuntimeError("Catalog downgrade requires a backup and explicit operator procedure")
