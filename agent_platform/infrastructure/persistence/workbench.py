"""Small SQLite records for requests, workspace specifications and run evidence."""
from datetime import datetime, timezone
import json
import uuid

from .session import transaction
from agent_platform.ports.workbench import ExecutionRecord, LogCursor
from agent_platform.ports.errors import ConflictError, NotFoundError


def _now():
    return datetime.now(timezone.utc).isoformat()


class WorkbenchStore:
    def __init__(self, session):
        self.session = session

    def config(self):
        with self.session.connection() as db:
            rows = db.execute("SELECT key,value FROM workspace_config ORDER BY key").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def save_config(self, values):
        with self.session.transaction(), self.session.connection() as db:
            for key, value in values.items():
                db.execute("INSERT INTO workspace_config(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, json.dumps(value, sort_keys=True, allow_nan=False), _now()))
        return self.config()

    def create_request(self, workspace_id, actor_id, text, task_kind, agent_profile, stages, *, details=None, idempotency_key=None):
        now, request_id = _now(), "req_" + uuid.uuid4().hex
        reserved={"id","workspace_id","created_by","text","task_kind","agent_profile","status","created_at","updated_at"}
        if reserved.intersection(details or {}):raise ValueError("Request details cannot replace request identity or status")
        payload = {"id": request_id, "workspace_id": workspace_id, "created_by": actor_id,
                   "text": text, "task_kind": task_kind, "agent_profile": agent_profile,
                   "status": "WAITING_USER", "waiting_reason": "No authorized agent profile is configured.",
                   "required_action": "An owner must configure and authorize a local agent CLI profile, then select it for this request. The connector is not enabled yet.",
                   "created_at": now, "updated_at": now, **(details or {})}
        with self.session.transaction(), self.session.connection() as db:
            if idempotency_key:
                row=db.execute("SELECT id,payload FROM requests WHERE workspace_id=? AND idempotency_key=?",(workspace_id,idempotency_key)).fetchone()
                if row:
                    existing=json.loads(row["payload"])
                    if any(existing.get(key)!=payload.get(key) for key in ("created_by","text","task_kind","agent_profile","runtime_kind","model_endpoint","credential_env_name","budget","autonomy","baseline_id","data_spec","evaluation","context_sha256")):
                        raise ConflictError("Idempotency key was already used for a different research request")
                    return {**self.get_request(workspace_id,row["id"]),"_idempotent_replay":True}
            db.execute("INSERT INTO requests(id,workspace_id,created_at,updated_at,payload,idempotency_key) VALUES(?,?,?,?,?,?)", (request_id, workspace_id, now, now, json.dumps(payload, sort_keys=True,allow_nan=False),idempotency_key))
            for name, state, detail in stages:
                db.execute("INSERT INTO request_stages(id,request_id,stage,state,updated_at,payload) VALUES(?,?,?,?,?,?)", ("stage_" + uuid.uuid4().hex, request_id, name, state, now, json.dumps({"detail": detail})))
        return self.get_request(workspace_id,request_id)

    def claim_request(self, workspace_id, request_id):
        """Atomically claim one PENDING agent request; duplicate dispatchers cannot start it twice."""
        now=_now()
        with self.session.transaction(),self.session.connection() as db:
            row=db.execute("SELECT payload FROM requests WHERE id=? AND workspace_id=?",(request_id,workspace_id)).fetchone()
            if row is None:raise NotFoundError("Research request not found")
            payload=json.loads(row["payload"])
            if payload.get("status")!="PENDING":return False
            payload.update({"status":"RUNNING","updated_at":now})
            db.execute("UPDATE requests SET updated_at=?,payload=? WHERE id=? AND workspace_id=? AND json_extract(payload,'$.status')='PENDING'",(now,json.dumps(payload,sort_keys=True,allow_nan=False),request_id,workspace_id))
            if db.execute("SELECT changes()").fetchone()[0]!=1:return False
            stage_payload=json.dumps({"detail":"Agent work claimed by one coordinator."},sort_keys=True)
            db.execute("INSERT INTO request_stages(id,request_id,stage,state,updated_at,payload) VALUES(?,?,?,?,?,?)",("stage_"+uuid.uuid4().hex,request_id,"plan","RUNNING",now,stage_payload))
            return True

    def update_request_progress(self, workspace_id, request_id, *, status, stage, state, detail, fields=None):
        """Atomically save a request transition and its corresponding durable stage."""
        allowed_status={"WAITING_USER","PENDING","RUNNING","SUCCEEDED","FAILED","CANCELLED"}
        allowed_state={"PENDING","RUNNING","SUCCEEDED","FAILED","CANCELLED","WAITING_USER","SKIPPED"}
        if status not in allowed_status or state not in allowed_state:
            raise ValueError("Invalid research request transition")
        reconciled_state={"WAITING_USER":"WAITING_USER","SUCCEEDED":"SUCCEEDED",
                          "FAILED":"FAILED","CANCELLED":"CANCELLED"}.get(status)
        if reconciled_state and state=="RUNNING":
            raise ValueError("A settled research request cannot leave a running stage")
        if {"id","workspace_id","created_by","text","task_kind","agent_profile","created_at"}.intersection(fields or {}):
            raise ValueError("Request progress cannot replace request identity")
        now=_now()
        with self.session.transaction(),self.session.connection() as db:
            row=db.execute("SELECT payload FROM requests WHERE id=? AND workspace_id=?",(request_id,workspace_id)).fetchone()
            if row is None:raise NotFoundError("Research request not found")
            payload=json.loads(row["payload"])
            payload.update(fields or {})
            payload.update({"status":status,"updated_at":now})
            db.execute("UPDATE requests SET updated_at=?,payload=? WHERE id=? AND workspace_id=?",
                       (now,json.dumps(payload,sort_keys=True,allow_nan=False),request_id,workspace_id))
            if reconciled_state:
                db.execute("UPDATE request_stages SET state=?,updated_at=? WHERE request_id=? AND state='RUNNING'",
                           (reconciled_state,now,request_id))
            stage_payload=json.dumps({"detail":str(detail)[:1000]},sort_keys=True)
            existing=db.execute("SELECT id FROM request_stages WHERE request_id=? AND stage=?",(request_id,stage)).fetchone()
            if existing:
                db.execute("UPDATE request_stages SET state=?,updated_at=?,payload=? WHERE id=?",(state,now,stage_payload,existing["id"]))
            else:
                db.execute("INSERT INTO request_stages(id,request_id,stage,state,updated_at,payload) VALUES(?,?,?,?,?,?)",
                           ("stage_"+uuid.uuid4().hex,request_id,stage,state,now,stage_payload))
        return self.get_request(workspace_id,request_id)

    def list_requests(self, limit=100):
        with self.session.connection() as db:
            rows = db.execute("SELECT payload FROM requests ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            ids=[json.loads(row["payload"])["id"] for row in rows]
            if not ids:return []
            marks=",".join("?" for _ in ids)
            stages = db.execute(f"SELECT request_id,stage,state,payload,updated_at FROM request_stages WHERE request_id IN ({marks}) ORDER BY updated_at", ids).fetchall()
        by_req = {}
        for row in stages:
            by_req.setdefault(row["request_id"], []).append({"stage": row["stage"], "state": row["state"], **json.loads(row["payload"]), "updated_at": row["updated_at"]})
        return [{**json.loads(r["payload"]), "stages": by_req.get(json.loads(r["payload"])["id"], [])} for r in rows]

    def get_request(self,workspace_id,request_id):
        with self.session.connection() as db:
            row=db.execute("SELECT payload FROM requests WHERE id=? AND workspace_id=?",(request_id,workspace_id)).fetchone()
            if row is None:raise NotFoundError("Research request not found")
            stages=db.execute("SELECT stage,state,payload,updated_at FROM request_stages WHERE request_id=? ORDER BY updated_at",(request_id,)).fetchall()
        return {**json.loads(row["payload"]),"stages":[{"stage":item["stage"],"state":item["state"],**json.loads(item["payload"]),"updated_at":item["updated_at"]} for item in stages]}

    def add_artifact(self, run_id, kind, path, sha256, size, metadata=None):
        with self.session.transaction(), self.session.connection() as db:
            existing=db.execute("SELECT sha256,size_bytes FROM artifacts WHERE run_id=? AND relative_path=? ORDER BY created_at LIMIT 1",(run_id,path)).fetchone()
            if existing:
                if existing["sha256"]!=sha256 or existing["size_bytes"]!=size:raise ValueError("Artifact path already has different pinned content")
                return
            db.execute("INSERT INTO artifacts(id,run_id,kind,relative_path,sha256,size_bytes,created_at,metadata) VALUES(?,?,?,?,?,?,?,?)", ("art_" + uuid.uuid4().hex, run_id, kind, path, sha256, size, _now(), json.dumps(metadata or {}, sort_keys=True)))

    def artifacts(self, run_id, after=0, limit=100):
        if type(after) is not int or not 0<=after<=1_000_000_000 or type(limit) is not int or not 1<=limit<=500:
            raise ValueError("Artifact page bounds are invalid")
        with self.session.connection() as db:
            return [dict(r) for r in db.execute("SELECT id,run_id,kind,relative_path,sha256,size_bytes,created_at,metadata FROM artifacts WHERE run_id=? ORDER BY created_at,id LIMIT ? OFFSET ?", (run_id,limit,after)).fetchall()]

    def artifact(self, run_id, artifact_id):
        with self.session.connection() as db:
            row=db.execute("SELECT id,run_id,kind,relative_path,sha256,size_bytes,created_at,metadata FROM artifacts WHERE run_id=? AND id=?",(run_id,artifact_id)).fetchone()
        return dict(row) if row else None

    def save_execution(self, run_id, state, handle, *, manifest_sha256, bundle_ref):
        payload = json.dumps({"handle": handle, "manifest_sha256": manifest_sha256, "bundle_ref": bundle_ref}, sort_keys=True)
        with self.session.transaction(), self.session.connection() as db:
            db.execute("INSERT INTO run_execution(run_id,state,handle,updated_at) VALUES(?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET state=excluded.state,handle=excluded.handle,updated_at=excluded.updated_at", (run_id, state, payload, _now()))
        return self.execution(run_id)

    def execution(self, run_id):
        with self.session.connection() as db:
            row = db.execute("SELECT state,handle,updated_at FROM run_execution WHERE run_id=?", (run_id,)).fetchone()
        if row is None: return None
        payload=json.loads(row["handle"])
        return ExecutionRecord(state=row["state"],handle=payload["handle"],manifest_sha256=payload["manifest_sha256"],bundle_ref=payload["bundle_ref"],updated_at=row["updated_at"])

    def append_log(self, run_id, text, level="INFO"):
        with self.session.transaction(), self.session.connection() as db:
            seq = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM run_logs WHERE run_id=?", (run_id,)).fetchone()[0]
            db.execute("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)", (run_id, seq, _now(), level, text[:4000]))
            db.execute("DELETE FROM run_logs WHERE run_id=? AND sequence<=?", (run_id, max(0, seq-10000)))
        return seq

    def logs(self, run_id, after=0, limit=500):
        with self.session.connection() as db:
            bounds=db.execute("SELECT MIN(sequence) AS first,MAX(sequence) AS last FROM run_logs WHERE run_id=?",(run_id,)).fetchone()
            rows = db.execute("SELECT sequence,created_at,level,text FROM run_logs WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?", (run_id, after, limit)).fetchall()
        retained_from=bounds["first"] or 0
        return {"items": [dict(r) for r in rows], "next_cursor": rows[-1]["sequence"] if rows else after, "has_more": len(rows) == limit,
                "retained_from":retained_from,"retained_to":bounds["last"] or 0,"gap":bool(retained_from and after<retained_from-1)}

    def log_cursor(self, run_id):
        with self.session.connection() as db:
            row=db.execute("SELECT source_generation,source_cursor FROM run_log_ingestion WHERE run_id=?",(run_id,)).fetchone()
        return LogCursor(row["source_generation"],row["source_cursor"]) if row else LogCursor(None,"")

    def ingest_log_delta(self,run_id,expected,generation,next_cursor,entries,*,gap=False):
        if not isinstance(generation,str) or not generation or len(generation)>256 or not isinstance(next_cursor,str) or len(next_cursor)>256:
            raise ValueError("Log source generation/cursor is invalid")
        if len(entries)>1000:raise ValueError("Log delta exceeds its entry bound")
        with self.session.transaction(),self.session.connection() as db:
            current=db.execute("SELECT source_generation,source_cursor FROM run_log_ingestion WHERE run_id=?",(run_id,)).fetchone()
            actual=LogCursor(current["source_generation"],current["source_cursor"]) if current else LogCursor(None,"")
            if actual!=expected:return False
            seq=db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM run_logs WHERE run_id=?",(run_id,)).fetchone()[0]
            pending=[]
            if gap:pending.append((run_id,seq,_now(),"WARNING","Local log source shrank or was replaced; earlier output is retained and remaining bytes were reread."));seq+=1
            for entry in entries:
                text=entry.get("text")
                if not isinstance(text,str):raise ValueError("Log entries must contain text")
                level=entry.get("level","INFO")
                if level not in {"DEBUG","INFO","WARNING","ERROR"}:level="INFO"
                # The cursor advances only after every bounded DB chunk is
                # persisted; splitting avoids silently discarding long remote
                # records while keeping each row below the storage limit.
                for start in range(0,len(text),4000):
                    pending.append((run_id,seq,_now(),level,text[start:start+4000]));seq+=1
            if pending:db.executemany("INSERT INTO run_logs(run_id,sequence,created_at,level,text) VALUES(?,?,?,?,?)",pending)
            db.execute("DELETE FROM run_logs WHERE run_id=? AND sequence<=?",(run_id,max(0,seq-10000)))
            db.execute("INSERT INTO run_log_ingestion(run_id,source_generation,source_cursor,updated_at) VALUES(?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET source_generation=excluded.source_generation,source_cursor=excluded.source_cursor,updated_at=excluded.updated_at",
                       (run_id,generation,next_cursor,_now()))
            return True

    def cancel_operation_state(self,run_id):
        with self.session.connection() as db:
            row=db.execute("SELECT state FROM run_provider_operations WHERE run_id=? AND operation='cancel'",(run_id,)).fetchone()
        return row["state"] if row else None

    def ensure_cancel_not_sent(self,run_id,detail=""):
        """Persist that cancellation is wanted while launch outcome is unresolved.

        NOT_SENT is safe because this insert records intent only and does not call
        the provider. A later exact RUNNING observation can safely rearm it.
        """
        with self.session.transaction(),self.session.connection() as db:
            now=_now()
            result=db.execute("INSERT OR IGNORE INTO run_provider_operations(run_id,operation,state,created_at,updated_at,detail) VALUES(?,'cancel','NOT_SENT',?,?,?)",
                              (run_id,now,now,str(detail)[:300]))
            return result.rowcount==1

    def begin_cancel_operation(self,run_id):
        with self.session.transaction(),self.session.connection() as db:
            now=_now()
            inserted=db.execute("INSERT OR IGNORE INTO run_provider_operations(run_id,operation,state,created_at,updated_at) VALUES(?,'cancel','INTENT',?,?)",
                       (run_id,now,now))
            retry=False
            if not inserted.rowcount:
                retry=db.execute("UPDATE run_provider_operations SET state='INTENT',updated_at=?,detail='' WHERE run_id=? AND operation='cancel' AND state='RETRY_READY'",(now,run_id)).rowcount==1
            row=db.execute("SELECT state FROM run_provider_operations WHERE run_id=? AND operation='cancel'",(run_id,)).fetchone()
            return row["state"], bool(inserted.rowcount or retry)

    def finish_cancel_operation(self,run_id,state,detail=""):
        if state not in {"ACKNOWLEDGED","UNCONFIRMED","TERMINAL","NOT_SENT"}:
            raise ValueError("Invalid durable cancellation operation state")
        with self.session.transaction(),self.session.connection() as db:
            return db.execute("UPDATE run_provider_operations SET state=?,updated_at=?,detail=? WHERE run_id=? AND operation='cancel' AND state IN ('INTENT','ACKNOWLEDGED','UNCONFIRMED')",
                (state,_now(),str(detail)[:300],run_id)).rowcount==1

    def rearm_cancel_operation(self,run_id):
        with self.session.transaction(),self.session.connection() as db:
            row=db.execute("SELECT state,attempts FROM run_provider_operations WHERE run_id=? AND operation='cancel'",(run_id,)).fetchone()
            if not row:return None
            if row["state"]=="NOT_SENT" and row["attempts"]<3:
                db.execute("UPDATE run_provider_operations SET state='RETRY_READY',attempts=attempts+1,updated_at=?,detail='Safe retry: previous request was proven not sent' WHERE run_id=? AND operation='cancel' AND state='NOT_SENT'",(_now(),run_id))
                row=db.execute("SELECT state,attempts FROM run_provider_operations WHERE run_id=? AND operation='cancel'",(run_id,)).fetchone()
            return row["attempts"] if row["state"]=="RETRY_READY" else None
