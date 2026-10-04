import json
import io
from pathlib import Path
import time
from contextlib import closing

from fastapi.testclient import TestClient

from agent_platform.application.account_service import AccountService
from agent_platform.apps.api.main import create_app
from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.infrastructure.persistence.session import connect
from agent_platform.infrastructure.persistence import schema
from agent_platform.infrastructure.persistence.schema import migrate_catalog


def test_catalog_v2_upgrade_creates_durable_account_tables_and_preserves_rows(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    with closing(connect(path)) as db:
        migrate_catalog(db, target_version=2)
        db.execute("INSERT INTO users(id,display_name,created_at) VALUES('u','U','2026-01-01T00:00:00')")
    catalog = Catalog(path)
    catalog.initialize()
    with closing(catalog._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == schema.CATALOG_VERSION
        assert db.execute("SELECT display_name FROM users WHERE id='u'").fetchone()[0] == "U"
        assert db.execute("SELECT count(*) FROM account_snapshots").fetchone()[0] == 0


def test_local_inventory_uses_registered_canonical_keys_only_and_never_returns_credential_content(tmp_path):
    (tmp_path / "alice.txt").write_text("KGAT_do-not-return-this", encoding="utf-8")
    (tmp_path / "bob.txt").write_text("KGAT_also-private", encoding="utf-8")
    (tmp_path / "accounts.json").write_text(json.dumps({"version": 1, "accounts": {
        "alice.txt": {"alias": "shared", "username": "known-user", "browser": "edge"},
        "bob.txt": {"alias": "shared", "username": "other-user"},
    }}), encoding="utf-8")
    inventory = LocalKaggleAccountInventory(tmp_path)
    records = inventory.discover()
    assert [record["account_ref"] for record in records] == ["alice.txt", "bob.txt"]
    assert {record["alias"] for record in records} == {"shared"}
    assert records[0]["username"] == "known-user"
    assert all(record["credential_present"] for record in records)
    assert all(record["identity_verified"] is False for record in records)
    assert "KGAT" not in json.dumps(records)
    refreshed = inventory.refresh("alice.txt")
    assert refreshed["state"] == "NEEDS_IDENTITY_VERIFICATION"
    assert "remote identity" in refreshed["refresh_detail"]
    assert "requirements-platform.txt" not in {record["account_ref"] for record in records}


def test_account_refresh_is_durable_and_api_reads_cache_without_provider_calls(tmp_path, platform):
    class Inventory:
        calls = 0
        discovery_calls = 0
        def discover(self):
            self.discovery_calls += 1
            return [{"account_ref":"alice.txt","provider":"kaggle","alias":"alice",
                     "credential_present":True,"identity_verified":False,"state":"NEEDS_IDENTITY_VERIFICATION"}]
        def refresh(self, account_ref):
            self.calls += 1
            assert account_ref == "alice.txt"
            return {"account_ref":"alice.txt","provider":"kaggle","state":"NEEDS_IDENTITY_VERIFICATION",
                    "identity_verified":False,"refresh_detail":"Local metadata refreshed; remote identity/quota checks require the authorized G1 account step"}
    inventory=Inventory()
    platform.accounts=AccountService(platform.catalog,inventory)
    platform.accounts.discover_local()
    assert inventory.discovery_calls == 1
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50000)) as client:
        assert client.get("/v1/accounts").json()[0]["account_ref"] == "alice.txt"
        assert inventory.calls == 0
        assert inventory.discovery_calls == 1  # GET did not scan local registry or credentials.
        response=client.post("/v1/accounts/refresh",json={"account_ref":"alice.txt"})
        assert response.status_code == 202
        assert inventory.discovery_calls == 2  # Explicit refresh may re-check local metadata.
        job_id=response.json()["id"]
        deadline=time.monotonic()+3
        state="pending"
        while time.monotonic()<deadline:
            job=client.get("/v1/accounts/refresh/"+job_id).json()
            state=job["state"]
            if state in {"done","failed"}:break
            time.sleep(.025)
        assert state == "done"
        reloaded=client.get("/v1/accounts/refresh?limit=20")
        assert reloaded.status_code==200 and reloaded.json()[0]["id"]==job_id
        assert "lease_token" not in reloaded.text
        assert inventory.calls == 1
        assert inventory.discovery_calls == 2
        snapshot=client.get("/v1/accounts").json()[0]
        assert "authorized G1" in snapshot["refresh_detail"]
        assert snapshot["identity_verified"] is False
    platform.catalog.reset_account_refresh_claims()
    job=platform.catalog.account_refresh_job(job_id)
    assert job["state"] == "done"
    assert platform.catalog.account_snapshots()[0]["account_ref"] == "alice.txt"


def test_account_refresh_rejects_unknown_ref_without_enqueuing(platform):
    from agent_platform.ports.errors import NotFoundError
    class Inventory:
        def discover(self): return []
        def refresh(self, account_ref): raise AssertionError("unknown account must not refresh")
    service=AccountService(platform.catalog,Inventory())
    try:
        service.request_refresh("../outside")
    except NotFoundError:
        pass
    else:
        raise AssertionError("unknown canonical ref must be rejected")
    assert platform.catalog.claim_account_refresh() is None


def test_stale_account_refresh_claim_cannot_overwrite_recovered_job(platform):
    first=platform.catalog.enqueue_account_refresh("alice.txt")
    old=platform.catalog.claim_account_refresh()
    assert old["id"] == first
    platform.catalog.reset_account_refresh_claims()
    new=platform.catalog.claim_account_refresh()
    assert new["id"] == first and new["lease_token"] != old["lease_token"]
    snapshot={"account_ref":"alice.txt","provider":"kaggle","state":"NEEDS_IDENTITY_VERIFICATION"}
    assert platform.catalog.finish_account_refresh(first,"alice.txt",old["lease_token"],snapshot) is False
    assert not any(row["account_ref"] == "alice.txt" for row in platform.catalog.account_snapshots())
    assert platform.catalog.finish_account_refresh(first,"alice.txt",new["lease_token"],snapshot) is True
    assert platform.catalog.account_refresh_job(first)["state"] == "done"
    assert "lease_token" not in AccountService(platform.catalog, type("I",(),{"discover":lambda self:[]})()).refresh_job(first)


def test_snapshot_rejects_non_boolean_identity_flags_and_unapproved_secret_text():
    base={"account_ref":"alice.txt","provider":"kaggle","state":"NEEDS_IDENTITY_VERIFICATION",
          "identity_verified":False,"credential_present":True}
    for mutation in (
        {"identity_verified":"false"},
        {"refresh_detail":"Bearer KGAT_fixture_secret"},
        {"required_action":"token=KGAT_fixture_secret"},
        {"alias":"KGAT_fixture_secret"},
        {"username":"Bearer KGAT_fixture_secret"},
    ):
        candidate={**base,**mutation}
        try:
            result=AccountService._safe_snapshot(candidate,"alice.txt")
        except ValueError:
            continue
        assert "KGAT" not in json.dumps(result)
        assert result.get("identity_verified") is False
        assert "refresh_detail" not in result and "required_action" not in result


def test_explicit_quota_refresh_returns_only_bounded_numeric_snapshot(tmp_path,monkeypatch):
    import base64
    from agent_platform.infrastructure import kaggle_quota
    payload=base64.urlsafe_b64encode(b'{"sub":"alice","anon":false}').decode().rstrip("=")
    cookie={"cookies":[
        {"name":"__Host-KAGGLEID","value":"fixture-session"},
        {"name":"CLIENT-TOKEN","value":"header."+payload+".sig"},
        {"name":"XSRF-TOKEN","value":"csrf-safe"},
        {"name":"sessionid","value":"secret-session"},
    ]}
    path=tmp_path/"session.json";path.write_text(json.dumps(cookie),encoding="utf-8")
    class Response:
        status=200
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):
            assert size==128001
            return json.dumps({"gpuQuota":{"timeUsed":"3600s","totalTimeAllowed":"7200s"},
                               "tpuQuota":{"timeUsed":"1800s","totalTimeAllowed":"3600s"}}).encode()
    class Opener:
        def open(self,request,timeout):
            assert request.full_url.endswith("GetAcceleratorQuotaStatistics")
            assert timeout==4.0 and request.get_header("Cookie")
            return Response()
    monkeypatch.setattr(kaggle_quota.urllib.request,"build_opener",lambda *handlers:Opener())
    snapshot=kaggle_quota._quota_child(str(path),"alice")
    assert snapshot=={"gpu":{"used_h":1.0,"remaining_h":1.0,"total_h":2.0},
                      "tpu":{"used_h":0.5,"remaining_h":0.5,"total_h":1.0}}
    assert "secret-session" not in json.dumps(snapshot)
    boundary=[]
    monkeypatch.setattr(kaggle_quota,"_bounded_child_call",lambda target,args,timeout:
        boundary.append((target,args,timeout)) or (True,snapshot))
    assert kaggle_quota.refresh_quota(path,"alice")==snapshot
    assert boundary[0][0].endswith(":_quota_child") and boundary[0][2]==8.0
    safe=AccountService._safe_snapshot({"account_ref":"alice.txt","provider":"kaggle",
        "state":"IDENTITY_VERIFIED","identity_verified":True,"credential_present":True,
        "quota":snapshot,"refresh_detail":"Kaggle accelerator quota snapshot refreshed"},"alice.txt")
    assert safe["quota"]==snapshot
    for bad in ({"gpu":{"used_h":True,"remaining_h":1.0,"total_h":2.0}},
                {"gpu":{"used_h":float("nan"),"remaining_h":0.0,"total_h":1.0}}):
        try:
            AccountService._safe_snapshot({"account_ref":"alice.txt","provider":"kaggle",
                "state":"IDENTITY_VERIFIED","identity_verified":True,"credential_present":True,"quota":bad},"alice.txt")
        except ValueError:pass
        else:raise AssertionError("unsafe quota projection should be rejected")
    redacted=AccountService._safe_snapshot({"account_ref":"alice.txt","provider":"kaggle",
        "state":"IDENTITY_VERIFIED","identity_verified":True,"credential_present":True,
        "quota":{"gpu":{"used_h":1.0,"remaining_h":1.0,"total_h":2.0,"secret":"cookie=leak"}}},"alice.txt")
    assert "secret" not in json.dumps(redacted)


def test_durable_account_refresh_persists_verified_quota_projection(platform):
    account={"account_ref":"alice.txt","provider":"kaggle","alias":"alice","username":"alice",
             "credential_present":True,"identity_verified":True,"state":"IDENTITY_VERIFIED"}
    class Inventory:
        def discover(self):return [account]
        def refresh(self,ref):
            assert ref=="alice.txt"
            return {**account,"quota":{"gpu":{"used_h":1.0,"remaining_h":1.0,"total_h":2.0}},
                    "refresh_detail":"Kaggle accelerator quota snapshot refreshed"}
    service=AccountService(platform.catalog,Inventory())
    service.discover_local()
    job_id=service.request_refresh("alice.txt")
    claimed=platform.catalog.claim_account_refresh()
    assert claimed and claimed["id"]==job_id
    service.process_job(claimed)
    saved=platform.catalog.account_snapshots()[0]
    assert saved["identity_verified"] is True
    assert saved["quota"]["gpu"]=={"used_h":1.0,"remaining_h":1.0,"total_h":2.0}
    assert saved["refresh_detail"]=="Kaggle accelerator quota snapshot refreshed"
    assert platform.catalog.account_refresh_job(job_id)["state"]=="done"


def test_failed_remote_refresh_keeps_safe_stale_snapshot_without_provider_error_text(platform):
    account={"account_ref":"alice.txt","provider":"kaggle","alias":"alice","username":"alice",
             "credential_present":True,"identity_verified":True,"state":"IDENTITY_VERIFIED",
             "quota":{"gpu":{"used_h":1.0,"remaining_h":1.0,"total_h":2.0}}}
    class Inventory:
        def discover(self):return [account]
        def refresh(self,ref):raise RuntimeError("Bearer KGAT_private-header")
    service=AccountService(platform.catalog,Inventory());service.discover_local()
    job_id=service.request_refresh("alice.txt");claimed=platform.catalog.claim_account_refresh()
    service.process_job(claimed)
    saved=next(item for item in platform.catalog.account_snapshots() if item["account_ref"]=="alice.txt")
    job=platform.catalog.account_refresh_job(job_id)
    assert job["state"]=="failed" and "KGAT" not in json.dumps(job)
    assert saved["quota_stale"] is True and saved["quota_error"]==job["error"]
    assert saved["quota"]["gpu"]["remaining_h"]==1.0


def test_local_alias_change_updates_display_without_rebinding_canonical_identity(platform):
    original={"account_ref":"alice.txt","provider":"kaggle","alias":"old-name","username":"same-user",
              "credential_present":True,"identity_verified":True,"state":"NEEDS_IDENTITY_VERIFICATION"}
    renamed={**original,"alias":"new-name"}
    platform.catalog.save_local_account_snapshot(original)
    platform.catalog.save_local_account_snapshot(renamed)
    saved=next(item for item in platform.catalog.account_snapshots() if item["account_ref"]=="alice.txt")
    assert saved["account_ref"] == "alice.txt"
    assert saved["alias"] == "new-name"
    assert saved["username"] == "same-user"
    assert saved["identity_verified"] is True


