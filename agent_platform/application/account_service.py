"""Cached account inventory and durable explicit refresh requests."""
from __future__ import annotations
from datetime import datetime, timezone
import math
from typing import Any
from agent_platform.ports.accounts import AccountDiscoveryError, AccountInventory, AccountSnapshotStore
from agent_platform.ports.errors import NotFoundError

_ALLOWED_STATES = {"NEEDS_IDENTITY_VERIFICATION", "IDENTITY_VERIFIED", "CREDENTIAL_MISSING", "IDENTITY_RECHECK_REQUIRED", "UNCONFIGURED"}
_CAPABILITY_VALUES = {
    "remote_execution": {"DISABLED_UNTIL_G1", "AVAILABLE", "UNAVAILABLE", "UNVERIFIED"},
    "checkpoint": {"AVAILABLE", "POST_TERMINAL_ONLY", "UNAVAILABLE", "UNVERIFIED"},
    "live_logs": {"AVAILABLE", "PAGINATED_REPLAY", "UNAVAILABLE", "UNVERIFIED"},
    "cancel": {"AVAILABLE", "UNAVAILABLE", "UNVERIFIED"},
}
_SAFE_ACTIONS = {
    "Verify this exact Kaggle identity during the authorized account setup step",
    "Restore the registered Kaggle API token through the existing account setup flow",
    "Add the Kaggle API token through the existing account setup flow",
    "Smoke launch remains disabled until separately authorized",
}
_SAFE_REFRESH_DETAILS = {"Local metadata refreshed; remote identity/quota checks require the authorized G1 account step",
                         "Kaggle accelerator quota snapshot refreshed",
                         "Kaggle quota and active-session snapshot refreshed"}
_SAFE_REFRESH_ERROR = "Kaggle account refresh failed; verify the registered token and exact web session, then retry"
_SAFE_DISCOVERY_ERRORS = {
    "Cannot read the local Kaggle account registry; check its file permissions",
    "The local Kaggle account registry is not valid UTF-8; repair accounts.json",
    "The local Kaggle account registry is malformed JSON; repair accounts.json",
    "The local Kaggle account registry has an invalid structure; expected an accounts object",
    "The local Kaggle account registry contains an invalid account entry; repair its key and metadata",
    "The local Kaggle account registry contains duplicate canonical references",
}

def _credential_shaped(value: str) -> bool:
    lowered=value.casefold()
    return "kgat_" in lowered or "bearer " in lowered or "token=" in lowered or "cookie=" in lowered


