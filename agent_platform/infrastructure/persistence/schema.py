"""Small, app-managed SQLite migrations using only Python's sqlite3 module."""

CATALOG_VERSION = 4
WORKSPACE_VERSION = 12

# Catalog schema versions this application can verify or restore: the current
# version plus the immediately previous released one, whose archives stay
# readable because every catalog step is additive. Widening this tuple is a
# deliberate change; unknown, older or newer values remain refused.
SUPPORTED_CATALOG_VERSIONS = (3, 4)
if SUPPORTED_CATALOG_VERSIONS[-1] != CATALOG_VERSION:
    raise RuntimeError("Supported catalog versions must end at the current catalog version")

# Workspace schema versions this application can verify or restore, under the
# same rule: a released workspace archive stays readable because every
# workspace step is additive, and a restore advances only its own staged copy.
# Both previously released versions stay listed, so a v9 or v10 archive is still
# verifiable and restorable instead of being cut off by the new v11 step.
SUPPORTED_WORKSPACE_VERSIONS = (9, 10, 11, 12)
if SUPPORTED_WORKSPACE_VERSIONS[-1] != WORKSPACE_VERSION:
    raise RuntimeError("Supported workspace versions must end at the current workspace version")


def _migrate(connection, steps, target_version: int) -> None:
    if target_version < 0:
        raise ValueError("Migration target must be non-negative")
    if target_version > len(steps):
        raise ValueError("Migration target is newer than this application")
    while True:
        connection.execute("BEGIN IMMEDIATE")
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > len(steps):
                raise RuntimeError(f"Database schema {version} is newer than this app supports")
            if version >= target_version:
                connection.commit()
                return
            for statement in steps[version]:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {version + 1}")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


