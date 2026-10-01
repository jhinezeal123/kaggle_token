"""Local-only view of registered Kaggle metadata. Never reads credential contents."""
from __future__ import annotations
import json
from pathlib import Path
import re
from agent_platform.ports.accounts import AccountDiscoveryError

_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


class LocalKaggleAccountInventory:
    def __init__(self, project_root: str | Path, identity_proof=None, quota_refresh=None, launch_readiness=None) -> None:
        self.root = Path(project_root).resolve()
        self.registry_path = self.root / "accounts.json"
        self.identity_proof = identity_proof or (lambda account_ref, username: False)
        self.quota_refresh = quota_refresh
        self.launch_readiness = launch_readiness or (lambda account_ref: False)

    def discover(self) -> list[dict]:
        if not self.registry_path.is_file():
            return []
        try:
            value = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise AccountDiscoveryError("Cannot read the local Kaggle account registry; check its file permissions") from exc
        except UnicodeError as exc:
            raise AccountDiscoveryError("The local Kaggle account registry is not valid UTF-8; repair accounts.json") from exc
        except json.JSONDecodeError as exc:
            raise AccountDiscoveryError("The local Kaggle account registry is malformed JSON; repair accounts.json") from exc
        if not isinstance(value, dict) or not isinstance(value.get("accounts"), dict):
            raise AccountDiscoveryError("The local Kaggle account registry has an invalid structure; expected an accounts object")
        records = []
        for key, metadata in value["accounts"].items():
            if (not isinstance(key, str) or Path(key).name != key or not key.endswith(".txt")
                    or not _REF.fullmatch(key) or not isinstance(metadata, dict)):
                raise AccountDiscoveryError("The local Kaggle account registry contains an invalid account entry; repair its key and metadata")
            account_ref = key
            alias = metadata.get("alias") or Path(key).stem
            if not isinstance(alias, str) or not _REF.fullmatch(alias):
                alias = Path(key).stem
            credential = self.root / key
            try:
                present = credential.resolve().parent == self.root and credential.is_file()
            except OSError:
                present = False
            username = metadata.get("username")
            if not isinstance(username, str) or not username.strip():
                username = None
            verified = bool(present and username and self.identity_proof(account_ref,username) is True)
            launch_ready = bool(verified and self.launch_readiness(account_ref) is True)
            records.append({
                "account_ref": account_ref, "provider": "kaggle", "alias": alias,
                "username": username, "credential_present": bool(present),
                "identity_verified": verified,
                "state": ("IDENTITY_VERIFIED" if verified else "NEEDS_IDENTITY_VERIFICATION") if present else "CREDENTIAL_MISSING",
                "capabilities": {"remote_execution": "AVAILABLE" if launch_ready else "DISABLED_UNTIL_G1", "checkpoint": "UNVERIFIED",
                                 "live_logs": "UNVERIFIED", "cancel": "UNVERIFIED"},
                "required_action": ("Smoke launch remains disabled until separately authorized" if verified else
                    "Verify this exact Kaggle identity during the authorized account setup step") if present else "Restore the registered Kaggle API token through the existing account setup flow",
            })
        refs = [row["account_ref"] for row in records]
        if len(refs) != len(set(refs)):
            raise AccountDiscoveryError("The local Kaggle account registry contains duplicate canonical references")
        return sorted(records, key=lambda row: row["account_ref"])

    def refresh(self, account_ref: str) -> dict:
        row = next((item for item in self.discover() if item["account_ref"] == account_ref), None)
        if row is None:
            raise ValueError("Kaggle account metadata disappeared before refresh")
        result = {**row, "refresh_detail": "Local metadata refreshed; remote identity/quota checks require the authorized G1 account step"}
        if row["identity_verified"] and self.quota_refresh is not None:
            remote = self.quota_refresh(account_ref, row["username"])
            if isinstance(remote, dict):
                quota=remote.get("quota")
                sessions=remote.get("sessions")
                if isinstance(quota,dict):result["quota"]=quota
                if isinstance(sessions,dict):
                    result["sessions"]=sessions.get("sessions",[])
                    result["session_count"]=sessions.get("total_count",len(result["sessions"]))
                    result["sessions_observed_at"]=remote.get("sessions_observed_at")
                result["refresh_detail"] = "Kaggle quota and active-session snapshot refreshed"
        return result