class AccountService:
    def __init__(self, store: AccountSnapshotStore, inventory: AccountInventory) -> None:
        self.store, self.inventory = store, inventory
        self.discovery_error: str | None = None

    def discover_local(self) -> list[dict[str, Any]]:
        try:
            records = self.inventory.discover()
            safe_records = [self._safe_snapshot(row, row.get("account_ref")) for row in records]
        except Exception as exc:
            # Inventory adapters expose only fixed safe diagnostics. Do not
            # persist arbitrary exception strings from filesystem/providers.
            if not isinstance(exc, AccountDiscoveryError) or str(exc) not in _SAFE_DISCOVERY_ERRORS:
                self.discovery_error = "Local account discovery failed; check accounts.json and its file permissions"
            else:
                self.discovery_error = str(exc)
            if isinstance(exc, ValueError) and not isinstance(exc, AccountDiscoveryError):
                self.discovery_error = "Registered account metadata is invalid; repair its alias and username fields"
            self.store.mark_account_discovery_stale(self.discovery_error)
            return self.store.account_snapshots()
        self.discovery_error = None
        discovered_refs={row["account_ref"] for row in safe_records}
        for cached in self.store.account_snapshots():
            if cached.get("account_ref") not in discovered_refs:
                self.store.mark_account_missing(cached["account_ref"])
        for safe in safe_records:
            self.store.save_local_account_snapshot(safe)
        return safe_records

    def discovery_status(self) -> dict[str, Any]:
        rows = self.store.account_snapshots()
        return self._discovery_status(rows)

    def _discovery_status(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        stale_errors = {row.get("discovery_error") for row in rows if row.get("stale") is True}
        error = self.discovery_error or (sorted(stale_errors)[0] if stale_errors else None)
        return {"state": "error" if error else "ready", "error": error,
                "cached_accounts_stale": any(row.get("stale") is True for row in rows)}

    def list(self) -> list[dict[str, Any]]:
        # GET reads only the durable cached snapshot; it cannot touch legacy
        # files, credentials, proxy sessions, or the Kaggle network.
        return self.store.account_snapshots()

    def request_refresh(self, account_ref: str) -> str:
        if not any(row["account_ref"] == account_ref for row in self.inventory.discover()):
            raise NotFoundError("Kaggle account is not present in local account metadata")
        return self.store.enqueue_account_refresh(account_ref)

    def refresh_job(self, job_id: str) -> dict | None:
        job=self.store.account_refresh_job(job_id)
        if job is None:return None
        return {key:job[key] for key in ("id","account_ref","state","created_at","updated_at","error")}

    def refresh_jobs(self, limit: int=50) -> list[dict]:
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError("Account refresh history limit is outside the supported bound")
        return self.store.account_refresh_jobs(limit)

    def health_snapshot(self) -> dict[str, Any]:
        """Summarize cached account freshness and recent refresh failures without discovery or I/O."""
        snapshots = self.store.account_snapshots()
        discovery = self._discovery_status(snapshots)
        jobs = self.refresh_jobs(50)
        states = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        failures = []
        for job in jobs:
            state = job.get("state")
            if state in states:
                states[state] += 1
            if state == "failed" and len(failures) < 3:
                message = job.get("error")
                failures.append({
                    "updated_at": job.get("updated_at"),
                    "reason": message if message == _SAFE_REFRESH_ERROR else "A cached account refresh failed; open Connections for details.",
                })
        observed = []
        for snapshot in snapshots:
            value = snapshot.get("observed_at")
            if isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError:
                    continue
                parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
                observed.append((parsed, value))
        stale_count = sum(row.get("stale") is True for row in snapshots)
        quota_stale_count = sum(row.get("quota_stale") is True for row in snapshots)
        sessions_stale_count = sum(row.get("sessions_stale") is True for row in snapshots)
        has_issue = bool(discovery.get("error") or stale_count or quota_stale_count or sessions_stale_count or states["failed"])
        status = "degraded" if has_issue else "healthy" if snapshots and observed else "unknown"
        return {
            "status": status,
            "discovery_state": discovery["state"],
            "discovery_error": discovery["error"],
            "account_count": len(snapshots),
            "stale_account_count": stale_count,
            "quota_stale_count": quota_stale_count,
            "sessions_stale_count": sessions_stale_count,
            "observed_snapshot_count": len(observed),
            "oldest_observed_at": min(observed, key=lambda item: item[0])[1] if observed else None,
            "newest_observed_at": max(observed, key=lambda item: item[0])[1] if observed else None,
            "refresh_jobs": {
                "sample_limit": 50,
                "sampled_count": len(jobs),
                "counts_by_state": states,
                "recent_failures": failures,
            },
        }

    @staticmethod
    def _safe_snapshot(value: dict[str, Any], expected_ref: str) -> dict[str, Any]:
        if (not isinstance(expected_ref,str) or _credential_shaped(expected_ref)
                or not isinstance(value, dict) or value.get("account_ref") != expected_ref
                or value.get("provider") != "kaggle"):
            raise ValueError("Account refresh returned a mismatched identity/provider")
        state = value.get("state")
        if not isinstance(state,str) or state not in _ALLOWED_STATES:
            raise ValueError("Account refresh returned an unsupported state")
        identity_verified=value.get("identity_verified",False)
        credential_present=value.get("credential_present",False)
        if type(identity_verified) is not bool or type(credential_present) is not bool:
            raise ValueError("Account identity/credential flags must be booleans")
        result = {"account_ref": expected_ref, "provider": "kaggle", "state": state,
                  "identity_verified": identity_verified, "credential_present": credential_present}
        alias=value.get("alias")
        if isinstance(alias,str) and len(alias)<=128 and not _credential_shaped(alias) and all(ch.isalnum() or ch in "_.-" for ch in alias):
            result["alias"] = alias
        username=value.get("username")
        if username is not None:
            if (not isinstance(username,str) or len(username)>64 or not username or _credential_shaped(username)
                    or not all(ch.isalnum() or ch in "_-" for ch in username)):
                raise ValueError("Account identity username is malformed")
            result["username"] = username
        observed=value.get("observed_at")
        if isinstance(observed,str):
            datetime.fromisoformat(observed)
            result["observed_at"] = observed[:40]
        action=value.get("required_action")
        if isinstance(action,str) and action in _SAFE_ACTIONS:
            result["required_action"] = action
        detail=value.get("refresh_detail")
        if isinstance(detail,str) and detail in _SAFE_REFRESH_DETAILS:
            result["refresh_detail"] = detail
        caps=value.get("capabilities")
        if isinstance(caps,dict):
            result["capabilities"]={key:caps[key] for key,allowed in _CAPABILITY_VALUES.items()
                                    if isinstance(caps.get(key),str) and caps.get(key) in allowed}
        quota=value.get("quota")
        if isinstance(quota,dict):
            safe_quota={}
            for accelerator in ("gpu","tpu"):
                item=quota.get(accelerator)
                if not isinstance(item,dict):continue
                values={}
                for key in ("used_h","remaining_h","total_h"):
                    number=item.get(key)
                    if type(number) not in {int,float} or not math.isfinite(number) or number<0 or number>1_000_000:
                        raise ValueError("Quota snapshot contains an invalid numeric field")
                    values[key]=float(number)
                if abs(values["remaining_h"]-max(0.0,values["total_h"]-values["used_h"]))>0.05:
                    raise ValueError("Quota snapshot values are inconsistent")
                safe_quota[accelerator]=values
            if safe_quota:result["quota"]=safe_quota
        sessions=value.get("sessions")
        if isinstance(sessions,list):
            if len(sessions)>100:raise ValueError("Active-session snapshot exceeds its bound")
            safe_sessions=[]
            for item in sessions:
                if not isinstance(item,dict):raise ValueError("Active-session record is malformed")
                safe_item={}
                for field in ("kernel_id","session_id","version"):
                    number=item.get(field)
                    if type(number) is not int or number<=0:raise ValueError("Active-session identity is malformed")
                    safe_item[field]=number
                for field,allowed in (("type",{"BATCH","INTERACTIVE","UNKNOWN"}),
                                      ("accelerator",{"CPU","GPU","TPU","UNKNOWN"}),
                                      ("source_type",None)):
                    candidate=item.get(field,"UNKNOWN")
                    if not isinstance(candidate,str) or len(candidate)>40 or (allowed and candidate not in allowed):
                        raise ValueError("Active-session metadata is malformed")
                    safe_item[field]=candidate
                if item.get("observed_state")!="LISTED_ACTIVE":
                    raise ValueError("Active-session records must preserve their snapshot-only meaning")
                safe_item["observed_state"]="LISTED_ACTIVE"
                safe_sessions.append(safe_item)
            count=value.get("session_count",len(safe_sessions))
            if type(count) is not int or count<len(safe_sessions) or count>1_000_000:
                raise ValueError("Active-session count is invalid")
            result["sessions"]=safe_sessions;result["session_count"]=count
            observed_sessions=value.get("sessions_observed_at",observed)
            if isinstance(observed_sessions,str):
                datetime.fromisoformat(observed_sessions)
                result["sessions_observed_at"]=observed_sessions[:40]
            result["sessions_stale"]=False
        return result

    def process_job(self, job: dict) -> None:
        try:
            snapshot = self._safe_snapshot(self.inventory.refresh(job["account_ref"]), job["account_ref"])
            snapshot["observed_at"] = datetime.now(timezone.utc).isoformat()
            self.store.finish_account_refresh(job["id"], job["account_ref"], job["lease_token"], snapshot)
        except Exception:
            # Do not persist third-party exception text: SDK errors can include
            # URLs, request headers, or credentials.
            self.store.fail_account_refresh(job["id"], job["lease_token"],_SAFE_REFRESH_ERROR)