def test_changed_or_missing_credential_invalidates_cached_quota(platform):
    verified={"account_ref":"alice.txt","provider":"kaggle","alias":"alice","username":"alice",
        "credential_present":True,"identity_verified":True,"state":"IDENTITY_VERIFIED",
        "quota":{"gpu":{"used_h":1.0,"remaining_h":1.0,"total_h":2.0}}}
    platform.catalog.save_local_account_snapshot(verified)
    platform.catalog.save_local_account_snapshot({**verified,"identity_verified":False,"state":"NEEDS_IDENTITY_VERIFICATION"})
    snapshot=next(item for item in platform.catalog.account_snapshots() if item["account_ref"]=="alice.txt")
    assert "quota" not in snapshot and snapshot["quota_stale"] is True
    platform.catalog.save_local_account_snapshot({**verified,"credential_present":False})
    snapshot=next(item for item in platform.catalog.account_snapshots() if item["account_ref"]=="alice.txt")
    assert "quota" not in snapshot and snapshot["identity_verified"] is False


def test_malformed_registry_preserves_cached_snapshots_as_stale_without_breaking_platform(tmp_path, platform):
    (tmp_path / "accounts.json").write_text('{"accounts":', encoding="utf-8")
    inventory = LocalKaggleAccountInventory(tmp_path)
    service = AccountService(platform.catalog, inventory)
    cached = {"account_ref":"alice.txt","provider":"kaggle","alias":"Alice","username":"alice-user",
              "credential_present":True,"identity_verified":True,"state":"NEEDS_IDENTITY_VERIFICATION"}
    platform.catalog.save_local_account_snapshot(cached)
    assert service.discover_local()[0]["account_ref"] == "alice.txt"
    snapshot = next(row for row in service.list() if row["account_ref"] == "alice.txt")
    assert snapshot["stale"] is True
    assert snapshot["discovery_error"] == "The local Kaggle account registry is malformed JSON; repair accounts.json"
    assert service.discovery_status() == {"state":"error","error":snapshot["discovery_error"],"cached_accounts_stale":True}
    assert snapshot["identity_verified"] is True  # Preserve the last known evidence, mark it stale.
    assert platform.catalog.ping() is None


def test_invalid_registry_entry_surfaces_fixed_safe_error_and_keeps_last_snapshot(tmp_path, platform):
    (tmp_path / "accounts.json").write_text(json.dumps({"accounts":{"../leak.txt":{"alias":"safe"}}}), encoding="utf-8")
    inventory=LocalKaggleAccountInventory(tmp_path)
    service=AccountService(platform.catalog,inventory)
    platform.catalog.save_local_account_snapshot({"account_ref":"alice.txt","provider":"kaggle","alias":"Alice",
        "credential_present":True,"identity_verified":False,"state":"NEEDS_IDENTITY_VERIFICATION"})
    service.discover_local()
    snapshot=next(row for row in platform.catalog.account_snapshots() if row["account_ref"] == "alice.txt")
    assert snapshot["account_ref"] == "alice.txt" and snapshot["stale"] is True
    assert "invalid account entry" in snapshot["discovery_error"]
    assert "leak.txt" not in snapshot["discovery_error"]


def test_invalid_registered_identity_marks_snapshot_stale_without_aborting_discovery(tmp_path, platform):
    (tmp_path / "valid.txt").write_text("not read by discovery",encoding="utf-8")
    (tmp_path / "accounts.json").write_text(json.dumps({"accounts":{"valid.txt":{"alias":"safe","username":"Bearer KGAT_hidden"}}}),encoding="utf-8")
    service=AccountService(platform.catalog,LocalKaggleAccountInventory(tmp_path))
    platform.catalog.save_local_account_snapshot({"account_ref":"valid.txt","provider":"kaggle","alias":"previous",
        "credential_present":True,"identity_verified":False,"state":"NEEDS_IDENTITY_VERIFICATION"})
    service.discover_local()
    snapshot=next(row for row in service.list() if row["account_ref"] == "valid.txt")
    assert snapshot["stale"] is True
    assert snapshot["discovery_error"] == "Registered account metadata is invalid; repair its alias and username fields"
    assert "KGAT" not in json.dumps(snapshot)


def test_unknown_inventory_discovery_exception_is_safely_reported_without_startup_failure(platform):
    class BrokenInventory:
        def discover(self):raise RuntimeError("Bearer KGAT_dont-leak")
        def refresh(self,account_ref):raise AssertionError
    service=AccountService(platform.catalog,BrokenInventory())
    assert all(row.get("stale") is True for row in service.discover_local())
    assert service.discovery_status()["error"] == "Local account discovery failed; check accounts.json and its file permissions"


def test_kaggle_sdk_boundary_uses_exact_saved_identity_and_session_only():
    from types import SimpleNamespace
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient

    class Api:
        def __init__(self):
            self.rest_calls=[]
            self.output_payload={"files":[{"fileName":"out.csv","url":"https://storage.googleapis.com/valid"}],
                                 "log":"provider log","nextPageToken":"next"}
        def identity(self):return {"active":True,"username":"verified-user"}
        def save_kernel(self, request):
            return SimpleNamespace(ref=request.slug,url="https://kaggle.com/kernels/me/job",version_number=7,kernel_id="kern-7",error="",invalid_competition_sources=[])
        def rest_get(self, path, params):
            self.rest_calls.append((path,params))
            if path == "/kernels/pull":
                # The vendor projects `author` as a display name, never the account
                # handle, so an owner check must be satisfied from the canonical ref.
                return {"metadata":{"ref":f"{params['user_name']}/{params['kernel_slug']}",
                                    "author":"Verified User (display name)","isPrivate":True,
                                    "currentVersionNumber":7,"id":77},
                        "blob":{"slug":params["kernel_slug"],"source":"exact protected source"}}
            if path == "/kernels/status":
                return {"status":"complete","failureMessage":""}
            if path == "/kernels/output":
                return self.output_payload
            raise AssertionError(f"unexpected Kaggle read {path}")
        def cancel_kernel_session(self, request):
            self.cancel_request=request
    api=Api()
    client=KaggleSdkAccountClient("verified-user","secret-token",client=api)
    saved=client.save_kernel({"slug":"verified-user/unique-attempt-1","is_private":True,
                              "kernel_execution_type":"SAVE_AND_RUN_ALL"})
    assert saved["ref"] == "verified-user/unique-attempt-1" and saved["version_number"] == 7
    assert client.status("verified-user","unique-attempt-1",7)["status"] == "COMPLETE"
    recovered=client.get_kernel("verified-user","unique-attempt-1",7)
    assert recovered["ref"]=="verified-user/unique-attempt-1"
    assert recovered["author"]=="verified-user" and recovered["is_private"] is True
    assert recovered["version_number"]==7 and recovered["source"]=="exact protected source"
    assert recovered["kernel_id"]==77
    page=client.output_page("verified-user","unique-attempt-1",7,None)
    assert page["next_page_token"]=="next" and page["log"]=="provider log"
    assert page["files"]==[{"file_name":"out.csv","url":"https://storage.googleapis.com/valid"}]
    # Every read resolves the exact owner/slug through the declared REST endpoints
    # and never sends a version label: the provider rejects a label outright, which
    # is what made every slug-keyed read answer HTTP 404.
    assert [path for path,_ in api.rest_calls]==["/kernels/status","/kernels/pull","/kernels/output"]
    assert all(params.get("user_name")=="verified-user"
               and params.get("kernel_slug")=="unique-attempt-1" for _,params in api.rest_calls)
    assert all("version_label" not in params for _,params in api.rest_calls)
    assert dict(api.rest_calls)["/kernels/output"]["page_size"]=="100"
    assert client.output_page("verified-user","unique-attempt-1",7,"tok")["next_page_token"]=="next"
    assert dict(api.rest_calls)["/kernels/output"]=={"user_name":"verified-user",
        "kernel_slug":"unique-attempt-1","page_size":"100","page_token":"tok"}
    api.output_payload={"files":[{"fileName":"f"*256,"url":"https://storage.googleapis.com/valid"}],
                        "nextPageToken":""}
    try:client.output_page("verified-user","unique-attempt-1",7,None)
    except RuntimeError as exc:assert "invalid file record" in str(exc)
    else:raise AssertionError("oversized Kaggle output paths must be rejected, never silently truncated")
    api.output_payload={"files":[],"log":"x"*300_000,"nextPageToken":""}
    truncated=client.output_page("verified-user","unique-attempt-1",7,None)
    assert truncated["log_truncated"] is True
    assert len(truncated["log"].encode("utf-8"))<300_000
    api.output_payload={"files":[{"fileName":"out.csv","url":"https://storage.googleapis.com/valid"}],
                        "log":"provider log","nextPageToken":"next"}
    try:client.get_kernel("verified-user","unique-attempt-1",4)
    except RuntimeError as exc:assert "differs from the pinned version" in str(exc)
    else:raise AssertionError("an exact kernel read must refuse a version other than the pinned one")
    client.cancel_session(53)
    assert api.cancel_request.kernel_session_id == 53
    for invalid in (0,-1,True):
        try:client.cancel_session(invalid)
        except ValueError:pass
        else:raise AssertionError("Kaggle cancellation must require an exact positive session ID")
    try:client.status("other-user","unique-attempt-1",7)
    except ValueError:pass
    else:raise AssertionError("saved account identity cannot change for a run")
    try:client.save_kernel({"slug":"different-user/slug","is_private":True})
    except ValueError:pass
    else:raise AssertionError("kernel slug cannot select another account")
    client.close()


def test_kaggle_sdk_exact_kernel_read_refuses_incomplete_or_mismatched_metadata():
    from types import SimpleNamespace
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient

    base_meta={"ref":"verified-user/attempt","author":"Display Name","isPrivate":True,
               "currentVersionNumber":3,"id":11}
    base_blob={"slug":"attempt","source":"frozen notebook bytes"}

    class Api:
        def __init__(self):self.payload={"metadata":dict(base_meta),"blob":dict(base_blob)}
        def rest_get(self, path, params):
            assert path=="/kernels/pull"
            return self.payload
    api=Api();client=KaggleSdkAccountClient("verified-user","secret-token",client=api)
    # A display-name `author` is expected and must not defeat the owner check.
    assert client.get_kernel("verified-user","attempt",3)["author"]=="verified-user"
    refusals={
        "a foreign owner":{"metadata":{**base_meta,"ref":"someone-else/attempt"}},
        "a public kernel":{"metadata":{**base_meta,"isPrivate":False}},
        "no current version":{"metadata":{**base_meta,"currentVersionNumber":0}},
        "an empty source":{"blob":{**base_blob,"source":""}},
        "a mismatched blob slug":{"blob":{**base_blob,"slug":"other-slug"}},
        "absent metadata":{"metadata":None},
    }
    for label,patch in refusals.items():
        api.payload={"metadata":dict(base_meta),"blob":dict(base_blob)}
        api.payload.update(patch)
        try:client.get_kernel("verified-user","attempt",3)
        except RuntimeError:pass
        else:raise AssertionError(f"exact kernel read must refuse {label}")
    client.close()


def test_kaggle_sdk_rest_read_bounds_and_error_mapping():
    from types import SimpleNamespace
    from agent_platform.infrastructure import kaggle_sdk_client as sdk

    class Raw:
        def __init__(self,body):self._body=body
        def read(self,amount,decode_content=True):return self._body[:amount]
    class Response:
        def __init__(self,status,body):
            self.status_code=status;self.raw=Raw(body);self.closed=False
        def close(self):self.closed=True
    class Session:
        def __init__(self):
            self.prepared=[];self.closed=False
        def prepare_request(self,request):
            prepared=request.prepare()
            self.prepared.append(prepared);return prepared
        def close(self):self.closed=True

    def built(body,status=200,max_response_bytes=1024):
        client=sdk.KaggleSdkAccountClient("verified-user","secret-token",client=SimpleNamespace())
        session=Session();seen={}
        client._http=SimpleNamespace(_session=session)
        client._max_response_bytes=max_response_bytes
        def raw_send(prepared,**kwargs):
            seen["url"]=prepared.url;seen["method"]=prepared.method;seen["timeout"]=kwargs.get("timeout")
            return Response(status,body)
        client._raw_send=raw_send
        return client,session,seen

    client,session,seen=built(b'{"metadata":{}}')
    assert client._rest_read("/kernels/pull",{"user_name":"verified-user","kernel_slug":"attempt"})=={"metadata":{}}
    assert seen["method"]=="GET" and seen["url"].startswith("https://www.kaggle.com/api/v1/kernels/pull")
    assert "user_name=verified-user" in seen["url"] and "version_label" not in seen["url"]
    client.close()

    client,_,_=built(b"x"*4096)
    try:client._rest_read("/kernels/pull",{})
    except sdk.KaggleResponseLimitError:pass
    else:raise AssertionError("a read beyond the response bound must be refused")

    client,_,_=built(b'{"code":404,"message":"Not found"}',status=404)
    try:client._rest_read("/kernels/pull",{})
    except RuntimeError as exc:
        assert "HTTP 404" in str(exc) and "reconciled before retrying" in str(exc)
    else:raise AssertionError("an ambiguous read failure must not be silently accepted")

    client,_,_=built(b"")
    try:client._rest_read("/kernels/pull",{})
    except RuntimeError as exc:assert "empty payload" in str(exc)
    else:raise AssertionError("an empty read payload must be refused")

    client,_,_=built(b"not json")
    try:client._rest_read("/kernels/pull",{})
    except RuntimeError as exc:assert "unparsable" in str(exc)
    else:raise AssertionError("an unparsable read payload must be refused")

    client,_,_=built(b"[1,2,3]")
    try:client._rest_read("/kernels/pull",{})
    except RuntimeError as exc:assert "unexpected payload shape" in str(exc)
    else:raise AssertionError("a non-object read payload must be refused")