CATALOG_MIGRATIONS = [
    [
        "CREATE TABLE users (id TEXT PRIMARY KEY, display_name TEXT NOT NULL, created_at TEXT NOT NULL)",
        """CREATE TABLE workspaces (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            created_by TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0,1)),
            metadata TEXT NOT NULL DEFAULT '{}',
            database_name TEXT NOT NULL UNIQUE,
            provisioning_state TEXT NOT NULL CHECK (provisioning_state IN ('CREATING','READY','FAILED')),
            schema_version INTEGER
        )""",
        """CREATE TABLE workspace_members (
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('owner','member','viewer')),
            PRIMARY KEY (workspace_id, user_id)
        )""",
        "CREATE INDEX members_by_user ON workspace_members(user_id, workspace_id)",
    ],
    [
        """CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            csrf_token TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        "CREATE INDEX sessions_expiry ON sessions(expires_at)",
        "CREATE TABLE oauth_flows (state_hash TEXT PRIMARY KEY, verifier TEXT NOT NULL, expires_at TEXT NOT NULL)",
        "CREATE INDEX oauth_expiry ON oauth_flows(expires_at)",
    ],
    [
        """CREATE TABLE account_snapshots (
            account_ref TEXT PRIMARY KEY,
            provider TEXT NOT NULL CHECK(provider='kaggle'),
            state TEXT NOT NULL,
            observed_at TEXT,
            payload TEXT NOT NULL CHECK(json_valid(payload)),
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE account_refresh_jobs (
            id TEXT PRIMARY KEY,
            account_ref TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','running','done','failed')),
            lease_token TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            error TEXT
        )""",
        "CREATE INDEX account_refresh_jobs_claim ON account_refresh_jobs(state,created_at)",
    ],
    [
        # Additive only: creates an empty permission table. No grant is implied
        # by migration, by workspace creation or by workspace membership, and no
        # existing column or row is rewritten.
        """CREATE TABLE workspace_account_grants (
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            account_ref TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('granted','revoked')),
            granted_by TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            revoked_by TEXT,
            revoked_at TEXT,
            PRIMARY KEY (workspace_id, account_ref)
        )""",
    ],
]

WORKSPACE_MIGRATIONS = [
    [
        """CREATE TABLE experiments (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            payload TEXT NOT NULL CHECK (json_valid(payload))
        )""",
        """CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL REFERENCES experiments(id),
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            request_key TEXT UNIQUE,
            payload TEXT NOT NULL CHECK (json_valid(payload))
        )""",
        "CREATE INDEX runs_state_created ON runs(status, created_at)",
        "CREATE INDEX runs_experiment_created ON runs(experiment_id, created_at)",
        """CREATE TABLE comments (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            payload TEXT NOT NULL CHECK (json_valid(payload))
        )""",
        "CREATE INDEX comments_run_created ON comments(run_id, created_at)",
        """CREATE TABLE events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            workspace_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            aggregate_type TEXT NOT NULL,
            aggregate_id TEXT NOT NULL,
            actor_id TEXT,
            created_at TEXT NOT NULL,
            payload TEXT NOT NULL CHECK (json_valid(payload))
        )""",
        "CREATE INDEX events_cursor ON events(workspace_id, sequence)",
        """CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL CHECK (json_valid(payload)),
            state TEXT NOT NULL CHECK (state IN ('pending','running','done','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            available_at TEXT NOT NULL,
            last_error TEXT
        )""",
        "CREATE INDEX jobs_claim ON jobs(state, available_at)",
    ],
    [
        "ALTER TABLE jobs ADD COLUMN lease_token TEXT",
        "ALTER TABLE jobs ADD COLUMN leased_until TEXT",
        "ALTER TABLE jobs ADD COLUMN dedup_key TEXT",
        "CREATE UNIQUE INDEX jobs_dedup ON jobs(dedup_key) WHERE dedup_key IS NOT NULL",
        "CREATE INDEX jobs_lease ON jobs(state, leased_until, available_at)",
    ],
    [
        "CREATE TABLE workspace_config (key TEXT PRIMARY KEY, value TEXT NOT NULL CHECK(json_valid(value)), updated_at TEXT NOT NULL)",
        "CREATE TABLE requests (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)))",
        "CREATE INDEX requests_created ON requests(created_at DESC)",
        "CREATE TABLE request_stages (id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id) ON DELETE CASCADE, stage TEXT NOT NULL, state TEXT NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)))",
        "CREATE INDEX request_stages_request ON request_stages(request_id, updated_at)",
        "CREATE TABLE artifacts (id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, kind TEXT NOT NULL, relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL, metadata TEXT NOT NULL CHECK(json_valid(metadata)))",
        "CREATE INDEX artifacts_run ON artifacts(run_id, created_at)",
        "CREATE TABLE run_logs (run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, sequence INTEGER NOT NULL, created_at TEXT NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(run_id,sequence))",
        "CREATE TABLE run_execution (run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE, state TEXT NOT NULL, handle TEXT NOT NULL CHECK(json_valid(handle)), updated_at TEXT NOT NULL)",
    ],
    [
        "CREATE TABLE run_log_ingestion (run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE, source_generation TEXT NOT NULL, source_cursor TEXT NOT NULL, updated_at TEXT NOT NULL)",
    ],
    [
        """CREATE TABLE run_provider_operations (
            run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            operation TEXT NOT NULL CHECK(operation='cancel'),
            state TEXT NOT NULL CHECK(state IN ('INTENT','ACKNOWLEDGED','UNCONFIRMED','TERMINAL')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(run_id,operation)
        )""",
        "CREATE INDEX run_provider_operations_state ON run_provider_operations(operation,state,updated_at)",
    ],
    [
        "CREATE TABLE run_provider_operations_v6 (run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, operation TEXT NOT NULL CHECK(operation='cancel'), state TEXT NOT NULL CHECK(state IN ('INTENT','ACKNOWLEDGED','UNCONFIRMED','TERMINAL','NOT_SENT','RETRY_READY')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts BETWEEN 1 AND 3), PRIMARY KEY(run_id,operation))",
        "INSERT INTO run_provider_operations_v6(run_id,operation,state,created_at,updated_at,detail) SELECT run_id,operation,state,created_at,updated_at,detail FROM run_provider_operations",
        "DROP INDEX run_provider_operations_state",
        "DROP TABLE run_provider_operations",
        "ALTER TABLE run_provider_operations_v6 RENAME TO run_provider_operations",
        "CREATE INDEX run_provider_operations_state ON run_provider_operations(operation,state,updated_at)",
    ],
    [
        "ALTER TABLE requests ADD COLUMN idempotency_key TEXT",
        "CREATE UNIQUE INDEX requests_idempotency ON requests(workspace_id,idempotency_key) WHERE idempotency_key IS NOT NULL",
    ],
    [
        """CREATE TABLE tracking_bindings (
            local_run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            entity TEXT NOT NULL,
            project TEXT NOT NULL,
            remote_run_id TEXT NOT NULL,
            bound_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(entity,project,remote_run_id)
        )""",
        """CREATE TABLE tracking_sync_state (
            local_run_id TEXT PRIMARY KEY REFERENCES tracking_bindings(local_run_id) ON DELETE CASCADE,
            status TEXT NOT NULL CHECK(status IN ('IDLE','QUEUED','RUNNING','READY','ERROR')),
            active_job_id TEXT,
            history_traversed_end INTEGER NOT NULL DEFAULT 0 CHECK(history_traversed_end >= 0),
            history_complete INTEGER NOT NULL DEFAULT 0 CHECK(history_complete IN (0,1)),
            artifact_cursor TEXT,
            artifact_has_more INTEGER NOT NULL DEFAULT 1 CHECK(artifact_has_more IN (0,1)),
            last_attempt_at TEXT,
            last_success_at TEXT,
            error_category TEXT
        )""",
        """CREATE TABLE tracking_metrics (
            local_run_id TEXT NOT NULL REFERENCES tracking_bindings(local_run_id) ON DELETE CASCADE,
            source TEXT NOT NULL CHECK(source IN ('summary','history')),
            metric_key TEXT NOT NULL,
            step INTEGER NOT NULL,
            value REAL NOT NULL CHECK(value=value AND abs(value)<1.0e308),
            PRIMARY KEY(local_run_id,source,metric_key,step)
        )""",
        """CREATE TABLE tracking_artifacts (
            local_run_id TEXT NOT NULL REFERENCES tracking_bindings(local_run_id) ON DELETE CASCADE,
            remote_artifact_id TEXT NOT NULL,
            artifact_type TEXT,
            name TEXT,
            version TEXT,
            state TEXT,
            size_bytes INTEGER CHECK(size_bytes IS NULL OR size_bytes>=0),
            digest TEXT,
            created_at TEXT,
            PRIMARY KEY(local_run_id,remote_artifact_id)
        )""",
        "CREATE INDEX tracking_metrics_by_run ON tracking_metrics(local_run_id,source,step,metric_key)",
        "CREATE INDEX tracking_artifacts_by_run ON tracking_artifacts(local_run_id,created_at)",
        "CREATE UNIQUE INDEX tracking_refresh_active ON jobs(json_extract(payload,'$.local_run_id')) WHERE kind='tracking.refresh' AND state IN ('pending','running')",
    ],
    [
        """CREATE TABLE notion_mirror (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
            binding_version INTEGER NOT NULL DEFAULT 0 CHECK(binding_version>=0),
            parent_page_id TEXT,
            collection_marker TEXT,
            collection_state TEXT NOT NULL DEFAULT 'DISABLED'
                CHECK(collection_state IN ('DISABLED','CONFIGURED','QUEUED','CREATE_INTENT','READY','WAITING_USER','ERROR')),
            database_id TEXT,
            data_source_id TEXT,
            database_url TEXT,
            collection_job_id TEXT,
            collection_create_attempted INTEGER NOT NULL DEFAULT 0 CHECK(collection_create_attempted IN (0,1)),
            sync_state TEXT NOT NULL DEFAULT 'IDLE'
                CHECK(sync_state IN ('IDLE','QUEUED','RUNNING','READY','ERROR')),
            sync_requested_version INTEGER NOT NULL DEFAULT 0 CHECK(sync_requested_version>=0),
            sync_processing_version INTEGER,
            sync_acknowledged_version INTEGER NOT NULL DEFAULT 0 CHECK(sync_acknowledged_version>=0),
            sync_job_id TEXT,
            sync_cursor_created_at TEXT,
            sync_cursor_run_id TEXT,
            last_sync_at TEXT,
            error_category TEXT,
            required_action TEXT
        )""",
        """CREATE TABLE notion_run_mirrors (
            binding_version INTEGER NOT NULL CHECK(binding_version>=1),
            local_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            remote_page_id TEXT,
            create_marker TEXT NOT NULL,
            create_state TEXT NOT NULL CHECK(create_state IN ('PREPARED','CREATE_INTENT','UNCERTAIN','ACK')),
            desired_version INTEGER NOT NULL CHECK(desired_version>=1),
            desired_hash TEXT NOT NULL,
            desired_snapshot TEXT NOT NULL CHECK(json_valid(desired_snapshot)),
            acknowledged_version INTEGER,
            acknowledged_hash TEXT,
            state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','SYNCED','WAITING_USER','ERROR')),
            error_category TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(binding_version,local_run_id),
            UNIQUE(binding_version,create_marker),
            UNIQUE(binding_version,remote_page_id)
        )""",
        "CREATE INDEX notion_run_mirrors_state ON notion_run_mirrors(binding_version,state,updated_at)",
    ],
    [
        # Additive only: creates one empty per-run Notion log-mirror table. No
        # existing row, column or index is rewritten, no sync is implied by the
        # migration, and the local run_logs rows stay the raw source of truth.
        # `job_id` is the durable job that owns the current attempt for this run
        # (same idea as notion_mirror.sync_job_id) and `recovery_reason` records
        # the bounded reason an owner used to clear one ambiguous append.
        """CREATE TABLE notion_log_syncs (
            binding_version INTEGER NOT NULL CHECK(binding_version>=1),
            local_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            remote_page_id TEXT,
            toggle_block_id TEXT,
            toggle_marker TEXT NOT NULL,
            toggle_phase TEXT NOT NULL
                CHECK(toggle_phase IN ('PREPARED','SEND_INTENT','UNCERTAIN','READY','WAITING_USER','ERROR')),
            acknowledged_through INTEGER NOT NULL DEFAULT 0 CHECK(acknowledged_through>=0),
            pending_first_sequence INTEGER,
            pending_last_sequence INTEGER,
            pending_sha256 TEXT,
            pending_marker TEXT,
            pending_payload TEXT CHECK(pending_payload IS NULL OR json_valid(pending_payload)),
            pending_phase TEXT
                CHECK(pending_phase IS NULL OR pending_phase IN ('PREPARED','SEND_INTENT','UNCERTAIN')),
            job_id TEXT,
            recovery_reason TEXT,
            state TEXT NOT NULL CHECK(state IN ('OFF','PENDING','RUNNING','SYNCED','WAITING_USER','ERROR')),
            error_category TEXT,
            required_action TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(binding_version,local_run_id),
            UNIQUE(binding_version,toggle_marker),
            UNIQUE(binding_version,remote_page_id)
        )""",
        "CREATE INDEX notion_log_syncs_state ON notion_log_syncs(binding_version,state,updated_at)",
    ],
    [
        # Additive only: two empty tables for the read-only import of the
        # team-owned `Notes` property of an already mapped run page. No existing
        # row, column or index is rewritten, and no import is implied by the
        # migration. `notion_run_notes` is the narrow per-run/binding refresh
        # state (one row per run per binding revision); `notion_run_note_revisions`
        # is the append-only observed history, so a third remote edit can never
        # erase an earlier human revision the way a single previous-text column
        # would. `complete=1` marks a revision the platform accepts as
        # authoritative; a bounded diagnostic observation is stored with
        # complete=0 and never replaces the current accepted revision.
        """CREATE TABLE notion_run_notes (
            binding_version INTEGER NOT NULL CHECK(binding_version>=1),
            local_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
            remote_page_id TEXT,
            state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','IMPORTED','STALE','WAITING_USER','ERROR')),
            current_revision INTEGER,
            current_digest TEXT,
            current_complete INTEGER CHECK(current_complete IS NULL OR current_complete IN (0,1)),
            current_truncated INTEGER NOT NULL DEFAULT 0 CHECK(current_truncated IN (0,1)),
            partial_revision INTEGER,
            baseline_revision INTEGER,
            baseline_platform_revision TEXT,
            conflict INTEGER NOT NULL DEFAULT 0 CHECK(conflict IN (0,1)),
            conflict_refs TEXT CHECK(conflict_refs IS NULL OR json_valid(conflict_refs)),
            observed_at TEXT,
            page_last_edited_time TEXT,
            page_editor_id TEXT,
            job_id TEXT,
            error_category TEXT,
            required_action TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(binding_version, local_run_id),
            UNIQUE(binding_version, remote_page_id)
        )""",
        "CREATE INDEX notion_run_notes_state ON notion_run_notes(binding_version,state,updated_at)",
        """CREATE TABLE notion_run_note_revisions (
            binding_version INTEGER NOT NULL,
            local_run_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision>=1),
            digest TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('text','empty','diagnostic')),
            complete INTEGER NOT NULL CHECK(complete IN (0,1)),
            truncated INTEGER NOT NULL CHECK(truncated IN (0,1)),
            text TEXT NOT NULL,
            text_chars INTEGER NOT NULL CHECK(text_chars>=0),
            mentions INTEGER NOT NULL DEFAULT 0 CHECK(mentions>=0),
            partial_reason TEXT,
            observed_at TEXT NOT NULL,
            page_last_edited_time TEXT,
            page_editor_id TEXT,
            platform_revision TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(binding_version, local_run_id, revision)
        )""",
        "CREATE INDEX notion_run_note_revisions_page ON notion_run_note_revisions(binding_version, local_run_id, revision)",
    ],
    [
        """CREATE TABLE member_stage_jobs (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            role TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            context_digest TEXT NOT NULL,
            deadline_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('queued','claimed','cancelling','cancelled','done','quarantined')),
            lease_nonce TEXT,
            leased_until TEXT,
            result_digest TEXT,
            result_payload TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX member_stage_jobs_claim ON member_stage_jobs(workspace_id, actor_id, state, created_at)",
        "CREATE INDEX member_stage_jobs_lease ON member_stage_jobs(state, leased_until)",
    ],
]


def migrate_catalog(connection, target_version: int = CATALOG_VERSION) -> None:
    _migrate(connection, CATALOG_MIGRATIONS, target_version)


def known_workspace_version(value: object) -> int:
    """Strictly accept a released workspace schema version or refuse it.

    Booleans, floats, strings, unknown, older and newer values are all refused:
    a version read from a catalog row, a manifest or a database header is never
    coerced into an accepted one.
    """
    if type(value) is not int or value not in SUPPORTED_WORKSPACE_VERSIONS:
        raise ValueError("Workspace schema version is incompatible with this application")
    return value


def migrate_workspace(connection, target_version: int = WORKSPACE_VERSION) -> None:
    _migrate(connection, WORKSPACE_MIGRATIONS, target_version)
