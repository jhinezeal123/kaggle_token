"""Immutable initial workspace schema, independent of live table definitions."""
from alembic import op

revision = "0001_workspace"
down_revision = None


def upgrade():
    op.execute("""
      CREATE TABLE experiments (
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL, version INTEGER NOT NULL, payload JSONB NOT NULL
      );
      CREATE TABLE runs (
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
        experiment_id TEXT NOT NULL REFERENCES experiments(id), status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL, version INTEGER NOT NULL,
        request_key TEXT UNIQUE, payload JSONB NOT NULL
      );
      CREATE INDEX runs_state_created ON runs(status, created_at);
      CREATE INDEX experiments_created ON experiments(created_at);
      CREATE TABLE comments (
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id),
        created_at TIMESTAMPTZ NOT NULL, payload JSONB NOT NULL
      );
      CREATE INDEX comments_run_created ON comments(run_id, created_at);
      CREATE TABLE events (
        sequence BIGSERIAL PRIMARY KEY, id TEXT NOT NULL UNIQUE, workspace_id TEXT NOT NULL,
        event_type TEXT NOT NULL, aggregate_type TEXT NOT NULL, aggregate_id TEXT NOT NULL,
        actor_id TEXT, created_at TIMESTAMPTZ NOT NULL, payload JSONB NOT NULL
      );
      CREATE TABLE jobs (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload JSONB NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending','running','done','failed')),
        attempts INTEGER NOT NULL, available_at TIMESTAMPTZ NOT NULL, last_error TEXT,
        lease_token TEXT, leased_until TIMESTAMPTZ, dedup_key TEXT UNIQUE
      );
      CREATE INDEX jobs_claim ON jobs(state, available_at);
    """)


def downgrade():
    raise RuntimeError("Workspace downgrade requires a backup and explicit operator procedure")