def test_kaggle_sdk_save_errors_and_inexact_responses_are_rejected():
    from types import SimpleNamespace
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient

    class Api:
        response=SimpleNamespace(ref="verified-user/attempt",version_number=4,error="",invalid_competition_sources=[])
        def save_kernel(self,request):return self.response
    api=Api();client=KaggleSdkAccountClient("verified-user","secret-token",client=api)
    try:
        api.response=SimpleNamespace(ref="verified-user/attempt",version_number=4,error="request rejected",invalid_competition_sources=[])
        try:client.save_kernel({"slug":"verified-user/attempt"})
        except RuntimeError as exc:assert "request rejected" not in str(exc)
        else:raise AssertionError("SDK error fields must not be discarded")
        api.response=SimpleNamespace(ref="verified-user/attempt",version_number=0,error="",invalid_competition_sources=[])
        try:client.save_kernel({"slug":"verified-user/attempt"})
        except RuntimeError:pass
        else:raise AssertionError("missing exact version must remain unresolved")
        api.response=SimpleNamespace(ref="verified-user/attempt",version_number=4,error="",invalid_tags=["private"])
        try:client.save_kernel({"slug":"verified-user/attempt"})
        except RuntimeError:pass
        else:raise AssertionError("invalid_tags response must not be discarded")
        api.response=SimpleNamespace(ref="verified-user/other",version_number=4,error="",invalid_tags=[])
        try:client.save_kernel({"slug":"verified-user/attempt"})
        except RuntimeError:pass
        else:raise AssertionError("response ref must match the unique requested attempt")
    finally:client.close()
    try:client.status("verified-user","attempt",4)
    except RuntimeError as exc:assert "closed" in str(exc)
    else:raise AssertionError("closed account client cannot be reused")


def test_kaggle_sdk_failure_keeps_only_safe_http_provenance(monkeypatch):
    from types import SimpleNamespace
    import agent_platform.infrastructure.kaggle_sdk_client as sdk

    class SecretError(RuntimeError):
        response=SimpleNamespace(status_code=403)
        def __str__(self):return "Authorization: Bearer KGAT_secret response-body-private-url"

    projected=sdk._safe_failure(SecretError())
    assert projected=={"http_status":403,"category":"permission_denied"}
    monkeypatch.setattr(sdk,"_bounded_child_call",lambda *args:(False,projected))
    client=sdk.KaggleSdkAccountClient("verified-user","secret-token",client=object())
    try:
        try:client._in_child("save_kernel",({},))
        except RuntimeError as exc:
            assert "HTTP 403 (permission_denied)" in str(exc)
            assert "KGAT_secret" not in str(exc) and "private-url" not in str(exc)
        else:raise AssertionError("an upstream status must remain a failed adapter call")
    finally:client.close()
    assert sdk._safe_failure(SecretError("opaque error"))=={"http_status":403,"category":"permission_denied"}
    assert sdk._safe_failure(RuntimeError("Bearer KGAT_hidden"))=="RuntimeError"


def test_kaggle_sdk_transport_is_account_bound_and_deadline_bounded():
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
    # The owning vendor session exists only on the direct path (the request
    # child or an explicit probe); an ordinary client owns no session at all.
    client=KaggleSdkAccountClient("verified-user","secret-token",connect_timeout=2,read_timeout=5,_direct=True)
    try:
        session=client._http._session
        assert session.trust_env is False
        from types import SimpleNamespace
        seen={}
        class FakeResponse:
            status_code=200
            headers={}
            raw=SimpleNamespace()
            def iter_content(self,chunk_size):return iter((b"{}",))
            def close(self):pass
        def send(request,**kwargs):
            seen.update(kwargs)
            return FakeResponse()
        from agent_platform.infrastructure.kaggle_sdk_client import _deadline_send
        response=_deadline_send(send,(2,5),10,4000)(object())
        assert isinstance(response,FakeResponse) and response._content==b"{}"
        assert (seen["timeout"]._connect==2 and seen["timeout"]._read==5
                and seen["timeout"].total==10 and seen["allow_redirects"] is False and seen["stream"] is True)
        assert "secret-token" not in repr(client._api)
    finally:
        client.close()


def test_ordinary_client_keeps_vendor_objects_out_of_the_parent_and_routes_exactly_once(monkeypatch):
    import agent_platform.infrastructure.kaggle_sdk_client as sdk

    calls=[]
    def fake_child(target,args,timeout):
        calls.append((target,args,timeout))
        return (True,{"ref":"verified-user/attempt"})
    monkeypatch.setattr(sdk,"_bounded_child_call",fake_child)
    import os
    client=sdk.KaggleSdkAccountClient("verified-user","secret-token",connect_timeout=2,read_timeout=5)
    assert client._http is None and client._api is None and client._raw_send is None
    # Credentials stay explicit call arguments: never ambient process state.
    assert "secret-token" not in os.environ.values()
    assert client.save_kernel({"slug":"attempt"})=={"ref":"verified-user/attempt"}
    assert len(calls)==1
    target,args,timeout=calls[0]
    assert target=="agent_platform.infrastructure.kaggle_sdk_client:_sdk_child_call"
    assert args[0]=="verified-user" and args[1]=="secret-token"
    assert args[2]=="save_kernel" and args[3]==({"slug":"attempt"},)
    assert args[4]==(2,5) and timeout==20.0
    client.close();client.close()
    try:client.save_kernel({"slug":"attempt"})
    except RuntimeError as exc:assert "closed" in str(exc)
    else:raise AssertionError("a closed ordinary client cannot route another request")
    assert len(calls)==1


def test_ordinary_parent_client_stays_inert_in_a_cold_process_under_concurrent_construction():
    """Concurrent coordinator threads must not race the vendor package import.

    The vendor import graph is process-global state, so this runs in a cold
    child interpreter: an audit hook records every vendor import attempt and
    sockets fail hard before any thread starts. A non-direct parent must import
    no vendor module, open no socket and raise nothing while constructing and
    closing clients from several threads.
    """
    import os
    import subprocess
    import sys
    import textwrap

    root=Path(__file__).resolve().parents[2]
    script=textwrap.dedent("""
        import json,socket,sys,threading
        attempts=[]
        def audit(event,args):
            if event=="import" and isinstance(args[0],str) and args[0].split(".")[0]=="kagglesdk":
                attempts.append(args[0])
        sys.addaudithook(audit)
        def refuse(*args,**kwargs):
            raise AssertionError("an ordinary parent client must not open a socket")
        socket.socket=refuse
        socket.create_connection=refuse
        from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
        built=[];errors=[]
        def build():
            try:
                for _ in range(3):
                    client=KaggleSdkAccountClient("verified-user","secret-token")
                    client.close()
                    built.append(1)
            except BaseException as exc:
                errors.append(type(exc).__name__+": "+str(exc)[:200])
        threads=[threading.Thread(target=build) for _ in range(6)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        print(json.dumps({"vendor_import_attempts":attempts,
                          "vendor_modules_loaded":sorted(m for m in sys.modules if m.split(".")[0]=="kagglesdk"),
                          "clients":len(built),"errors":errors}))
    """)
    completed=subprocess.run([sys.executable,"-c",script],cwd=root,capture_output=True,text=True,
                             timeout=180,env={**os.environ,"PYTHONPATH":str(root)})
    assert completed.returncode==0,completed.stderr
    payload=json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["errors"]==[]
    assert payload["clients"]==18
    assert payload["vendor_import_attempts"]==[]
    assert payload["vendor_modules_loaded"]==[]


def test_kaggle_sdk_boundary_rejects_missing_or_unpinned_sdk_before_any_vendor_import_or_request():
    """The pin is enforced from distribution metadata before credentials or I/O.

    Runs in a cold child interpreter: an audit hook records vendor imports,
    sockets fail hard, and the request router is replaced with a recorder.
    """
    import os
    import subprocess
    import sys
    import textwrap

    root=Path(__file__).resolve().parents[2]
    script=textwrap.dedent("""
        import importlib.metadata,json,socket,sys
        attempts=[]
        def audit(event,args):
            if event=="import" and isinstance(args[0],str) and args[0].split(".")[0]=="kagglesdk":
                attempts.append(args[0])
        sys.addaudithook(audit)
        def refuse(*args,**kwargs):
            raise AssertionError("the pinned-SDK check must not open a socket")
        socket.socket=refuse
        socket.create_connection=refuse
        original=importlib.metadata.version
        import agent_platform.infrastructure.kaggle_sdk_client as sdk
        routed=[]
        sdk._bounded_child_call=lambda *args,**kwargs: routed.append(args) or (True,{})
        report={}
        def fake_version(outcome):
            def version(distribution):
                if distribution!="kagglesdk":return original(distribution)
                if isinstance(outcome,BaseException):raise outcome
                return outcome
            return version
        for label,outcome in (("missing",importlib.metadata.PackageNotFoundError("kagglesdk")),
                              ("mismatch","0.1.30"),("unclean","0.1.30\\nKGAT_fixture"),
                              ("overlong","7"*4096)):
            importlib.metadata.version=fake_version(outcome)
            for direct in (False,True):
                try:
                    sdk.KaggleSdkAccountClient("verified-user","secret-token",_direct=direct)
                except sdk.KaggleSdkVersionError as exc:
                    report[label+"|direct="+str(direct)]=str(exc)
                else:
                    report[label+"|direct="+str(direct)]="ACCEPTED"
        importlib.metadata.version=original
        # The injected offline seam never reaches the vendor package, so it is exempt.
        seam=sdk.KaggleSdkAccountClient("verified-user","secret-token",client=object())
        seam.close()
        report["seam"]="accepted"
        report["routed_calls"]=routed
        report["vendor_import_attempts"]=attempts
        report["vendor_modules_loaded"]=sorted(m for m in sys.modules if m.split(".")[0]=="kagglesdk")
        print(json.dumps(report))
    """)
    completed=subprocess.run([sys.executable,"-c",script],cwd=root,capture_output=True,text=True,
                             timeout=180,env={**os.environ,"PYTHONPATH":str(root)})
    assert completed.returncode==0,completed.stderr
    payload=json.loads(completed.stdout.strip().splitlines()[-1])
    for label in ("missing","mismatch","unclean","overlong"):
        for direct in (False,True):
            message=payload[f"{label}|direct={direct}"]
            assert "requirements-platform.txt" in message and "kagglesdk==0.1.37" in message
            assert "\n" not in message and "\r" not in message and "KGAT_fixture" not in message
            assert "7777" not in message
    # The observed distribution is reported for a mismatch, and absence is stated plainly.
    assert "0.1.30" in payload["mismatch|direct=True"]
    assert "not installed" in payload["missing|direct=False"]
    assert "unreadable version metadata" in payload["unclean|direct=True"]
    assert "unreadable version metadata" in payload["overlong|direct=False"]
    assert payload["seam"]=="accepted"
    assert payload["routed_calls"]==[] and payload["vendor_import_attempts"]==[]
    assert payload["vendor_modules_loaded"]==[]


def test_unpinned_sdk_blocks_submission_before_the_launch_policy_reservation(tmp_path,monkeypatch):
    import importlib.metadata
    import pytest
    import agent_platform.infrastructure.kaggle_sdk_client as sdk
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv

    original=importlib.metadata.version
    def version(distribution):
        return "0.1.30" if distribution=="kagglesdk" else original(distribution)
    routed=[]
    def route(*args,**kwargs):
        routed.append(args)
        return (True,{"username":"alice","active":True})
    # Both request routers are replaced: this test must make no vendor request.
    real_router=sdk._bounded_child_call
    monkeypatch.setattr(adapter,"_bounded_child_call",route)
    monkeypatch.setattr(sdk,"_bounded_child_call",route)
    # A fail-hard external transport guard backs those stubs in this parent
    # process: a real HTTP transport here would fail offline instead of
    # contacting Kaggle. The patched send is proven sensitive first.
    import requests
    def refuse_send(*args,**kwargs):
        raise AssertionError("this test must not open a real external HTTP transport")
    monkeypatch.setattr(requests.Session,"send",refuse_send)
    with pytest.raises(AssertionError,match="real external HTTP transport"):
        requests.Session().send(requests.Request("GET","https://www.kaggle.com/api/v1/health").prepare())
    # A spawned request child starts a fresh interpreter, so the parent guard
    # above does not exist there -- that is the path the recorded incident took.
    # Guard the real child-creation boundary too, without creating any process.
    real_get_context=sdk.multiprocessing.get_context
    assert hasattr(real_get_context("spawn"),"Process")
    spawned=[]
    def refuse_spawn(*args,**kwargs):
        spawned.append(args)
        raise AssertionError("this test must not create a real Kaggle request child process")
    monkeypatch.setattr(sdk.multiprocessing,"get_context",refuse_spawn)
    # The captured real router is intercepted at process creation, so the exact
    # path the incident took now fails offline instead of spawning a child.
    with pytest.raises(AssertionError,match="real Kaggle request child"):
        real_router("agent_platform.infrastructure.kaggle_sdk_client:_direct_probe",
                    ("alice","KGAT_fixture","identity"),5.0)
    spawned.clear()  # the real-router probe is not an attempt by the tested paths
    class Gate:
        def __init__(self):self.authorized=[];self.released=[]
        def status(self):return {"enabled":True}
        def authorize(self,*args,**kwargs):self.authorized.append((args,kwargs));return {"max_runtime_seconds":60}
        def release_proven_unsent(self,*args):self.released.append(args)
    gate=Gate()
    env=KaggleNotebookEnv(tmp_path,lambda ref:None,lambda ref:{"api_token":"KGAT_fixture"},
                          remote_launch_enabled=True,launch_gate=gate)
    env._handle=lambda handle:{"adapter":"kaggle-v1","run_id":"run_"+"a"*32,"account_ref":"alice.txt",
        "username":"alice","slug":"alice/ailab-"+"a"*32,"version":None}
    monkeypatch.setattr(importlib.metadata,"version",version)
    with pytest.raises(RuntimeError) as refused:
        env.submit("opaque")
    assert "kagglesdk==0.1.37" in str(refused.value)
    # No policy reservation, no allowance release and no upstream request happened.
    assert gate.authorized==[] and gate.released==[] and routed==[]
    # With the pinned distribution back, the same path routes its first request:
    # the pin blocks an unsupported environment, it is not an over-block.
    monkeypatch.setattr(importlib.metadata,"version",original)
    pinned=sdk.KaggleSdkAccountClient("alice","KGAT_fixture")
    try:assert pinned.identity()=={"username":"alice","active":True}
    finally:pinned.close()
    assert [entry[0] for entry in routed]==["agent_platform.infrastructure.kaggle_sdk_client:_sdk_child_call"]
    assert [entry[1][2] for entry in routed]==["identity"]
    # No real child process was created by either tested path; the only entry the
    # spawn guard ever saw was the deliberate sensitivity probe, already reset.
    assert spawned==[]


