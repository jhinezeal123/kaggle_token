"""Persist single-use OAuth/PKCE flows across API process restarts."""
from alembic import op

revision = "0002_oauth"
down_revision = "0001_catalog"


def upgrade():
    op.execute("""
      CREATE TABLE oauth_flows (
        state_hash VARCHAR(64) PRIMARY KEY, verifier TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL
      );
    """)


def downgrade():
    op.drop_table("oauth_flows")
