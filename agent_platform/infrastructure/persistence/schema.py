"""SQLAlchemy Core table mappings; DDL lives in versioned Alembic revisions."""
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index,
    Integer, MetaData, String, Table, Text,
)
from sqlalchemy.dialects.postgresql import JSONB

catalog_metadata = MetaData()
workspaces = Table(
    "workspaces", catalog_metadata,
    Column("id", Text, primary_key=True), Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False), Column("created_by", Text, nullable=False),
    Column("description", Text, nullable=False), Column("created_at", DateTime(timezone=True), nullable=False),
    Column("archived", Boolean, nullable=False), Column("metadata", JSONB, nullable=False),
    Column("database_name", Text, nullable=False, unique=True),
    Column("provisioning_state", Text, nullable=False), Column("schema_version", Text),
)
users = Table(
    "users", catalog_metadata, Column("id", Text, primary_key=True),
    Column("display_name", Text, nullable=False), Column("created_at", DateTime(timezone=True), nullable=False),
)
members = Table(
    "workspace_members", catalog_metadata,
    Column("workspace_id", Text, ForeignKey("workspaces.id"), primary_key=True),
    Column("user_id", Text, ForeignKey("users.id"), primary_key=True),
    Column("role", Text, nullable=False), CheckConstraint("role IN ('owner','member','viewer')"),
)
sessions = Table(
    "sessions", catalog_metadata, Column("token_hash", String(64), primary_key=True),
    Column("user_id", Text, ForeignKey("users.id"), nullable=False),
    Column("csrf_token", Text, nullable=False), Column("expires_at", DateTime(timezone=True), nullable=False),
)
oauth_flows = Table(
    "oauth_flows", catalog_metadata, Column("state_hash", String(64), primary_key=True),
    Column("verifier", Text, nullable=False), Column("expires_at", DateTime(timezone=True), nullable=False),
)

workspace_metadata = MetaData()
experiments = Table(
    "experiments", workspace_metadata, Column("id", Text, primary_key=True),
    Column("workspace_id", Text, nullable=False), Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False), Column("version", Integer, nullable=False),
    Column("payload", JSONB, nullable=False),
)
runs = Table(
    "runs", workspace_metadata, Column("id", Text, primary_key=True),
    Column("workspace_id", Text, nullable=False),
    Column("experiment_id", Text, ForeignKey("experiments.id"), nullable=False),
    Column("status", Text, nullable=False), Column("created_at", DateTime(timezone=True), nullable=False),
    Column("version", Integer, nullable=False), Column("request_key", Text, unique=True),
    Column("payload", JSONB, nullable=False),
)
comments = Table(
    "comments", workspace_metadata, Column("id", Text, primary_key=True),
    Column("workspace_id", Text, nullable=False), Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False), Column("payload", JSONB, nullable=False),
)
events = Table(
    "events", workspace_metadata, Column("sequence", BigInteger, primary_key=True, autoincrement=True),
    Column("id", Text, unique=True, nullable=False), Column("workspace_id", Text, nullable=False),
    Column("event_type", Text, nullable=False), Column("aggregate_type", Text, nullable=False),
    Column("aggregate_id", Text, nullable=False), Column("actor_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False), Column("payload", JSONB, nullable=False),
)
jobs = Table(
    "jobs", workspace_metadata, Column("id", Text, primary_key=True),
    Column("kind", Text, nullable=False), Column("payload", JSONB, nullable=False),
    Column("state", Text, nullable=False), Column("attempts", Integer, nullable=False),
    Column("available_at", DateTime(timezone=True), nullable=False), Column("last_error", Text),
    Column("lease_token", Text), Column("leased_until", DateTime(timezone=True)),
    Column("dedup_key", Text, unique=True),
    CheckConstraint("state IN ('pending','running','done','failed')"),
)
Index("runs_state_created", runs.c.status, runs.c.created_at)
Index("experiments_created", experiments.c.created_at)
Index("comments_run_created", comments.c.run_id, comments.c.created_at)
Index("jobs_claim", jobs.c.state, jobs.c.available_at)