def test_kaggle_save_failure_provenance_carries_only_allowlisted_names(monkeypatch):
    from types import SimpleNamespace
    import pytest
    import agent_platform.infrastructure.kaggle_sdk_client as sdk

    secret="KGAT_save-secret-notebook-body"
    marker="upstream-rejection-marker"
    class Api:
        response=None
        def save_kernel(self,request):return self.response
    api=Api();client=sdk.KaggleSdkAccountClient("verified-user","secret-token",client=api)
    try:
        api.response=SimpleNamespace(ref="verified-user/attempt",version_number=4,
            error=f"{marker} {secret}",invalid_tags=[f"private {secret}"])
        with pytest.raises(sdk.KaggleSaveFailure) as rejected:
            client.save_kernel({"slug":"verified-user/attempt"})
        assert rejected.value.category=="save_request_rejected"
        assert rejected.value.fields==("error","invalid_tags")
        assert secret not in str(rejected.value) and marker not in str(rejected.value)
        api.response=SimpleNamespace(ref="verified-user/other",version_number=4,error="")
        with pytest.raises(sdk.KaggleSaveFailure) as unverified:
            client.save_kernel({"slug":"verified-user/attempt"})
        assert (unverified.value.category,unverified.value.fields)==("save_response_unverified",())
        # A forged category or a smuggled field name cannot widen the projection.
        forged=sdk.KaggleSaveFailure("made_up",(secret,"invalid_tags"))
        assert (forged.category,forged.fields)==("save_failed_unclassified",("invalid_tags",))
        assert sdk._safe_failure(rejected.value)=={"category":"save_request_rejected","stage":"save_kernel",
                                                  "fields":["error","invalid_tags"]}
        assert sdk._safe_failure(sdk.KaggleSdkVersionError(secret))=={"category":"sdk_version_mismatch",
                                                                     "stage":"sdk_boundary"}
        assert sdk._safe_failure(RuntimeError(secret))=="RuntimeError"
        monkeypatch.setattr(sdk,"_bounded_child_call",lambda *args:(False,sdk._safe_failure(rejected.value)))
        with pytest.raises(RuntimeError) as relayed:
            client._in_child("save_kernel",({},))
        text=str(relayed.value)
        assert "save_kernel (save_request_rejected; fields: error, invalid_tags)" in text
        assert secret not in text and "no replay was attempted" in text
        # An unknown stage or category stays generic instead of inventing provenance.
        monkeypatch.setattr(sdk,"_bounded_child_call",
            lambda *args:(False,{"category":"save_request_rejected","stage":"not_save","fields":["invalid_tags"]}))
        with pytest.raises(RuntimeError) as generic:
            client._in_child("save_kernel",({},))
        assert "fields:" not in str(generic.value) and "HTTP" not in str(generic.value)
        monkeypatch.setattr(sdk,"_bounded_child_call",
            lambda *args:(False,{"category":"save_response_unverified","stage":"save_kernel",
                                 "fields":[secret,"invalid_tags"]}))
        with pytest.raises(RuntimeError) as filtered:
            client._in_child("save_kernel",({},))
        assert secret not in str(filtered.value) and "invalid_tags" in str(filtered.value)
    finally:client.close()


def test_missing_sdk_does_not_block_local_startup_or_cached_account_reads(tmp_path,monkeypatch):
    """Only the real vendor boundary is gated; local/cached paths never need the SDK."""
    import importlib.metadata
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings

    original=importlib.metadata.version
    def version(distribution):
        if distribution=="kagglesdk":raise importlib.metadata.PackageNotFoundError(distribution)
        return original(distribution)
    class EmptyInventory:
        def discover(self):return []
        def refresh(self,account_ref):raise AssertionError("cached reads must not refresh accounts")
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args,**kwargs:EmptyInventory())
    monkeypatch.setattr(importlib.metadata,"version",version)
    app=Platform(Settings(catalog_path=tmp_path/"catalog.sqlite3"))
    app.initialize()
    try:
        assert app.accounts.discover_local()==[]
        with TestClient(create_app(platform=app),base_url="http://127.0.0.1",client=("127.0.0.1",50000)) as client:
            response=client.get("/v1/accounts")
            assert response.status_code==200 and response.json()==[]
    finally:app.close()


def test_kaggle_sdk_http_response_byte_limit_is_enforced_before_json_parse():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    import requests
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleResponseLimitError, _deadline_send

    class Handler(BaseHTTPRequestHandler):
        mode="slow"
        def do_GET(self):
            body=b"x"*4096
            self.send_response(200);self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    server=HTTPServer(("127.0.0.1",0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    session=requests.Session();session.trust_env=False
    try:
        request=requests.Request("GET",f"http://127.0.0.1:{server.server_port}/").prepare()
        try:_deadline_send(session.send,(1,.1),1,1024)(request)
        except KaggleResponseLimitError as exc:assert "byte limit" in str(exc)
        else:raise AssertionError("oversized response must be rejected before parsing")
    finally:
        session.close();server.shutdown();thread.join(timeout=2);server.server_close()


def test_kaggle_sdk_hard_deadline_interrupts_slow_headers_and_body():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleResponseLimitError, _bounded_child_call
    from threading import Event
    reached=Event()
    class Handler(BaseHTTPRequestHandler):
        mode="fast"
        def do_GET(self):
            reached.set()
            if self.mode=="fast":
                self.send_response(200);self.send_header("Content-Length","2");self.end_headers();self.wfile.write(b"ok");return
            if self.mode=="headers":
                self.wfile.write(b"HTTP/1.1 200 OK\r\n");self.wfile.flush()
                header=b"Content-Length: 1\r\n\r\n"
                for byte in header:
                    try:self.wfile.write(bytes([byte]));self.wfile.flush()
                    except OSError:return
                    time.sleep(.3)
            else:
                self.send_response(200);self.send_header("Content-Length","200");self.end_headers()
                for _ in range(200):
                    try:self.wfile.write(b"x");self.wfile.flush()
                    except OSError:return
                    time.sleep(.035)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        url=f"http://127.0.0.1:{server.server_port}/"
        # Positive control only: the whole-operation cap here also covers the
        # Windows cold spawn plus the child's requests import, so it uses the
        # production client's 20s default instead of the interrupt caps below.
        assert _bounded_child_call("agent_platform.tests.sdk_child_fixtures:slow_local_http_request",(url,),20)==(True,"ok")
        for mode in ("headers","body"):
            Handler.mode=mode;reached.clear();started=time.monotonic()
            try:_bounded_child_call("agent_platform.tests.sdk_child_fixtures:slow_local_http_request",(url,),6)
            except KaggleResponseLimitError:pass
            else:raise AssertionError(f"slow {mode} response must be interrupted")
            assert reached.wait(.25),f"slow {mode} fixture was never reached before the process deadline"
            assert time.monotonic()-started<7.5
    finally:
        server.shutdown();thread.join(timeout=2);server.server_close()


def test_kaggle_sdk_child_exit_without_receipt_is_bounded_and_cleaned():
    import multiprocessing
    import time
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleResponseLimitError, _bounded_child_call
    before={child.pid for child in multiprocessing.active_children()}
    started=time.monotonic()
    try:_bounded_child_call("agent_platform.tests.sdk_child_fixtures:exit_without_receipt",(),2)
    except KaggleResponseLimitError as exc:assert "without a response" in str(exc)
    else:raise AssertionError("worker exit without a receipt must be reported as ambiguous")
    assert time.monotonic()-started<2.5
    assert not [child for child in multiprocessing.active_children() if child.pid not in before and child.name=="ailab-kaggle-request"]


def test_private_kaggle_package_is_pinned_safe_copy_with_four_protected_cells(tmp_path):
    import hashlib
    import zipfile
    from agent_platform.execution.bundle import create_bundle, load_verified
    from agent_platform.infrastructure.kaggle_bundle import build_private_package

    root=Path(__file__).resolve().parents[2]
    run_id="run_"+"a"*32
    source=root/"agent_platform"/"workloads"/"training_linear.py"
    spec={"recipe":"training.linear_synthetic","provider":"kaggle","target_runtime":{"provider":"kaggle","python":"3.12"},"source_path":"agent_platform/workloads/training_linear.py",
          "source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),"workspace_id":"ws_fixture",
          "experiment_id":"exp_fixture","notebook_type":"TRAINING","task_subtype":"Training",
          "config":{"seed":17,"steps":20},"evaluation":{"schema":"synthetic_mse","version":"1",
          "metric":"mse","direction":"minimize","dataset":"synthetic","split":"held-out",
          "scope":"one point","seed":17,"synthetic_data_policy":"synthetic only"}}
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=root)
    original=(bundle/"manifest.json").read_bytes()
    package=build_private_package(bundle,digest,"verified-user",run_id)
    assert package["slug"]=="verified-user/ailab-"+"a"*32
    assert package["private"] is True and package["manifest_sha256"]==digest
    notebook=json.loads(package["text"])
    assert ["".join(cell["source"]) for cell in notebook["cells"]]
    assert len(notebook["cells"])==4
    assert [cell["metadata"]["tags"][1] for cell in notebook["cells"]]==["config","install","run","result"]
    assert notebook["metadata"]["ailab_archive_sha256"]==package["archive_sha256"]
    assert all("KGAT_" not in "".join(cell["source"]) for cell in notebook["cells"])
    assert hashlib.sha256(package["archive_bytes"]).hexdigest()==package["archive_sha256"]
    with zipfile.ZipFile(io.BytesIO(package["archive_bytes"])) as archive:
        names=set(archive.namelist())
        assert {"manifest.json","workload.py","notebook.ipynb","config.json"}.issubset(names)
        assert all(not any(token in name.casefold() for token in ("accounts.json",".env","cookie","token")) for name in names)
        assert all(not name.startswith("/") and ".." not in Path(name).parts for name in names)
    # Exercise the actual four generated cells from an extracted deployment
    # copy, with the repository unavailable to the executed notebook.
    namespace={}
    notebook_root=tmp_path/"remote-workspace"
    for cell in notebook["cells"]:
        code="".join(cell["source"]).replace("/kaggle/working/ailab_bundle",str(notebook_root).replace("\\","/"))
        exec(compile(code,f"<protected-{cell['id']}>","exec"),namespace)
    assert namespace["RESULT"]["terminal_outcome"]=="SUCCEEDED"
    assert namespace["RESULT"]["run_id"]==run_id
    assert (bundle/"manifest.json").read_bytes()==original
    assert load_verified(bundle,digest)["run_id"]==run_id


def test_kaggle_notebook_env_pins_account_and_disabled_gate_prevents_credentials_or_network(tmp_path):
    import hashlib
    import pytest
    from agent_platform.execution.bundle import create_bundle
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv

    root=Path(__file__).resolve().parents[2]
    run_id="run_"+"b"*32
    source=root/"agent_platform"/"workloads"/"training_linear.py"
    spec={"recipe":"training.linear_synthetic","provider":"kaggle","target_runtime":{"provider":"kaggle","python":"3.12"},"source_path":"agent_platform/workloads/training_linear.py",
          "source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),"workspace_id":"ws_fixture",
          "experiment_id":"exp_fixture","notebook_type":"TRAINING","task_subtype":"Training",
          "config":{"seed":17,"steps":20},"evaluation":{"schema":"synthetic_mse","version":"1",
          "metric":"mse","direction":"minimize","dataset":"synthetic","split":"held-out",
          "scope":"one point","seed":17,"synthetic_data_policy":"synthetic only"}}
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=root)
    account={"account_ref":"alice.txt","provider":"kaggle","username":"alice","identity_verified":True}
    credential_calls=[]
    env=KaggleNotebookEnv(tmp_path/"packages",lambda ref:account if ref=="alice.txt" else None,
        lambda ref:credential_calls.append(ref) or {"verified_username":"alice","api_token":"KGAT_fixture"})
    handle=env.prepare(str(bundle),run_id,digest,{"account_ref":"alice.txt","account_username":"alice"})
    value=json.loads(handle)
    assert value["adapter"]=="kaggle-v1" and value["slug"]=="alice/ailab-"+"b"*32
    assert value["version"] is None and value["session_id"] is None
    assert "KGAT_" not in handle and "KGAT_" not in Path(value["package_path"]).read_text(encoding="utf-8")
    with pytest.raises(RuntimeError,match="disabled until the owner"):
        env.submit(handle)
    assert credential_calls==[]
    mismatch=KaggleNotebookEnv(tmp_path/"packages-2",lambda ref:{**account,"username":"bob"},
        lambda ref:credential_calls.append(ref) or {})
    with pytest.raises(RuntimeError,match="metadata does not match"):
        mismatch.prepare(str(bundle),run_id,digest,{"account_ref":"alice.txt","account_username":"alice"})
    assert credential_calls==[]


