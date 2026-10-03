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
_WORKSPACE_SAFE_ACCOUNT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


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

    def visible_workspaces_with_roles(self, actor_id):
        """Return server-derived membership roles alongside each visible workspace."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT w.*,m.role AS member_role FROM workspaces AS w
                   JOIN workspace_members AS m ON m.workspace_id=w.id
                   WHERE m.user_id=? ORDER BY w.created_at,w.id""", (actor_id,),
            ).fetchall()
        return [(self._workspace(row), row["member_role"]) for row in rows]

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

    def add_owner_membership(self, workspace_id, user_id):
        """Offline owner association for one existing workspace.

        Called only by the local-mode CLI before shared mode is enabled. It adds an owner
        membership without touching created_by, historical launchers or account references,
        and it never rewrites an existing non-owner membership.
        """
        record = self._record(workspace_id)
        if record["provisioning_state"] != "READY":
            raise ConflictError("Workspace database needs provisioning/recovery")
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("Owner identity must be a canonical non-empty actor id")
        with closing(self._connect()) as connection:
            with transaction(connection):
                if not connection.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
                    raise NotFoundError("Owner identity must be seeded before association")
                current = connection.execute(
                    "SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",
                    (workspace_id, user_id),
                ).fetchone()
                if current and current["role"] != "owner":
                    raise ConflictError("Existing membership is not owner; use the member grant path")
                connection.execute(
                    """INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,'owner')
                       ON CONFLICT(workspace_id,user_id) DO UPDATE SET role='owner'""",
                    (workspace_id, user_id),
                )
        return True

    def save_local_account_snapshot(self, snapshot):
        account_ref = snapshot.get("account_ref")
        if not isinstance(account_ref, str) or not _WORKSPACE_SAFE_ACCOUNT_REF.fullmatch(account_ref):
            raise ValueError("Invalid canonical account reference")
        if snapshot.get("provider") != "kaggle":
            raise ValueError("Unsupported account provider")
        now = _stamp(utcnow())
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with closing(self._connect()) as connection, transaction(connection):
            row = connection.execute("SELECT payload FROM account_snapshots WHERE account_ref=?", (account_ref,)).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO account_snapshots(account_ref,provider,state,observed_at,payload,updated_at) VALUES(?,'kaggle',?,?,?,?)",
                    (account_ref,snapshot["state"],snapshot.get("observed_at"),payload,now),
                )
                return
            prior = json.loads(row["payload"])
            incoming = dict(prior)
            incoming.pop("stale", None)
            incoming.pop("discovery_error", None)
            if not snapshot.get("credential_present"):
                incoming.update({"credential_present":False,"identity_verified":False,"state":"CREDENTIAL_MISSING",
                                 "required_action":"Restore the registered Kaggle API token through the existing account setup flow"})
                incoming.pop("quota",None);incoming["quota_stale"]=True;incoming.pop("quota_error",None)
            elif prior.get("username") != snapshot.get("username"):
                incoming.update({"credential_present":True,"identity_verified":False,"state":"IDENTITY_RECHECK_REQUIRED",
                                 "required_action":"Verify this exact Kaggle identity during the authorized account setup step"})
                incoming["alias"] = snapshot.get("alias", incoming.get("alias"))
                incoming.pop("quota",None);incoming["quota_stale"]=True;incoming.pop("quota_error",None)
            elif snapshot.get("identity_verified") is True:
                incoming.update({"credential_present":True,"identity_verified":True,"state":"IDENTITY_VERIFIED",
                                 "required_action":"Smoke launch remains disabled until separately authorized"})
                incoming["alias"] = snapshot.get("alias", incoming.get("alias"))
            elif prior.get("identity_verified") is True:
                incoming.update({"credential_present":True,"identity_verified":False,"state":"IDENTITY_RECHECK_REQUIRED",
                                 "required_action":"Verify this exact Kaggle identity during the authorized account setup step"})
                incoming["alias"] = snapshot.get("alias", incoming.get("alias"))
                incoming.pop("quota",None);incoming["quota_stale"]=True;incoming.pop("quota_error",None)
            else:
                incoming["credential_present"] = True
                incoming["alias"] = snapshot.get("alias", incoming.get("alias"))
            updated = json.dumps(incoming,ensure_ascii=False,sort_keys=True,allow_nan=False)
            connection.execute("UPDATE account_snapshots SET state=?,payload=?,updated_at=? WHERE account_ref=?",
                               (incoming["state"],updated,now,account_ref))

    def mark_account_discovery_stale(self, safe_reason):
        """Keep cached identity evidence while surfacing a safe registry error."""
        allowed = {
            "Cannot read the local Kaggle account registry; check its file permissions",
            "The local Kaggle account registry is not valid UTF-8; repair accounts.json",
            "The local Kaggle account registry is malformed JSON; repair accounts.json",
            "The local Kaggle account registry has an invalid structure; expected an accounts object",
            "The local Kaggle account registry contains an invalid account entry; repair its key and metadata",
            "The local Kaggle account registry contains duplicate canonical references",
            "Registered account metadata is invalid; repair its alias and username fields",
            "Local account discovery failed; check accounts.json and its file permissions",
        }
        if safe_reason not in allowed:
            raise ValueError("Unsupported safe account discovery reason")
        now = _stamp(utcnow())
        with closing(self._connect()) as connection, transaction(connection):
            rows = connection.execute("SELECT account_ref,payload FROM account_snapshots").fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                payload["stale"] = True
                payload["discovery_error"] = safe_reason
                connection.execute("UPDATE account_snapshots SET payload=?,updated_at=? WHERE account_ref=?",
                                   (json.dumps(payload, ensure_ascii=False, sort_keys=True), now, row["account_ref"]))

    def account_snapshots(self):
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT payload FROM account_snapshots ORDER BY account_ref").fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def mark_account_missing(self, account_ref):
        """Keep historical identity, but make a removed credential unusable/stale."""
        now=_stamp(utcnow())
        with closing(self._connect()) as connection, transaction(connection):
            row=connection.execute("SELECT payload FROM account_snapshots WHERE account_ref=?",(account_ref,)).fetchone()
            if row is None:return
            payload=json.loads(row["payload"])
            payload.update(credential_present=False,identity_verified=False,state="CREDENTIAL_MISSING",
                stale=True,quota_stale=True,sessions_stale=True,
                discovery_error="This account is no longer registered in the local account file",
                required_action="Restore the registered Kaggle API token through the existing account setup flow")
            payload["capabilities"]={"remote_execution":"DISABLED_UNTIL_G1","checkpoint":"UNVERIFIED",
                "live_logs":"UNVERIFIED","cancel":"UNVERIFIED"}
            connection.execute("UPDATE account_snapshots SET state=?,payload=?,updated_at=? WHERE account_ref=?",
                ("CREDENTIAL_MISSING",json.dumps(payload,ensure_ascii=False,sort_keys=True),now,account_ref))

    def reset_account_refresh_claims(self):
        with closing(self._connect()) as connection, transaction(connection):
            connection.execute(
                "UPDATE account_refresh_jobs SET state='pending',lease_token=NULL,updated_at=? WHERE state='running'",
                (_stamp(utcnow()),),
            )

    def account_refresh_job(self, job_id):
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM account_refresh_jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def account_refresh_jobs(self, limit=50):
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError("Account refresh history limit is outside the supported bound")
        with closing(self._connect()) as connection:
            rows=connection.execute("SELECT id,account_ref,state,updated_at,error FROM account_refresh_jobs ORDER BY updated_at DESC,id DESC LIMIT ?",(limit,)).fetchall()
        return [dict(row) for row in rows]

    def enqueue_account_refresh(self, account_ref):
        if not isinstance(account_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", account_ref):
            raise ValueError("Invalid canonical account reference")
        job_id, now = "ar_" + secrets.token_hex(16), _stamp(utcnow())
        with closing(self._connect()) as connection, transaction(connection):
            existing = connection.execute(
                "SELECT id FROM account_refresh_jobs WHERE account_ref=? AND state IN ('pending','running') ORDER BY created_at LIMIT 1",
                (account_ref,),
            ).fetchone()
            if existing:
                return existing["id"]
            connection.execute(
                "INSERT INTO account_refresh_jobs(id,account_ref,state,created_at,updated_at) VALUES(?,?,'pending',?,?)",
                (job_id, account_ref, now, now),
            )
        return job_id

    def claim_account_refresh(self):
        now = _stamp(utcnow())
        with closing(self._connect()) as connection, transaction(connection):
            row = connection.execute(
                "SELECT id,account_ref FROM account_refresh_jobs WHERE state='pending' ORDER BY created_at,id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            lease = secrets.token_urlsafe(24)
            updated = connection.execute(
                "UPDATE account_refresh_jobs SET state='running',lease_token=?,updated_at=? WHERE id=? AND state='pending'",
                (lease,now,row["id"]),
            )
            return {"id": row["id"], "account_ref": row["account_ref"], "lease_token":lease} if updated.rowcount == 1 else None

    def finish_account_refresh(self, job_id, account_ref, lease_token, snapshot):
        now = _stamp(utcnow())
        saved_snapshot=dict(snapshot,quota_stale=False)
        saved_snapshot.pop("quota_error",None)
        if "sessions" in saved_snapshot:
            saved_snapshot["sessions_stale"]=False
            saved_snapshot.pop("sessions_error",None)
        payload = json.dumps(saved_snapshot, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with closing(self._connect()) as connection, transaction(connection):
            row = connection.execute(
                "SELECT state,account_ref,lease_token FROM account_refresh_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if (row is None or row["state"] != "running" or row["account_ref"] != account_ref
                    or row["lease_token"] != lease_token or snapshot.get("account_ref") != account_ref
                    or snapshot.get("provider") != "kaggle"):
                return False
            connection.execute(
                """INSERT INTO account_snapshots(account_ref,provider,state,observed_at,payload,updated_at)
                   VALUES(?,'kaggle',?,?,?,?) ON CONFLICT(account_ref) DO UPDATE SET
                   state=excluded.state,observed_at=excluded.observed_at,payload=excluded.payload,updated_at=excluded.updated_at""",
                (account_ref, snapshot["state"], snapshot.get("observed_at"), payload, now),
            )
            connection.execute("UPDATE account_refresh_jobs SET state='done',lease_token=NULL,updated_at=?,error=NULL WHERE id=? AND lease_token=?",
                               (now, job_id, lease_token))
        return True

    def fail_account_refresh(self, job_id, lease_token, message):
        if message != "Kaggle account refresh failed; verify the registered token and exact web session, then retry":
            raise ValueError("Unsupported safe account refresh failure")
        now=_stamp(utcnow())
        with closing(self._connect()) as connection, transaction(connection):
            updated=connection.execute(
                "UPDATE account_refresh_jobs SET state='failed',lease_token=NULL,updated_at=?,error=? WHERE id=? AND state='running' AND lease_token=?",
                (now, message, job_id, lease_token),
            )
            if updated.rowcount!=1:return False
            row=connection.execute("SELECT account_ref,payload FROM account_snapshots WHERE account_ref=(SELECT account_ref FROM account_refresh_jobs WHERE id=?)",(job_id,)).fetchone()
            if row:
                payload=json.loads(row["payload"]);payload["quota_stale"]=True;payload["quota_error"]=message
                if "sessions" in payload:payload["sessions_stale"]=True;payload["sessions_error"]=message
                connection.execute("UPDATE account_snapshots SET payload=?,updated_at=? WHERE account_ref=?",
                    (json.dumps(payload,ensure_ascii=False,sort_keys=True),now,row["account_ref"]))
            return True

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