def test_kaggle_lost_save_response_recovers_only_exact_private_slug_and_sidecar_receipt(tmp_path):
    import hashlib
    import json
    from agent_platform.execution.bundle import create_bundle
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv

    root=Path(__file__).resolve().parents[2]
    run_id="run_"+"c"*32
    source=root/"agent_platform"/"workloads"/"training_linear.py"
    spec={"recipe":"training.linear_synthetic","provider":"kaggle","target_runtime":{"provider":"kaggle","python":"3.12"},"source_path":"agent_platform/workloads/training_linear.py",
          "source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),"workspace_id":"ws_fixture",
          "experiment_id":"exp_fixture","notebook_type":"TRAINING","task_subtype":"Training",
          "config":{"seed":17,"steps":20},"evaluation":{"schema":"synthetic_mse","version":"1",
          "metric":"mse","direction":"minimize","dataset":"synthetic","split":"held-out",
          "scope":"one point","seed":17,"synthetic_data_policy":"synthetic only"}}
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=root)
    account={"account_ref":"alice.txt","provider":"kaggle","username":"alice","identity_verified":True}
    calls=[]
    class ReadOnlyClient:
        def identity(self):return {"active":True,"username":"alice"}
        def get_kernel(self,username,slug,version=None):
            calls.append(("get",username,slug,version))
            handle_value=json.loads(prepared_handle)
            return {"ref":f"{username}/{slug}","author":username,"is_private":True,
                    "version_number":1,"kernel_id":91,
                    "source":Path(handle_value["package_path"]).read_text(encoding="utf-8")}
        def status(self,username,slug,version):
            calls.append(("status",username,slug,version))
            return {"status":"RUNNING"}
        def close(self):pass
    cookie=tmp_path/"session.json";cookie.write_text("fixture",encoding="utf-8")
    env=KaggleNotebookEnv(tmp_path/"packages",lambda ref:account,
        lambda ref:{"api_token":"KGAT_fixture","cookie_file":str(cookie)},client_factory=lambda *args:ReadOnlyClient())
    prepared_handle=env.prepare(str(bundle),run_id,digest,{"account_ref":"alice.txt","account_username":"alice"})
    # No provider receipt is present, as if SAVE_AND_RUN_ALL succeeded but its
    # response was lost before the coordinator could persist the returned handle.
    intent_path=Path(json.loads(prepared_handle)["package_path"]).parent/"intent.json"
    assert not intent_path.with_name("receipt.json").exists()
    # Emulate an acknowledged provider submission whose app-side SAVE response
    # was lost under the old title convention (`AILab <last-eight-id>`).
    old_handle=json.loads(prepared_handle);old_handle["new_title"]=None
    old_intent=json.loads(intent_path.read_text(encoding="utf-8"));old_intent.pop("intent_sha256")
    old_intent["new_title"]=None
    old_intent["intent_sha256"]=hashlib.sha256(json.dumps(old_intent,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
    intent_path.write_text(json.dumps(old_intent,sort_keys=True,separators=(",",":")),encoding="utf-8")
    prepared_handle=json.dumps(old_handle,sort_keys=True,separators=(",",":"))
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from unittest.mock import patch
    exact_view={"kernel_id":91,"script_version_id":215678890,"kernel_session_id":354410823,
        "version":1,"status":"RUNNING","files":[]}
    with patch.object(adapter,"_bounded_child_call",return_value=(True,exact_view)):
        observation=env.inspect(prepared_handle)
    assert observation.state=="RUNNING"
    assert calls==[("get","alice","ailab-"+run_id[-8:],None)]
    receipt=json.loads(intent_path.with_name("receipt.json").read_text(encoding="utf-8"))
    assert receipt["version"]==1 and receipt["kernel_id"]==91
    assert receipt["script_version_id"]==215678890 and receipt["session_id"]==354410823
    assert receipt["actual_ref"]=="alice/ailab-"+run_id[-8:]
    # The original prepared handle is still valid after a crash window because
    # mutable provider IDs live in the verified receipt sidecar.
    hydrated=env._handle(prepared_handle)
    assert hydrated["version"]==1 and hydrated["kernel_id"]==91
    assert hydrated["script_version_id"]==215678890 and hydrated["session_id"]==354410823


def test_kaggle_recovery_normalizes_only_cell_source_representation():
    import json
    from agent_platform.infrastructure.kaggle_notebook_env import _same_notebook_source
    original={"cells":[{"cell_type":"code","source":["print('fixed')\n"],"metadata":{"execution_count":1}}],
              "metadata":{"format":1},"nbformat":4}
    kaggle={"cells":[{"cell_type":"code","source":"print('fixed')\n","metadata":{"execution_count":1}}],
            "metadata":{"format":1},"nbformat":4}
    assert _same_notebook_source(json.dumps(original),json.dumps(kaggle))
    for changed in (
        {"cells":[{"cell_type":"code","source":"print('fixed')\n","metadata":{"execution_count":True}}],"metadata":{"format":1},"nbformat":4},
        {"cells":[{"cell_type":"code","source":"print('fixed')\n","metadata":{"execution_count":1}}],"metadata":{"format":1.0},"nbformat":4},
        {"cells":[{"cell_type":"code","source":"print('changed')\n","metadata":{"execution_count":1}}],"metadata":{"format":1},"nbformat":4},
    ):
        assert not _same_notebook_source(json.dumps(original),json.dumps(changed))
    assert not _same_notebook_source('{"cells":[],"cells":[],"metadata":{},"nbformat":4}',
                                     '{"cells":[],"metadata":{},"nbformat":4}')
    assert not _same_notebook_source('{"cells":[],"metadata":{"x":NaN},"nbformat":4}',
                                     '{"cells":[],"metadata":{"x":NaN},"nbformat":4}')


def test_kaggle_output_projection_ignores_nonoutput_without_size_but_rejects_incomplete_output():
    import pytest
    from agent_platform.infrastructure.kaggle_notebook_env import _project_exact_output_files
    identity={"kernelId":12,"kernelSessionId":34}
    nonoutput={**identity,"name":"__init__.py","fullPath":"ailab_bundle/workloads/__init__.py",
               "contentLength":None,"downloadUrl":None}
    output={**identity,"name":"result.json","fullPath":"ailab_bundle/output/result.json",
            "contentLength":2,"downloadUrl":"https://www.kaggleusercontent.com/output"}
    assert _project_exact_output_files([nonoutput,output],12,34)==[{
        "name":"result.json","full_path":"ailab_bundle/output/result.json",
        "url":"https://www.kaggleusercontent.com/output","size":2,"file_type":""}]
    with pytest.raises(RuntimeError,match="metadata is invalid"):
        _project_exact_output_files([{**output,"contentLength":None}],12,34)
    with pytest.raises(RuntimeError,match="not bound to the exact"):
        _project_exact_output_files([{**output,"kernelSessionId":35}],12,34)


def test_kaggle_submit_enriches_exact_session_from_account_bound_resolver(tmp_path, monkeypatch):
    import hashlib
    import json
    from agent_platform.execution.bundle import create_bundle
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv

    root=Path(__file__).resolve().parents[2]
    run_id="run_"+"d"*32
    source=root/"agent_platform"/"workloads"/"training_linear.py"
    spec={"recipe":"training.linear_synthetic","provider":"kaggle","target_runtime":{"provider":"kaggle","python":"3.12"},
          "source_path":"agent_platform/workloads/training_linear.py","source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),
          "workspace_id":"ws_fixture","experiment_id":"exp_fixture","notebook_type":"TRAINING","task_subtype":"Training",
          "config":{"seed":17,"steps":20},"evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse",
          "direction":"minimize","dataset":"synthetic","split":"held-out","scope":"one point","seed":17,
          "synthetic_data_policy":"synthetic only"}}
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=root)
    cookie=tmp_path/"session.json";cookie.write_text("fixture",encoding="utf-8")
    account={"account_ref":"alice.txt","provider":"kaggle","username":"alice","identity_verified":True}
    credential={"api_token":"KGAT_fixture","cookie_file":str(cookie)}
    calls=[]
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def save_kernel(self,request):
            calls.append(("save",request["slug"],request["new_title"],request["kernel_type"],request["language"]))
            return {"version_number":7,"kernel_id":91,"ref":"alice/ailab-"+"d"*32}
        def close(self):pass
    class Gate:
        def status(self):return {"enabled":True}
        def authorize(self,*args,**kwargs):return {"max_runtime_seconds":60}
        def release_proven_unsent(self,*args):raise AssertionError("the successful save must retain its reservation")
        def custom_context(self,*args,**kwargs):return None
    resolved={"kernel_id":91,"kernel_version_number":7,"script_version_id":7123,"kernel_session_id":812}
    monkeypatch.setattr(adapter,"_bounded_child_call",lambda target,args,timeout:
        calls.append((target,args,timeout)) or (True,resolved))
    env=KaggleNotebookEnv(tmp_path/"packages",lambda ref:account,lambda ref:credential,
        remote_launch_enabled=True,client_factory=lambda *args:Client(),launch_gate=Gate())
    handle=env.prepare(str(bundle),run_id,digest,{"account_ref":"alice.txt","account_username":"alice"})
    receipt=env.submit(handle)
    value=json.loads(receipt.handle)
    assert value["version"]==7 and value["kernel_id"]==91 and value["session_id"]==812
    assert calls[0]==("save","alice/ailab-"+"d"*32,"ailab-"+"d"*32,"notebook","python")
    resolver_call=[entry for entry in calls if isinstance(entry,tuple) and entry and entry[0]=="agent_platform.infrastructure.kaggle_notebook_env:_resolve_exact_session"]
    assert resolver_call==[("agent_platform.infrastructure.kaggle_notebook_env:_resolve_exact_session",
        (str(cookie),"alice","alice/ailab-"+"d"*32,7),5)]
    saved=json.loads((Path(value["package_path"]).parent/"receipt.json").read_text(encoding="utf-8"))
    assert saved["version"]==7 and saved["kernel_id"]==91 and saved["session_id"]==812


def test_kaggle_cancel_is_safe_after_launch_policy_is_disabled_and_missing_session_is_not_sent(tmp_path):
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    from agent_platform.ports.notebook_env import MonitorPolicy
    calls=[]
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def cancel_session(self,session_id):calls.append(session_id)
        def close(self):pass
    env=KaggleNotebookEnv(tmp_path,lambda ref:None,lambda ref:{"api_token":"fixture"},
                          remote_launch_enabled=False,client_factory=lambda *args:Client())
    value={"adapter":"kaggle-v1","attempt_id":"a","run_id":"run_x","account_ref":"alice.txt",
           "username":"alice","slug":"alice/ailab-"+"a"*32,"session_id":None}
    env._handle=lambda handle:dict(value)
    env.monitor_policy=lambda handle:MonitorPolicy(detached=True,initial_poll_seconds=3,maximum_poll_seconds=30)
    first=env.request_cancel("opaque")
    assert first.not_sent is True and not first.acknowledged and calls==[]
    value["session_id"]=91
    acknowledged=env.request_cancel("opaque")
    assert acknowledged.acknowledged and not acknowledged.terminal_confirmed and calls==[91]
    assert env.monitor_policy("opaque").detached


def test_kaggle_log_replay_uses_local_offset_without_fabricating_upstream_page_token(tmp_path):
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    calls=[]
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def download_output(self,url,*,max_bytes):
            calls.append((url,max_bytes))
            return "same\nsame\ncafé\nlast".encode()
        def close(self):pass
    cookie=tmp_path/"cookie.json";cookie.write_text("fixture",encoding="utf-8")
    env=KaggleNotebookEnv(tmp_path,lambda ref:None,
        lambda ref:{"api_token":"fixture","cookie_file":str(cookie)},client_factory=lambda *args:Client())
    env._handle=lambda raw:{"adapter":"kaggle-v1","run_id":"run_"+"a"*32,
        "slug":"alice/ailab-"+"a"*32,"actual_ref":"alice/ailab-"+"a"*32,
        "version":7,"script_version_id":72,"kernel_id":73,"session_id":74,
        "username":"alice","account_ref":"alice.txt"}
    snapshot={"status":"COMPLETE","kernel_id":73,"script_version_id":72,"kernel_session_id":74,
        "files":[{"full_path":"ailab_bundle/output/runner.log","name":"runner.log","url":"https://www.kaggleusercontent.com/log","size":20,"file_type":""}]}
    from unittest.mock import patch
    with patch.object(adapter,"_bounded_child_call",return_value=(True,snapshot)):
        first=env.pull_logs("opaque","",2,final=True)
        second=env.pull_logs("opaque",first.next_cursor,2,final=True)
    assert [entry["text"] for entry in first.entries]==["same","same"]
    assert [entry["text"] for entry in second.entries]==["café","last"]
    assert first.next_cursor.split(":",1)[0]==str(len("same\nsame\n".encode()))
    assert second.next_cursor.split(":",1)[0]==str(len("same\nsame\ncafé\nlast".encode()))
    assert not first.gap and not second.has_more
    assert calls==[("https://www.kaggleusercontent.com/log",1_000_000)]*2


def test_kaggle_log_generation_reports_real_ids_only_after_the_handle_is_confirmed(tmp_path):
    # Until a launch is positively reconciled the durable handle carries no version and
    # no session, so the log generation must say exactly that instead of implying that
    # output exists; a confirmed handle must name the exact version and session it reads.
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    cookie=tmp_path/"cookie.json";cookie.write_text("fixture",encoding="utf-8")
    reads=[]
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def session_logs(self,session_id):
            reads.append(session_id)
            return [{"stream_name":"stdout","time":1.0,"data":"hello\n"},
                    {"stream_name":"stderr","time":2.0,"data":"boom\n"}]
        def close(self):pass
    env=KaggleNotebookEnv(tmp_path,lambda ref:None,
        lambda ref:{"api_token":"fixture","cookie_file":str(cookie)},client_factory=lambda *args:Client())
    ref="alice/ailab-"+"a"*32
    value={"adapter":"kaggle-v1","run_id":"run_"+"a"*32,"slug":ref,"actual_ref":ref,
           "username":"alice","account_ref":"alice.txt"}
    env._handle=lambda raw:dict(value)
    unrecovered=env.pull_logs("opaque","",10,final=False)
    assert unrecovered.generation==f"{ref}:vNone:sNone"
    assert unrecovered.entries==() and not unrecovered.has_more and not unrecovered.gap
    assert reads==[],"an unreconciled launch must not be asked for logs at all"
    value.update(version=1,script_version_id=72,kernel_id=73,session_id=74)
    confirmed=env.pull_logs("opaque","",10,final=False)
    assert confirmed.generation==f"{ref}:v1:s74"
    assert reads==[74]
    assert [(entry["text"],entry["level"]) for entry in confirmed.entries]==[("hello\n","INFO"),
                                                                           ("boom\n","ERROR")]


def test_kaggle_log_snapshot_cursor_handles_partial_utf8_and_rotation(tmp_path):
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    from unittest.mock import patch
    cookie=tmp_path/"cookie.json";cookie.write_text("fixture",encoding="utf-8")
    body={"raw":b"one\ncaf\xc3","status":"RUNNING"}
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def download_output(self,url,*,max_bytes):return body["raw"]
        def close(self):pass
    env=KaggleNotebookEnv(tmp_path,lambda ref:None,lambda ref:{"api_token":"fixture","cookie_file":str(cookie)},client_factory=lambda *args:Client())
    env._handle=lambda _raw:{"adapter":"kaggle-v1","run_id":"run_"+"a"*32,"slug":"alice/ailab-"+"a"*32,
        "actual_ref":"alice/ailab-"+"a"*32,"version":7,"script_version_id":72,"kernel_id":73,
        "session_id":74,"username":"alice","account_ref":"alice.txt"}
    def snapshot(*_args):return {"status":body["status"],"kernel_id":73,"script_version_id":72,"kernel_session_id":74,
        "files":[{"full_path":"ailab_bundle/output/runner.log","name":"runner.log","url":"https://www.kaggleusercontent.com/log","size":len(body["raw"]),"file_type":""}]}
    with patch.object(adapter,"_bounded_child_call",side_effect=lambda *a,**k:(True,snapshot())):
        first=env.pull_logs("opaque","",10,final=False)
        assert [entry["text"] for entry in first.entries]==["one"]
        assert first.next_cursor.split(":",1)[0]=="4" and not first.gap
        body["raw"]=b"one\ncaf\xc3\xa9\n"
        second=env.pull_logs("opaque",first.next_cursor,10,final=False)
        assert [entry["text"] for entry in second.entries]==["café"]
        assert not second.gap
        # A rewritten/truncated replay snapshot is signaled and starts a new
        # local generation from its beginning rather than fabricating a token.
        body["raw"]=b"new\n"
        rotated=env.pull_logs("opaque",second.next_cursor,10,final=False)
        assert rotated.gap and [entry["text"] for entry in rotated.entries]==["new"]


def test_kaggle_session_log_json_replay_preserves_duplicates_and_uses_local_cursor(tmp_path):
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    records=[{"stream_name":"stdout","time":1.0,"data":"same"},
             {"stream_name":"stdout","time":1.0,"data":"same"},
             {"stream_name":"stderr","time":2.0,"data":"café"}]
    class Client:
        def __init__(self):self.reads=[]
        def identity(self):return {"active":True,"username":"alice"}
        def session_logs(self,session_id):self.reads.append(session_id);return list(records)
        def close(self):pass
    client=Client();cookie=tmp_path/"cookie.json";cookie.write_text("fixture",encoding="utf-8")
    env=KaggleNotebookEnv(tmp_path,lambda _ref:None,
        lambda _ref:{"api_token":"fixture","cookie_file":str(cookie)},client_factory=lambda *_args:client)
    env._handle=lambda _raw:{"adapter":"kaggle-v1","run_id":"run_"+"a"*32,
        "slug":"alice/ailab-"+"a"*32,"actual_ref":"alice/ailab-"+"a"*32,
        "version":1,"script_version_id":92,"kernel_id":93,"session_id":94,
        "username":"alice","account_ref":"alice.txt"}
    first=env.pull_logs("opaque","",2,final=False)
    second=env.pull_logs("opaque",first.next_cursor,2,final=False)
    assert [item["text"] for item in first.entries]==["same","same"]
    assert [item["text"] for item in second.entries]==["café"]
    assert [item["level"] for item in second.entries]==["ERROR"]
    assert client.reads==[94,94] and not first.gap and not second.gap
    records[0]={"stream_name":"stdout","time":1.0,"data":"changed"}
    rotated=env.pull_logs("opaque",second.next_cursor,10,final=False)
    assert rotated.gap and [item["text"] for item in rotated.entries]==["changed","same","café"]


def test_kaggle_session_log_parser_accepts_json_and_sse_but_bounds_both():
    from agent_platform.infrastructure.kaggle_sdk_client import _parse_session_logs, KaggleResponseLimitError
    import pytest
    raw=b'[{"stream_name":"stdout","time":1,"data":"again"},{"stream_name":"stdout","time":1,"data":"again"}]'
    parsed=_parse_session_logs(raw,"application/json")
    assert [item["data"] for item in parsed]==["again","again"]
    sse=b'data: {"stream_name":"stderr","time":2,"data":"bad"}\n\n'
    assert _parse_session_logs(sse,"text/event-stream")[0]["stream_name"]=="stderr"
    with pytest.raises(RuntimeError):_parse_session_logs(b'[{"stream_name":"stdout","time":true,"data":"x"}]',"application/json")
    with pytest.raises(KaggleResponseLimitError):_parse_session_logs(b" "*1_000_001,"application/json")


def test_kaggle_sdk_session_log_route_is_fixed_and_account_bound():
    from types import SimpleNamespace
    from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
    payload=b'[{"stream_name":"stdout","time":1,"data":"safe"}]'
    class Response:
        status_code=200
        headers={"Content-Type":"application/json","Content-Length":str(len(payload))}
        raw=SimpleNamespace(_fp=SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=None))))
        def iter_content(self,chunk_size):yield payload
        def close(self):pass
    class Session:
        def prepare_request(self,request):self.request=request;return request
        def send(self,request,**kwargs):
            assert request.url=="https://www.kaggle.com/api/v1/kernels/sessions/94/logs/stream"
            assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
            return Response()
        def close(self):pass
    session=Session();client=KaggleSdkAccountClient("alice","fixture",client=object())
    client._http=SimpleNamespace(_session=session);client._raw_send=session.send
    assert client.session_logs(94)==[{"stream_name":"stdout","time":1.0,"data":"safe"}]
    client.close()


def test_kaggle_open_log_stream_returns_small_flushed_sse_before_eof(monkeypatch):
    """A real HTTP stream must not wait for a 4 KiB chunk or EOF."""
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import requests
    import agent_platform.infrastructure.kaggle_sdk_client as sdk

    reached=[]
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            reached.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            frame=b'data: {"stream_name":"stdout","time":1,"data":"early"}\n\n'
            self.wfile.write(f"{len(frame):X}\r\n".encode()+frame+b"\r\n")
            self.wfile.flush()
            time.sleep(1.6)  # deliberately keep the response open beyond read timeout
        def log_message(self, *_args):
            pass

    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setattr(sdk,"KAGGLE_LOGS_BASE_URL",f"http://127.0.0.1:{server.server_port}/api/v1")
    client=sdk.KaggleSdkAccountClient("alice","fixture",client=object())
    session=requests.Session();session.trust_env=False
    client._http=type("Http",(),{"_session":session})()
    client._raw_send=session.send
    client._timeout=(1.0,0.35)
    client._operation_timeout=2.5
    started=time.monotonic()
    try:
        result=client.session_logs(94)
        elapsed=time.monotonic()-started
        assert reached==["/api/v1/kernels/sessions/94/logs/stream"]
        assert result==[{"stream_name":"stdout","time":1.0,"data":"early"}]
        assert elapsed < 1.5, f"stream waited too long for EOF: {elapsed:.2f}s"
    finally:
        client.close();server.shutdown();server.server_close();thread.join(timeout=1)


def test_kaggle_checkpoint_collection_requires_exact_stopped_session_and_valid_pins(tmp_path,monkeypatch):
    import hashlib,sys
    from agent_platform.execution.bundle import create_bundle,load_verified
    from agent_platform.execution.runner import _context,_load_workload
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    from agent_platform.ports.notebook_env import RunObservation
    run_id="run_"+"a"*32;project=Path(__file__).resolve().parents[2]
    source=project/"agent_platform"/"workloads"/"training_linear.py"
    runtime=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    spec={"recipe":"training.linear_synthetic","source_path":"agent_platform/workloads/training_linear.py",
          "source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),"provider":"kaggle",
          "target_runtime":{"provider":"kaggle","python":runtime},"config":{"seed":17,"steps":10},
          "evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
              "dataset":"synthetic","split":"held-out","scope":"checkpoint fixture","seed":17,
              "synthetic_data_policy":"synthetic only"},"preflight":False,"timeout_seconds":60,"max_output_bytes":1_000_000}
    bundle,manifest_sha=create_bundle(tmp_path/"bundles",run_id,spec,project_root=project)
    manifest=load_verified(bundle,manifest_sha);output=tmp_path/"generated-output";output.mkdir()
    context=_context(bundle,manifest,output);context["config"]={**manifest["config"],"steps":5}
    _load_workload(bundle).run(context);checkpoint=(output/"checkpoint.json").read_bytes()
    cookie=tmp_path/"cookie.json";cookie.write_text("fixture",encoding="utf-8")
    class Client:
        def identity(self):return {"active":True,"username":"alice"}
        def download_output(self,url,*,max_bytes):assert url=="https://www.kaggleusercontent.com/checkpoint" and len(checkpoint)<=max_bytes;return checkpoint
        def close(self):pass
    snapshot={"status":"CANCELLED","kernel_id":93,"script_version_id":92,"kernel_session_id":94,
        "files":[{"full_path":"ailab_bundle/output/checkpoint.json","name":"checkpoint.json",
                  "url":"https://www.kaggleusercontent.com/checkpoint","size":len(checkpoint),"file_type":""}]}
    monkeypatch.setattr(adapter,"_bounded_remote_call",lambda *_args,**_kwargs:snapshot)
    env=KaggleNotebookEnv(tmp_path/"packages",lambda _ref:None,
        lambda _ref:{"api_token":"fixture","cookie_file":str(cookie)},client_factory=lambda *_args:Client())
    handle={"adapter":"kaggle-v1","attempt_id":"attempt","run_id":run_id,"account_ref":"alice.txt","username":"alice",
        "slug":"alice/ailab-"+"a"*32,"actual_ref":"alice/ailab-"+"a"*32,"version":1,
        "script_version_id":92,"kernel_id":93,"session_id":94,"bundle_ref":str(bundle),"manifest_sha256":manifest_sha,
        "package_path":str(tmp_path/"unused.ipynb")}
    env._handle=lambda _raw:dict(handle);env.inspect=lambda _raw:RunObservation("CANCELLED",__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    accepted=env.collect_checkpoint("opaque")
    assert accepted and accepted["kind"]=="checkpoint" and accepted["path"]=="output/checkpoint.json"
    assert hashlib.sha256((bundle/"output"/"checkpoint.json").read_bytes()).hexdigest()==accepted["sha256"]
    (bundle/"output"/"checkpoint.json").unlink()
    bad=json.loads(checkpoint);bad["state"]["code_sha256"]="0"*64
    bad["sha256"]=hashlib.sha256(json.dumps(bad["state"],sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
    broken=json.dumps(bad,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    class BadClient(Client):
        def download_output(self,url,*,max_bytes):return broken
    env.client_factory=lambda *_args:BadClient()
    import pytest
    with pytest.raises(RuntimeError,match="pinned code/data/evaluation"):
        env.collect_checkpoint("opaque")
    assert not (bundle/"output"/"checkpoint.json").exists()


def test_kaggle_collector_output_path_rejects_symlink_escape(tmp_path):
    from agent_platform.infrastructure.kaggle_notebook_env import _safe_output_path
    import pytest
    root=tmp_path/"bundle";outside=tmp_path/"outside";root.mkdir();outside.mkdir()
    try:(root/"output").symlink_to(outside,target_is_directory=True)
    except OSError as exc:pytest.skip(f"Windows symlink creation is unavailable: {type(exc).__name__}")
    with pytest.raises(ValueError,match="symlink or junction"):_safe_output_path(root,"output/checkpoint.json",create_parent=True)
    (root/"output").unlink();(root/"output").mkdir();(root/"output"/"nested").symlink_to(outside,target_is_directory=True)
    with pytest.raises(ValueError,match="symlinks or junctions"):_safe_output_path(root,"output/nested/file.txt",create_parent=True)


def test_exact_remote_view_uses_only_matching_terminal_history_after_session_404(tmp_path,monkeypatch):
    import web_session
    from agent_platform.infrastructure import kaggle_notebook_env as adapter
    from agent_platform.infrastructure.kaggle_notebook_env import _read_exact_remote_view
    monkeypatch.setattr(web_session,"identify_user",lambda _path:"alice")

    def fixture(status):
        run={"id":74,"kernelId":73,"kernelVersionNumber":7,"status":status}
        view={"currentVersionNumber":7,"kernel":{
            "id":73,"author":{"userName":"alice"},"isPrivate":True,"slug":"bundle"},
            "kernelRun":run,"outputFiles":[]}
        return {"kernel_id":73,"kernel_version_number":7,"script_version_id":72,
                "kernel_session_id":74,"status":status,"_view":view}

    monkeypatch.setattr(adapter,"_resolve_exact_session",lambda *a,**kw:fixture("COMPLETE"))
    monkeypatch.setattr(adapter,"_api_i_read",lambda *a,**kw:(_ for _ in ()).throw(RuntimeError("Kaggle exact status returned HTTP 404")))
    complete=_read_exact_remote_view(tmp_path/"cookie","alice","alice/bundle",7,73)
    assert complete["status"]==complete["history_status"]=="COMPLETE"

    monkeypatch.setattr(adapter,"_resolve_exact_session",lambda *a,**kw:fixture("RUNNING"))
    import pytest
    with pytest.raises(RuntimeError,match="HTTP 404"):
        _read_exact_remote_view(tmp_path/"cookie","alice","alice/bundle",7,73)

    history=fixture("RUNNING")
    history["_view"]["kernelRun"]["status"]="COMPLETE"
    monkeypatch.setattr(adapter,"_resolve_exact_session",lambda *a,**kw:history)
    with pytest.raises(RuntimeError,match="HTTP 404"):
        _read_exact_remote_view(tmp_path/"cookie","alice","alice/bundle",7,73)


def test_mcp_exposes_exact_default_platform_tool_set():
    from agent_platform.apps.mcp.server import mcp
    assert {tool.name for tool in mcp._tool_manager.list_tools()} == {
        "workspace_list","request_submit","run_list","run_get","run_cancel","account_list","account_refresh"
    }


def test_cli_accounts_list_and_refresh_use_shared_api(monkeypatch, tmp_path, capsys):
    from agent_platform.apps.cli import __main__ as cli
    calls=[]
    monkeypatch.setattr(cli.ApiClient,"call",lambda self,method,path,body=None,**kwargs: calls.append((method,path,body)) or {"id":"ar_test"})
    root=Path(__file__).resolve().parents[2]
    assert cli.main(["--json","--project",str(root),"accounts","list"]) == 0
    assert cli.main(["--json","--project",str(root),"accounts","refresh","alice.txt"]) == 0
    assert calls == [("GET","/v1/accounts",None),("POST","/v1/accounts/refresh",{"account_ref":"alice.txt"})]
    assert '"id": "ar_test"' in capsys.readouterr().out


def test_g1_gate_is_off_until_explicit_enable_and_reserves_one_synthetic_cpu_attempt(tmp_path):
    import json
    import hashlib
    import pytest
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate
    from agent_platform.execution.bundle import create_bundle

    project=tmp_path/"project";project.mkdir()
    runtime=tmp_path/"runtime"
    workload=project/"agent_platform"/"workloads";workload.mkdir(parents=True)
    source_path=Path(__file__).resolve().parents[1]/"workloads"/"training_linear.py"
    (workload/"training_linear.py").write_bytes(source_path.read_bytes())
    execution=project/"agent_platform"/"execution";execution.mkdir()
    for name in ("__init__.py","bundle.py","runner.py","supervisor.py"):
        original=Path(__file__).resolve().parents[1]/"execution"/name
        (execution/name).write_bytes(b"" if name=="__init__.py" else original.read_bytes())
    (project/"accounts.json").write_text(json.dumps({"accounts":{"owner.txt":{"username":"owner"}}}),encoding="utf-8")
    (project/"owner.txt").write_text("KGAT_"+"x"*32,encoding="utf-8")
    gate=KaggleLaunchGate(runtime,project)
    assert gate.status()["enabled"] is False
    credential=gate.credential("owner.txt","owner")
    assert credential["api_token"].startswith("KGAT_")
    gate.record_verified_identity("owner.txt","owner",credential["api_token"],"owner",True)
    policy=gate.configure("owner.txt","owner",enable=True,launch_authorized=True,max_runs=1,max_runtime_seconds=600,max_package_bytes=900_000,target_python="3.12")
    assert policy["ready"] is False and "api_token" not in policy
    # This reservation test begins after a separately verified runtime probe.
    policy=json.loads(gate.path.read_text(encoding="utf-8"))
    policy.update(runtime_probe_run_id="run_"+"0"*32,runtime_probe_manifest_sha256="b"*64)
    profile={"account_ref":"owner.txt","username":"owner","python":"3.12","version":1,
        "requested_slug":"owner/ailab-"+"0"*32,"kernel_slug":"owner/ailab-"+"0"*32,
        "actual_ref":"owner/ailab-"+"0"*32,"kernel_id":"91","script_version_id":91,"session_id":92,"source_sha256":"a"*64,
        "run_id":policy["runtime_probe_run_id"],"manifest_sha256":"b"*64,"result_sha256":"c"*64}
    gate._atomic_json(gate.path,policy)
    gate._atomic_json(runtime/"kaggle-runtime-profile.json",profile)
    assert gate.status()["ready"] is True, gate.status()
    run_id="run_"+"1"*32
    spec={"recipe":"training.linear_synthetic","provider":"kaggle","target_runtime":{"provider":"kaggle","python":"3.12"},"source_path":"agent_platform/workloads/training_linear.py",
          "source_sha256":hashlib.sha256(source_path.read_bytes()).hexdigest(),"workspace_id":"ws_test","experiment_id":"exp_test",
          "notebook_type":"TRAINING","task_subtype":"Training","config":{"steps":100,"seed":17,"step_delay_seconds":0.5},
          "evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
                         "dataset":"synthetic","split":"held-out","scope":"one point","seed":17,
          "synthetic_data_policy":"synthetic only"},"preflight":True,"timeout_seconds":600,"max_output_bytes":1_000_000}
    bundle,_=create_bundle(tmp_path/"bundle",run_id,spec,project_root=project)
    manifest=json.loads((bundle/"manifest.json").read_text(encoding="utf-8"))
    gate.authorize("owner.txt","owner",run_id,1000,manifest)
    assert gate.status()["ready"] is False
    with pytest.raises(RuntimeError,match="allowance is consumed"):
        gate.authorize("owner.txt","owner","run_"+"2"*32,1000,manifest)
    with pytest.raises(RuntimeError,match="synthetic training"):
        gate.authorize("owner.txt","owner","run_"+"3"*32,1000,{**manifest,"inputs":{"kind":"file"}})


def test_g1_runtime_discovery_is_one_exact_probe_before_normal_runtime_pinning(tmp_path):
    import hashlib
    import json
    import pytest
    from agent_platform.execution.bundle import create_bundle
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate

    project=tmp_path/"project";project.mkdir()
    runtime=tmp_path/"runtime"
    workload=project/"agent_platform"/"workloads";workload.mkdir(parents=True)
    source_path=Path(__file__).resolve().parents[1]/"workloads"/"training_linear.py"
    (workload/"training_linear.py").write_bytes(source_path.read_bytes())
    execution=project/"agent_platform"/"execution";execution.mkdir()
    for name in ("__init__.py","bundle.py","runner.py","supervisor.py"):
        original=Path(__file__).resolve().parents[1]/"execution"/name
        (execution/name).write_bytes(b"" if name=="__init__.py" else original.read_bytes())
    (project/"accounts.json").write_text(json.dumps({"accounts":{"owner.txt":{"username":"owner"}}}),encoding="utf-8")
    token="KGAT_"+"x"*32;(project/"owner.txt").write_text(token,encoding="utf-8")
    gate=KaggleLaunchGate(runtime,project)
    gate.record_verified_identity("owner.txt","owner",token,"owner",True)
    policy=gate.configure("owner.txt","owner",enable=True,launch_authorized=True,max_runs=1,
                          max_runtime_seconds=60,max_package_bytes=1_000_000,target_python="discover")
    assert policy["ready"] is True and policy["remaining_runs"]==1
    run_id="run_"+"e"*32
    spec={"recipe":"training.linear_synthetic","provider":"kaggle",
          "target_runtime":{"provider":"kaggle","python":"discover","mode":"runtime_probe"},
          "source_path":"agent_platform/workloads/training_linear.py","source_sha256":hashlib.sha256(source_path.read_bytes()).hexdigest(),
          "workspace_id":"ws_test","experiment_id":"exp_test","notebook_type":"TRAINING","task_subtype":"Training",
          "config":{"steps":20,"seed":17},"evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse",
          "direction":"minimize","dataset":"synthetic","split":"held-out","scope":"one point","seed":17,
          "synthetic_data_policy":"synthetic only"},"timeout_seconds":60,"preflight":True,"max_output_bytes":1_000_000}
    bundle,digest=create_bundle(tmp_path/"bundle",run_id,spec,project_root=project)
    manifest=json.loads((bundle/"manifest.json").read_text(encoding="utf-8"))
    gate.authorize("owner.txt","owner",run_id,900_000,manifest,digest)
    assert gate.status()["remaining_runs"]==0
    restarted=KaggleLaunchGate(runtime,project)
    with pytest.raises(RuntimeError,match="one-time runtime diagnostic"):
        restarted.authorize("owner.txt","owner","run_"+"f"*32,900_000,manifest,digest)

    result={"run_id":run_id,"terminal_outcome":"SUCCEEDED","source_ref":manifest["source"]["sha256"],
        "evaluation":manifest["evaluation"],"evaluation_ref":manifest["evaluation_sha256"],
        "result_schema":manifest["result_schema"],"preflight":"PASSED","measurements":{"mse":1.25},
        "environment":{"python":"3.11.9","device":"cpu"}}
    handle={"account_ref":"owner.txt","username":"owner","slug":"owner/ailab-"+run_id[4:],
            "actual_ref":"owner/ailab-"+run_id[-8:],"version":1,"kernel_id":123,
            "script_version_id":124,"session_id":125,"receipt_source_sha256":"d"*64}
    result_hash="a"*64
    pinned=restarted.record_runtime_probe("owner.txt","owner",run_id,manifest,digest,result,handle,result_hash)
    assert pinned=={"target_python":"3.11.9","run_id":run_id,"version":1}
    assert restarted.status()["target_python"]=="3.11.9"
    assert restarted.status()["remaining_runs"]==0
    profile=json.loads((runtime/"kaggle-runtime-profile.json").read_text(encoding="utf-8"))
    assert {key:profile[key] for key in ("account_ref","username","python","requested_slug","kernel_slug","actual_ref","kernel_id","version","script_version_id","session_id","source_sha256","manifest_sha256","result_sha256")}=={
        "account_ref":"owner.txt","username":"owner","python":"3.11.9","requested_slug":handle["slug"],
        "kernel_slug":handle["actual_ref"],"actual_ref":handle["actual_ref"],
        "kernel_id":"123","version":1,"script_version_id":124,"session_id":125,"source_sha256":manifest["source"]["sha256"],
        "manifest_sha256":digest,"result_sha256":result_hash}

    normal_run="run_"+"1"*32
    normal_spec={**spec,"target_runtime":{"provider":"kaggle","python":"3.11.9"}}
    normal_bundle,_=create_bundle(tmp_path/"normal",normal_run,normal_spec,project_root=project)
    normal_manifest=json.loads((normal_bundle/"manifest.json").read_text(encoding="utf-8"))
    with pytest.raises(RuntimeError,match="allowance is consumed"):
        restarted.authorize("owner.txt","owner",normal_run,900_000,normal_manifest,"b"*64)
    assert restarted.status()["remaining_runs"]==0
    assert token not in (runtime/"kaggle-runtime-profile.json").read_text(encoding="utf-8")


def test_g1_gate_malformed_policy_or_identity_fails_closed(tmp_path):
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate
    runtime=tmp_path/"runtime";project=tmp_path/"project";project.mkdir()
    gate=KaggleLaunchGate(runtime,project)
    for raw in ("[]","null","false","1",'"policy"','{}','{"max_runs":null}','{"max_runs":"two"}'):
        gate.path.parent.mkdir(parents=True,exist_ok=True)
        gate.path.write_text(raw,encoding="utf-8")
        assert gate.status()["enabled"] is False
    gate.configure("owner.txt","owner",enable=False)
    identity=runtime/"kaggle-verified-identity.json"
    for raw in ("[]","null","false","1",'"identity"','{}'):
        identity.write_text(raw,encoding="utf-8")
    assert gate.status()["identity_verified"] is False


def test_g1_gate_requires_both_enable_and_launch_authorization_flags(tmp_path):
    import pytest
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate
    gate=KaggleLaunchGate(tmp_path/"runtime",tmp_path/"project")
    for values in ({"enable":True,"launch_authorized":False},{"enable":False,"launch_authorized":True}):
        with pytest.raises(ValueError,match="both explicit"):
            gate.configure("owner.txt","owner",target_python="discover",max_runs=1,
                           max_runtime_seconds=60,max_package_bytes=1_000_000,**values)
    assert gate.status()["configured"] is False


def test_cli_exposes_only_explicit_gated_provider_account_selector():
    from agent_platform.apps.cli.__main__ import parser
    parsed=parser().parse_args(["run","start","exp_fixture","--provider","kaggle","--account-ref","owner.txt",
                                "--steps","20","--seed","17","--preflight"])
    assert parsed.provider=="kaggle" and parsed.account_ref=="owner.txt"
    assert parsed.steps==20 and parsed.seed==17 and parsed.preflight is True


def test_saved_identity_proof_is_used_only_while_the_exact_token_file_matches(tmp_path):
    import json
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate
    from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory

    project=tmp_path/"project";project.mkdir()
    runtime=tmp_path/"runtime"
    token="KGAT_"+"a"*32
    (project/"accounts.json").write_text(json.dumps({"accounts":{"one.txt":{"alias":"one","username":"owner"}}}),encoding="utf-8")
    (project/"one.txt").write_text(token,encoding="utf-8")
    gate=KaggleLaunchGate(runtime,project)
    gate.record_verified_identity("one.txt","owner",token,"owner",True)
    inventory=LocalKaggleAccountInventory(project,identity_proof=gate.identity_verified)
    saved=inventory.discover()[0]
    assert saved["identity_verified"] is True
    assert saved["state"]=="IDENTITY_VERIFIED"
    (project/"one.txt").write_text("KGAT_"+"b"*32,encoding="utf-8")
    changed=inventory.discover()[0]
    assert changed["identity_verified"] is False
    assert changed["state"]=="NEEDS_IDENTITY_VERIFICATION"


def test_inventory_exposes_launch_capability_only_for_verified_account_with_ready_local_gate(tmp_path):
    from agent_platform.infrastructure.kaggle_account_inventory import LocalKaggleAccountInventory

    (tmp_path/"owner.txt").write_text("KGAT_fixture_secret",encoding="utf-8")
    (tmp_path/"accounts.json").write_text(json.dumps({"accounts":{"owner.txt":{"username":"owner"}}}),encoding="utf-8")
    inventory=LocalKaggleAccountInventory(tmp_path,identity_proof=lambda ref,user:True,
        launch_readiness=lambda ref:ref=="owner.txt")
    ready=inventory.discover()[0]
    assert ready["identity_verified"] is True
    assert ready["capabilities"]["remote_execution"]=="AVAILABLE"
    assert "fixture_secret" not in json.dumps(ready)

    unverified=LocalKaggleAccountInventory(tmp_path,identity_proof=lambda ref,user:False,
        launch_readiness=lambda ref:True).discover()[0]
    assert unverified["capabilities"]["remote_execution"]=="DISABLED_UNTIL_G1"


def test_default_account_root_keeps_legacy_project_resolution_and_rejects_escapes(tmp_path):
    import pytest
    from agent_platform.apps.bootstrap import build_kaggle_gate

    project=tmp_path/"project";project.mkdir()
    token="KGAT_"+"f"*32
    (project/"accounts.json").write_text(json.dumps({"accounts":{
        "owner.txt":{"username":"owner","cookie_file":"../outside.json"},
        "other.txt":{"username":"someone-else"}}}),encoding="utf-8")
    (project/"owner.txt").write_text(token,encoding="utf-8")
    (tmp_path/"outside.json").write_text('{"cookies":[]}',encoding="utf-8")

    gate=build_kaggle_gate(project,project/"state"/"catalog.sqlite3")
    # No configured root: the registry and credential root stay the project root.
    assert gate.project_root==project.resolve()
    assert gate.account_root==project.resolve()
    assert gate.runtime_dir==(project/"state").resolve()
    assert gate.credential("owner.txt","owner")["api_token"]==token
    with pytest.raises(RuntimeError,match="does not match"):
        gate.credential("other.txt","owner")
    # A cookie reference that resolves outside the account root is dropped, never returned.
    assert "cookie_file" not in gate.credential("owner.txt","owner")
    with pytest.raises(RuntimeError) as mismatch:
        gate.credential("owner.txt","intruder")
    assert token not in str(mismatch.value) and "KGAT_" not in str(mismatch.value)


def test_platform_resolves_configured_account_root_for_gate_inventory_and_cached_api(tmp_path, monkeypatch):
    import pytest
    from fastapi.testclient import TestClient
    from agent_platform.apps.api.main import create_app
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings

    project=Path(__file__).resolve().parents[2]
    accounts=tmp_path/"owner-accounts";(accounts/"cookies").mkdir(parents=True)
    token="KGAT_"+"e"*32
    (accounts/"accounts.json").write_text(json.dumps({"accounts":{"iyppxm.txt":{
        "alias":"iyppxm","username":"iyppmx","cookie_file":"cookies/iyppmx.json"}}}),encoding="utf-8")
    (accounts/"iyppxm.txt").write_text(token,encoding="utf-8")
    (accounts/"cookies"/"iyppmx.json").write_text('{"cookies":[]}',encoding="utf-8")

    settings=Settings(catalog_path=tmp_path/"owner-state"/"catalog.sqlite3",kaggle_account_root=accounts)
    platform=Platform(settings)
    try:
        # Source bundles keep the project root; only the account root moved.
        assert platform.project_root==project.resolve()
        assert platform.kaggle_account_root==accounts.resolve()
        assert platform.kaggle_gate.project_root==project.resolve()
        assert platform.kaggle_gate.account_root==accounts.resolve()
        assert platform.accounts.inventory.root==accounts.resolve()
        # Both consumers resolve the same configured owner root. Nothing here may
        # assume what a developer's own project tree contains: a legitimate
        # ignored legacy registry at the project root must not fail this test,
        # and this test never reads or writes someone's real registry.
        assert platform.kaggle_gate.account_root==platform.accounts.inventory.root
        platform.kaggle_gate.record_verified_identity("iyppxm.txt","iyppmx",token,"iyppmx",True)
        platform.initialize()
        credential=platform.kaggle_gate.credential("iyppxm.txt","iyppmx")
        assert credential["api_token"]==token
        assert credential["cookie_file"]==str((accounts/"cookies"/"iyppmx.json").resolve())
        granted=platform.accounts.list()
        assert [(row["account_ref"],row["username"],row["alias"],row["state"]) for row in granted]==[
            ("iyppxm.txt","iyppmx","iyppxm","IDENTITY_VERIFIED")]
        assert granted[0]["capabilities"]["remote_execution"]=="DISABLED_UNTIL_G1"
        assert granted[0]["required_action"]=="Smoke launch remains disabled until separately authorized"

        def unexpected_call(*_args,**_kwargs):
            raise AssertionError("a cached account GET must not read credentials or contact the provider")
        monkeypatch.setattr(platform.kaggle_gate,"credential",unexpected_call)
        monkeypatch.setattr(platform.accounts.inventory,"discover",unexpected_call)
        with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",
                        client=("127.0.0.1",54321)) as http:
            response=http.get("/v1/accounts")
        assert response.status_code==200,response.text
        assert [(row["account_ref"],row["username"]) for row in response.json()]==[("iyppxm.txt","iyppmx")]
        assert token not in response.text and "KGAT_" not in response.text
        assert str(accounts) not in response.text and "iyppmx.json" not in response.text
    finally:
        if platform._initialized:platform.close()


def test_owner_gate_configure_status_and_verify_share_the_configured_account_root(tmp_path, monkeypatch):
    import pytest
    import agent_platform.infrastructure.kaggle_sdk_client as sdk
    from agent_platform.apps.bootstrap import configure_kaggle_gate,kaggle_gate_status,verify_kaggle_account

    project=Path(__file__).resolve().parents[2]
    accounts=tmp_path/"owner-accounts";accounts.mkdir()
    token="KGAT_"+"d"*32
    (accounts/"accounts.json").write_text(json.dumps({"accounts":{"iyppxm.txt":{
        "alias":"iyppxm","username":"iyppmx"}}}),encoding="utf-8")
    (accounts/"iyppxm.txt").write_text(token,encoding="utf-8")
    catalog=tmp_path/"owner-state"/"catalog.sqlite3"
    calls=[]
    class FakeClient:
        def __init__(self,username,api_token):calls.append((username,api_token))
        def identity(self):return {"username":"iyppmx","active":True}
        def close(self):calls.append("closed")
    monkeypatch.setattr(sdk,"KaggleSdkAccountClient",FakeClient)

    # With no policy yet the status read is fail-closed and resolves no credential.
    assert kaggle_gate_status(project,catalog,accounts)["credential_ready"] is False
    verified=verify_kaggle_account(project,catalog,"iyppxm.txt",accounts)
    assert (verified["verified"],verified["account_ref"],verified["username"])==(True,"iyppxm.txt","iyppmx")
    assert token not in json.dumps(verified)
    assert calls==[("iyppmx",token),"closed"]
    policy=configure_kaggle_gate(project,catalog,"iyppxm.txt",account_root=accounts,enable=False)
    assert policy["configured"] is True and policy["enabled"] is False
    assert policy["account_ref"]=="iyppxm.txt" and policy["credential_ready"] is True
    status=kaggle_gate_status(project,catalog,accounts)
    assert status["credential_ready"] is True and status["identity_verified"] is True
    assert status["account_ref"]=="iyppxm.txt" and status["max_runs"]==2 and status["used_runs"]==0
    # Policy/runtime state stays under the configured data_dir, never in the account root.
    assert (tmp_path/"owner-state"/"kaggle-smoke-policy.json").is_file()
    assert not (accounts/"kaggle-smoke-policy.json").exists()
    assert not (accounts/"kaggle-verified-identity.json").exists()
    # The same owner action without the configured root fails closed instead of
    # silently falling back to a different registry.
    with pytest.raises(RuntimeError,match="registered username"):
        configure_kaggle_gate(project,tmp_path/"other-state"/"catalog.sqlite3","iyppxm.txt")


def test_gate_authorizes_source_from_the_project_root_not_the_account_root(tmp_path):
    import hashlib
    import pytest
    from agent_platform.infrastructure.kaggle_gate import KaggleLaunchGate

    project=tmp_path/"project";project.mkdir()
    workload=project/"agent_platform"/"workloads";workload.mkdir(parents=True)
    source=Path(__file__).resolve().parents[1]/"workloads"/"training_linear.py"
    (workload/"training_linear.py").write_bytes(source.read_bytes())
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    accounts=tmp_path/"owner-accounts";accounts.mkdir()
    token="KGAT_"+"c"*32
    (accounts/"accounts.json").write_text(json.dumps({"accounts":{"owner.txt":{"username":"owner"}}}),encoding="utf-8")
    (accounts/"owner.txt").write_text(token,encoding="utf-8")
    runtime=tmp_path/"runtime"
    gate=KaggleLaunchGate(runtime,project,accounts)
    gate.record_verified_identity("owner.txt","owner",token,"owner",True)
    gate.configure("owner.txt","owner",enable=True,launch_authorized=True,max_runs=1,
                   max_runtime_seconds=600,max_package_bytes=900_000,target_python="3.12")
    policy=json.loads(gate.path.read_text(encoding="utf-8"))
    policy.update(runtime_probe_run_id="run_"+"0"*32,runtime_probe_manifest_sha256="b"*64)
    gate._atomic_json(gate.path,policy)
    gate._atomic_json(runtime/"kaggle-runtime-profile.json",{"account_ref":"owner.txt","username":"owner",
        "python":"3.12","version":1,"requested_slug":"owner/ailab-"+"0"*32,"kernel_slug":"owner/ailab-"+"0"*32,
        "actual_ref":"owner/ailab-"+"0"*32,"kernel_id":"91","script_version_id":91,"session_id":92,
        "source_sha256":"a"*64,"run_id":policy["runtime_probe_run_id"],"manifest_sha256":"b"*64,
        "result_sha256":"c"*64})
    assert gate.status()["ready"] is True,gate.status()
    assert gate.status()["target_python"]=="3.12"
    manifest={"recipe":"training.linear_synthetic","notebook_type":"TRAINING","task_subtype":"Training",
        "target_runtime":{"provider":"kaggle","python":"3.12"},
        "source":{"path":"agent_platform/workloads/training_linear.py","sha256":digest},
        "inputs":{"kind":"synthetic","files":[]},
        "resource_limits":{"device":"cpu","timeout_seconds":600,"max_output_bytes":1_000_000},
        "preflight":{"enabled":True},"dependencies":{"packages":[]},"source_files":[],"parent_run_id":None,
        "evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
            "dataset":"synthetic","split":"held-out","scope":"one point","seed":17,
            "synthetic_data_policy":"synthetic only"},
        "config":{"steps":100,"seed":17,"step_delay_seconds":0.5}}
    # The account root holds no workload source; the digest still resolves from the project root.
    assert not (accounts/"agent_platform").exists()
    gate.authorize("owner.txt","owner","run_"+"1"*32,1000,manifest,"b"*64)
    assert gate.status()["remaining_runs"]==0
    # Removing the workload source from the source root fails closed, proving which root was read.
    empty=tmp_path/"empty-project";(empty/"agent_platform"/"workloads").mkdir(parents=True)
    with pytest.raises(RuntimeError,match="synthetic training"):
        KaggleLaunchGate(runtime,empty,accounts).authorize(
            "owner.txt","owner","run_"+"2"*32,1000,manifest,"b"*64)
