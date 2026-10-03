"""Shared (Tailscale Serve) identity access contract.

Behavioural coverage only: real temporary SQLite catalogs, no Serve daemon, no vendor
or provider calls. The trusted-localhost assumption is asserted, never claimed as
cryptographic authentication.
"""
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from agent_platform.apps.api.auth import actor
from agent_platform.apps.api.main import create_app
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.cli.__main__ import main as cli_main
from agent_platform.apps.settings import Settings, tailscale_actor_id
from agent_platform.infrastructure.persistence.catalog import Catalog
from agent_platform.ports.errors import ConflictError, NotFoundError

PUBLIC = "https://pc.tailnet.ts.net"
OWNER = "owner@example.com"
MEMBER = "member@example.com"
VIEWER = "viewer@example.com"
OUTSIDER = "outsider@example.com"
ALLOWED = (OWNER, MEMBER, VIEWER)
OWNER_ID = tailscale_actor_id(OWNER)
MEMBER_ID = tailscale_actor_id(MEMBER)
VIEWER_ID = tailscale_actor_id(VIEWER)


class _EmptyInventory:
    def discover(self):
        return []

    def refresh(self, account_ref):
        raise AssertionError("tailscale reads must not refresh accounts")


@pytest.fixture
def ts(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    platform = Platform(Settings(
        catalog_path=tmp_path / "catalog.sqlite3", auth_mode="tailscale",
        tailscale_allowed_logins=ALLOWED, tailscale_owner_login=OWNER, public_url=PUBLIC,
    ))
    platform.initialize()
    platform.scheduler.stop()  # no background execution; these tests assert authorisation only
    try:
        yield platform
    finally:
        platform.close()


class _FakeApp:
    def __init__(self, platform):
        self.state = SimpleNamespace(platform=platform)


def _request(platform, headers, *, method="GET", client=("127.0.0.1", 41234)):
    pairs = [(k.lower(), v) for k, v in headers]
    if not any(key == "host" for key, _ in pairs):
        pairs = [("host", "pc.tailnet.ts.net"), *pairs]
    scope = {
        "type": "http", "http_version": "1.1", "method": method, "scheme": "https",
        "path": "/v1/me", "raw_path": b"/v1/me", "query_string": b"", "root_path": "",
        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in pairs],
        "client": client, "server": ("127.0.0.1", 8780), "app": _FakeApp(platform),
    }
    return Request(scope)


def _identity(platform, headers, *, method="GET", client=("127.0.0.1", 41234)):
    return actor(_request(platform, headers, method=method, client=client))


def _login(*values):
    return [("tailscale-user-login", value) for value in values]


def _client(platform, *, base_url=PUBLIC, client=("127.0.0.1", 50000)):
    return TestClient(create_app(platform=platform), base_url=base_url, client=client)


def _counts(platform, workspace_id, tables=("runs", "jobs", "events", "comments")):
    """Real row counts in the temporary workspace database."""
    with sqlite3.connect(platform.catalog.workspace_path(workspace_id)) as connection:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {name: connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in tables if name in present}


@pytest.fixture
def hard_boundary(ts, monkeypatch):
    """Fail hard if a denied request reaches job dispatch or the provider launch policy."""
    reached = []
    def _dispatch(self, *args, **kwargs):
        reached.append("dispatch")
        raise AssertionError("A denied request reached job dispatch")
    def _gate(account_ref):
        reached.append("kaggle_gate")
        raise AssertionError("A denied request reached the provider launch policy")
    monkeypatch.setattr(Platform, "_dispatch_jobs", _dispatch)
    monkeypatch.setattr(ts.kaggle_gate, "status", _gate)
    return reached


def _workspaces(platform):
    """Owner workspace A (member+viewer granted) and a member-owned workspace C."""
    a = platform.workspaces.create(name="Shared A", slug="shared-a", actor_id=OWNER_ID)
    c = platform.workspaces.create(name="Member C", slug="member-c", actor_id=MEMBER_ID)
    platform.catalog.grant(a.id, OWNER_ID, MEMBER_ID, "member")
    platform.catalog.grant(a.id, OWNER_ID, VIEWER_ID, "viewer")
    return a, c


# --- identity parsing -----------------------------------------------------------------

def test_preseed_is_deterministic_and_cached_reads_never_write_users(ts):
    def user_ids():
        with sqlite3.connect(ts.settings.catalog_path) as connection:
            return {row[0] for row in connection.execute("SELECT id FROM users")}

    before = user_ids()
    assert {tailscale_actor_id(login) for login in ALLOWED} <= before
    with _client(ts) as client:
        me = client.get("/v1/me", headers={"Tailscale-User-Login": OWNER})
        assert me.status_code == 200 and me.json()["id"] == OWNER_ID and me.json()["mode"] == "tailscale"
        assert me.json()["csrf_token"] is None
        assert client.get("/v1/workspaces", headers={"Tailscale-User-Login": MEMBER}).status_code == 200
        assert user_ids() == before


def test_plain_and_rfc2047_encoded_identity_map_to_the_same_actor(ts):
    assert _identity(ts, _login(OWNER)).id == OWNER_ID
    assert _identity(ts, _login("=?utf-8?q?owner=40example.com?=")).id == OWNER_ID
    assert _identity(ts, _login("  Owner@Example.COM  ")).id == OWNER_ID


def test_missing_forged_remote_and_tagged_identity_fail_closed(ts):
    with pytest.raises(HTTPException) as missing:
        _identity(ts, [])
    assert missing.value.status_code == 401
    # A tagged device carries no identity header at all: same rejection, never the local owner.
    with pytest.raises(HTTPException) as tagged:
        _identity(ts, [("tailscale-headers-info", "https://tailscale.com/s/serve-headers")])
    assert tagged.value.status_code == 401
    # Only the local Serve proxy socket may speak for a shared coordinator.
    with pytest.raises(HTTPException) as remote:
        _identity(ts, _login(OWNER), client=("100.64.0.9", 41234))
    assert remote.value.status_code == 403


def test_duplicate_malformed_and_overlong_identity_are_rejected(ts):
    for headers in (
        _login(OWNER, MEMBER),                       # duplicate identity
        _login(""),                                  # empty
        _login("owner@example.com\x01"),              # control character
        _login(OWNER + "," + MEMBER),                 # multi-identity in one header
        _login("a" * 400),                            # overlong
        _login("=?utf-8?q?broken"),                   # malformed encoded word
    ):
        with pytest.raises(HTTPException) as exc:
            _identity(ts, headers)
        assert exc.value.status_code == 400, headers


def test_nonallowlisted_account_is_forbidden_and_funnel_is_refused(ts):
    with pytest.raises(HTTPException) as outsider:
        _identity(ts, _login(OUTSIDER))
    assert outsider.value.status_code == 403
    with pytest.raises(HTTPException) as funnel:
        _identity(ts, [("tailscale-funnel-request", "?1"), *_login(OWNER)])
    assert funnel.value.status_code == 403


def test_host_and_origin_rules_for_browser_and_cli_clients(ts):
    assert _identity(ts, [("host", "pc.tailnet.ts.net"), *_login(OWNER)]).id == OWNER_ID
    assert _identity(ts, [("host", "pc.tailnet.ts.net:443"), *_login(OWNER)]).id == OWNER_ID
    assert _identity(ts, [("host", "PC.Tailnet.TS.NET"), *_login(OWNER)]).id == OWNER_ID
    # Malformed authorities, wrong ports and duplicate Host must never degrade to the
    # implicit 443 audience the configured origin expects.
    for host in ("127.0.0.1:8780", "localhost:8780", "evil.example", "",
                 "pc.tailnet.ts.net:garbage", "pc.tailnet.ts.net:", "pc.tailnet.ts.net:443:evil",
                 "pc.tailnet.ts.net:0", "pc.tailnet.ts.net:65536", "pc.tailnet.ts.net:99999999999",
                 "pc.tailnet.ts.net:8443", "pc.tailnet.ts.net:65535", "pc.tailnet.ts.net:0443",
                 "pc.tailnet.ts.net:+443", "pc.tailnet.ts.net:-443", "pc.tailnet.ts.net ",
                 " pc.tailnet.ts.net", "pc.tailnet.ts.net,evil.example", "[::1]:443",
                 "user@pc.tailnet.ts.net", "pc.tailnet.ts.net/path", "a" * 300):
        try:
            _identity(ts, [("host", host), *_login(OWNER)])
        except HTTPException as exc:
            assert exc.status_code == 400, host
            continue
        pytest.fail(f"Host header was accepted for the configured origin: {host!r}")
    with pytest.raises(HTTPException) as duplicate_host:
        _identity(ts, [("host", "pc.tailnet.ts.net"), ("host", "evil.example"), *_login(OWNER)])
    assert duplicate_host.value.status_code == 400
    mutation = [("host", "pc.tailnet.ts.net"), *_login(OWNER)]
    # CLI/MCP clients send no Origin and are accepted through the same verified identity branch.
    assert _identity(ts, mutation, method="POST").id == OWNER_ID
    assert _identity(ts, [*mutation, ("origin", PUBLIC)], method="POST").id == OWNER_ID
    for origin in ("null", "http://127.0.0.1:5173", "http://localhost:5173", "https://evil.example",
                   PUBLIC + " ", "https://PC.tailnet.ts.net", PUBLIC + "/"):
        try:
            _identity(ts, [*mutation, ("origin", origin)], method="POST")
        except HTTPException as exc:
            assert exc.status_code == 403, origin
            continue
        pytest.fail(f"Origin was accepted for a shared-mode write: {origin!r}")
    # A duplicated Origin is a parse ambiguity, not a "pick the first" decision.
    with pytest.raises(HTTPException) as duplicate_origin:
        _identity(ts, [*mutation, ("origin", PUBLIC), ("origin", PUBLIC)], method="POST")
    assert duplicate_origin.value.status_code == 400
    with pytest.raises(HTTPException) as duplicate_origin_evil:
        _identity(ts, [*mutation, ("origin", PUBLIC), ("origin", "https://evil.example")], method="POST")
    assert duplicate_origin_evil.value.status_code == 400


def test_configured_nondefault_port_is_the_only_accepted_audience(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    origin = "https://pc.tailnet.ts.net:8443"
    platform = Platform(Settings(
        catalog_path=tmp_path / "catalog.sqlite3", auth_mode="tailscale",
        tailscale_allowed_logins=ALLOWED, tailscale_owner_login=OWNER, public_url=origin,
    ))
    platform.initialize()
    platform.scheduler.stop()
    try:
        assert _identity(platform, [("host", "pc.tailnet.ts.net:8443"), *_login(OWNER)]).id == OWNER_ID
        for host in ("pc.tailnet.ts.net", "pc.tailnet.ts.net:443", "pc.tailnet.ts.net:80",
                     "pc.tailnet.ts.net:8444"):
            with pytest.raises(HTTPException) as exc:
                _identity(platform, [("host", host), *_login(OWNER)])
            assert exc.value.status_code == 400, host
        with _client(platform, base_url=origin) as client:
            assert client.get("/v1/me", headers={"Tailscale-User-Login": OWNER}).status_code == 200
    finally:
        platform.close()


def test_settings_reject_invalid_tailscale_configuration():
    base = {"auth_mode": "tailscale", "tailscale_allowed_logins": ALLOWED,
            "tailscale_owner_login": OWNER, "public_url": PUBLIC}
    assert Settings(**base).public_url == PUBLIC
    for change in (
        {"public_url": "https://pc.tailnet.ts.net:0"},
        {"public_url": "https://pc.tailnet.ts.net:65536"},
        {"public_url": "https://pc.tailnet.ts.net:garbage"},
        {"public_url": "https://pc.tailnet.ts.net:"},
        {"public_url": "https://pc.tailnet.ts.net:443:evil"},
        {"public_url": "https://pc.tailnet.ts.net\n"},
        {"public_url": "https://pc.tailnet.ts.net\r\n"},
        {"public_url": "https://pc.tailnet.ts.net "},
        {"public_url": "https:// pc.tailnet.ts.net"},
        {"public_url": "https://user@pc.tailnet.ts.net"},
        {"public_url": "https://user:pass@pc.tailnet.ts.net"},
        {"public_url": "https://pc.tailnet.ts.net/path"},
        # A directly constructed Settings must already be canonical. Environment parsing is
        # where the tolerated spellings (one trailing slash, explicit default :443) normalise.
        {"public_url": PUBLIC + "/"},
        {"public_url": PUBLIC + "//"},
        {"public_url": PUBLIC + "////"},
        {"public_url": PUBLIC + ":443"},
        {"public_url": PUBLIC + ":443/"},
        {"public_url": "https://pc.tailnet.ts.net?x=1"},
        {"public_url": "https://pc.tailnet.ts.net#f"},
        {"public_url": "https://*.tailnet.ts.net"},
        {"public_url": "https://127.0.0.1"},
        {"public_url": "https://[::1]"},
        {"public_url": "https://[::1]:8443"},
        {"public_url": "https://PC.Tailnet.ts.net"},
        {"public_url": "https://pc..tailnet.ts.net"},
        {"public_url": "https://pc.tailnet.ts.net."},
        {"public_url": "http://pc.tailnet.ts.net"},
        {"public_url": 8443},
        {"tailscale_allowed_logins": ()},
        {"tailscale_allowed_logins": ("",)},
        {"tailscale_allowed_logins": (MEMBER, VIEWER)},
        {"tailscale_allowed_logins": (OWNER, OWNER)},
        {"tailscale_allowed_logins": ("Owner@Example.com", MEMBER, VIEWER)},
        {"tailscale_allowed_logins": (OWNER + "\n", MEMBER, VIEWER)},
        {"tailscale_allowed_logins": (OWNER + ",evil@example.com", MEMBER, VIEWER)},
        {"tailscale_allowed_logins": ("owner example.com", MEMBER, VIEWER)},
        {"tailscale_allowed_logins": None},
        {"tailscale_allowed_logins": "owner@example.com"},
        {"tailscale_allowed_logins": (OWNER, MEMBER, 7)},
        {"tailscale_owner_login": ""},
        {"tailscale_owner_login": "other@example.com"},
        {"tailscale_owner_login": None},
        {"tailscale_owner_login": "  " + OWNER},
        {"tailscale_owner_login": OWNER + "\t"},
    ):
        try:
            Settings(**{**base, **change})
        except (ValueError, TypeError):
            continue
        pytest.fail(f"Settings accepted an invalid tailscale configuration: {change}")


def test_public_url_env_is_validated_raw_then_normalised(tmp_path, monkeypatch):
    """Environment input is validated before trimming, then normalised to the browser spelling."""
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    monkeypatch.setenv("AGENT_AUTH_MODE", "tailscale")
    monkeypatch.setenv("AGENT_TAILSCALE_ALLOWED_LOGINS", ",".join(ALLOWED))
    monkeypatch.setenv("AGENT_TAILSCALE_OWNER_LOGIN", OWNER)
    monkeypatch.setenv("AGENT_CATALOG_PATH", str(tmp_path / "catalog.sqlite3"))

    accepted = {
        PUBLIC: PUBLIC,                                                    # bare origin
        PUBLIC + "/": PUBLIC,                                              # exactly one slash
        PUBLIC + ":443": PUBLIC,                                           # explicit default port
        PUBLIC + ":443/": PUBLIC,
        "https://pc.tailnet.ts.net:8443": "https://pc.tailnet.ts.net:8443",  # non-default kept
        "https://pc.tailnet.ts.net:8443/": "https://pc.tailnet.ts.net:8443",
    }
    for raw, expected in accepted.items():
        monkeypatch.setenv("AGENT_PUBLIC_URL", raw)
        assert Settings.from_env().public_url == expected, raw
    # A second slash is a path, not a spelling, and is never stripped into an origin. Raw
    # control characters, whitespace, non-canonical port spellings and non-DNS hosts stay refused.
    for raw in (PUBLIC + "//", PUBLIC + "////", PUBLIC + "/path", PUBLIC + "?x=1",
                PUBLIC + "\n", PUBLIC + "\r\n", PUBLIC + "\t", " " + PUBLIC, PUBLIC + " ",
                PUBLIC + ":", PUBLIC + ":0443", PUBLIC + ":+443", PUBLIC + ":0",
                "http://pc.tailnet.ts.net", "https://127.0.0.1", "https://*.tailnet.ts.net"):
        monkeypatch.setenv("AGENT_PUBLIC_URL", raw)
        with pytest.raises(ValueError):
            Settings.from_env()

    # Non-tailscale modes keep the historical trailing-slash trimming.
    monkeypatch.setenv("AGENT_AUTH_MODE", "local")
    monkeypatch.setenv("AGENT_PUBLIC_URL", "http://127.0.0.1:8780////")
    assert Settings.from_env().public_url == "http://127.0.0.1:8780"

    # A browser serialises the default port without ":443", so the stored origin and the
    # accepted write Origin must agree when the operator wrote the explicit spelling.
    monkeypatch.setenv("AGENT_AUTH_MODE", "tailscale")
    monkeypatch.setenv("AGENT_PUBLIC_URL", PUBLIC + ":443")
    settings = Settings.from_env()
    assert settings.public_url == PUBLIC
    platform = Platform(settings)
    platform.initialize()
    platform.scheduler.stop()
    try:
        assert _identity(platform, [("host", "pc.tailnet.ts.net:443"), *_login(OWNER)],
                         method="POST").id == OWNER_ID
        assert _identity(platform, [("host", "pc.tailnet.ts.net"), ("origin", PUBLIC), *_login(OWNER)],
                         method="POST").id == OWNER_ID
        with pytest.raises(HTTPException) as foreign:
            _identity(platform, [("host", "pc.tailnet.ts.net"), ("origin", "https://evil.example"),
                                 *_login(OWNER)], method="POST")
        assert foreign.value.status_code == 403
        with _client(platform) as client:
            assert client.get("/v1/me", headers={"Tailscale-User-Login": OWNER}).status_code == 200
            created = client.post("/v1/workspaces", json={"name": "Env origin space", "slug": "env-origin-space"},
                                  headers={"Tailscale-User-Login": OWNER, "Origin": PUBLIC})
            assert created.status_code == 201
            refused = client.post("/v1/workspaces", json={"name": "Foreign origin", "slug": "foreign-origin"},
                                  headers={"Tailscale-User-Login": OWNER, "Origin": "https://evil.example"})
            assert refused.status_code == 403
    finally:
        platform.close()


def test_owner_login_is_configurable_in_local_mode_before_shared_mode():
    # The offline association step needs the owner login while the coordinator is still local
    # and no HTTPS origin exists yet.
    local = Settings(auth_mode="local", tailscale_owner_login=OWNER)
    assert local.tailscale_owner_login == OWNER and local.tailscale_allowed_logins == ()
    staged = Settings(auth_mode="local", public_url="http://127.0.0.1:8780",
                      tailscale_allowed_logins=ALLOWED, tailscale_owner_login=OWNER)
    assert staged.auth_mode == "local" and staged.tailscale_allowed_logins == ALLOWED


def test_identity_control_characters_are_rejected_before_trimming(ts):
    for value in ("\nowner@example.com", "owner@example.com\n", "\towner@example.com",
                  "owner@example.com\r", "owner@example.com\r\n", "\x00" + OWNER,
                  OWNER + "\x7f", "=?utf-8?q?owner=0A=40example.com?=",
                  "=?utf-8?q?owner=0D=0A?=", "=?utf-8?B?b3duZXJAZXhhbXBsZS5jb20K?="):
        with pytest.raises(HTTPException) as exc:
            _identity(ts, _login(value))
        assert exc.value.status_code == 400, value
    # A trailing space is still canonicalised rather than treated as a distinct account.
    assert _identity(ts, _login("  Owner@Example.COM  ")).id == OWNER_ID


def test_shared_mode_never_returns_the_local_owner_actor(ts):
    from agent_platform.apps.api.auth import _tailscale_login  # noqa: PLC0415 - explicit private contract
    attempted = [[], _login(OUTSIDER), _login(OWNER, OWNER), [("tailscale-funnel-request", "?1"), *_login(OWNER)]]
    for headers in attempted:
        try:
            result = _identity(ts, headers)
        except HTTPException:
            continue
        assert result.id != ts.settings.local_user, headers
    assert _tailscale_login(_request(ts, _login(OWNER)), ts.settings) == OWNER


# --- authorisation and scoping --------------------------------------------------------

def test_member_and_viewer_scoping_and_cross_workspace_isolation(ts):
    a, c = _workspaces(ts)
    private = ts.workspaces.create(name="Owner private", slug="owner-private", actor_id=OWNER_ID)
    with _client(ts) as client:
        owner_list = client.get("/v1/workspaces", headers={"Tailscale-User-Login": OWNER}).json()
        member_list = client.get("/v1/workspaces", headers={"Tailscale-User-Login": MEMBER}).json()
        assert {row["id"] for row in owner_list} == {a.id, private.id}
        assert {row["id"] for row in member_list} == {a.id, c.id}
        assert next(row["role"] for row in member_list if row["id"] == a.id) == "member"
        assert next(row["role"] for row in member_list if row["id"] == c.id) == "owner"
        # Viewer is read-only on its granted workspace.
        assert client.get(f"/v1/workspaces/{a.id}/runs", headers={"Tailscale-User-Login": VIEWER}).status_code == 200
        # A workspace the caller is not a member of is a 404, not a partial read.
        assert client.get(f"/v1/workspaces/{private.id}/runs",
                          headers={"Tailscale-User-Login": MEMBER}).status_code == 404
        assert client.get(f"/v1/workspaces/{c.id}/runs",
                          headers={"Tailscale-User-Login": VIEWER}).status_code == 404


def _workspace_rows(platform):
    with sqlite3.connect(platform.settings.catalog_path) as connection:
        return connection.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0]


def test_shared_mode_space_creation_is_coordinator_owner_only(ts):
    """Spaces are coordinator-managed: a member or viewer creates no row and no database file."""
    _workspaces(ts)
    rows_before = _workspace_rows(ts)
    files_before = sorted(path.name for path in ts.catalog.workspace_dir.iterdir())
    body = {"name": "Member space", "slug": "member-space"}
    with _client(ts) as client:
        for login in (MEMBER, VIEWER, OUTSIDER):
            denied = client.post("/v1/workspaces", json=body, headers={"Tailscale-User-Login": login})
            assert denied.status_code == 403, login
        # Owning a workspace (C above) confers no machine ownership and creates nothing.
        assert _workspace_rows(ts) == rows_before
        assert sorted(path.name for path in ts.catalog.workspace_dir.iterdir()) == files_before
        created = client.post("/v1/workspaces", json={"name": "Coordinator space", "slug": "coordinator-space"},
                              headers={"Tailscale-User-Login": OWNER})
        assert created.status_code == 201 and created.json()["role"] == "owner"
        space = created.json()["id"]
    assert _workspace_rows(ts) == rows_before + 1
    assert ts.catalog.workspace_path(space).is_file()


def test_provision_requires_coordinator_owner_and_existing_workspace_owner(ts):
    a, c = _workspaces(ts)
    with _client(ts) as client:
        # Machine ownership first: a plain member is refused before any workspace lookup.
        assert client.post(f"/v1/workspaces/{c.id}/provision",
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{a.id}/provision",
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # The coordinator owner still needs an existing owner membership on that workspace, and
        # the answer is the same generic not-found as an unknown id, so nothing is disclosed.
        foreign = client.post(f"/v1/workspaces/{c.id}/provision",
                              headers={"Tailscale-User-Login": OWNER})
        assert foreign.status_code == 404
        assert c.name not in foreign.text
        assert client.post(f"/v1/workspaces/{a.id}/provision",
                           headers={"Tailscale-User-Login": OWNER}).status_code == 200
        # A pre-existing member-owned space still cannot spend or configure machine resources.
        experiment = ts.workspace(c.id).experiments.create(
            workspace_id=c.id, name="Member-owned", objective="no machine resources", actor_id=MEMBER_ID)
        assert client.post(f"/v1/workspaces/{c.id}/experiments", json={"name": "Denied", "objective": "nope"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.put(f"/v1/workspaces/{c.id}/config", json={},
                          headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/experiments/{experiment.id}/runs",
                           json={"provider": "local"}, headers={"Tailscale-User-Login": MEMBER}).status_code == 403


def test_member_can_comment_note_and_request_but_cannot_cancel_another_run(ts):
    a, _ = _workspaces(ts)
    experiment = ts.workspace(a.id).experiments.create(
        workspace_id=a.id, name="Shared experiment", objective="member collaboration", actor_id=OWNER_ID)
    ts.workspace(a.id).experiments.attach_code(
        experiment.id, code_ref="local:training.linear_synthetic", notebook_path=None, actor_id=OWNER_ID)
    run = ts.workspace(a.id).runs.launch(experiment.id, provider="local", actor_id=OWNER_ID)
    with _client(ts) as client:
        # Idea request and collaboration are member-allowed (CLI shape and browser shape).
        idea = client.post(f"/v1/workspaces/{a.id}/requests",
                           json={"text": "Member idea", "task_kind": "EDA"},
                           headers={"Tailscale-User-Login": MEMBER})
        assert idea.status_code == 202
        browser = client.post(f"/v1/workspaces/{a.id}/requests",
                              json={"text": "Member idea 2", "task_kind": "EDA"},
                              headers={"Tailscale-User-Login": MEMBER, "Origin": PUBLIC})
        assert browser.status_code == 202
        assert client.post(f"/v1/workspaces/{a.id}/runs/{run.id}/comments", json={"body": "looks good"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 201
        assert client.post(f"/v1/workspaces/{a.id}/runs/{run.id}/notes", json={"body": "member note"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 204
        # Cancelling someone else's run stays forbidden for a plain member.
        assert client.post(f"/v1/workspaces/{a.id}/runs/{run.id}/cancel",
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # A viewer cannot write at all.
        assert client.post(f"/v1/workspaces/{a.id}/requests", json={"text": "nope", "task_kind": "EDA"},
                           headers={"Tailscale-User-Login": VIEWER}).status_code == 403


def test_global_account_administration_is_coordinator_owner_only(ts):
    a, c = _workspaces(ts)
    ts.catalog.save_local_account_snapshot({
        "account_ref": "private-account", "provider": "kaggle", "state": "NEEDS_IDENTITY_VERIFICATION",
        "identity_verified": False, "credential_present": False, "observed_at": "2026-10-03T00:00:00+00:00",
    })
    with _client(ts) as client:
        owner = client.get("/v1/accounts", headers={"Tailscale-User-Login": OWNER})
        assert owner.status_code == 200
        member = client.get("/v1/accounts", headers={"Tailscale-User-Login": MEMBER})
        assert member.status_code == 403
        # Owning your own workspace must never confer coordinator administration.
        member_owner = client.post("/v1/accounts/refresh", json={"account_ref": "private-account"},
                                   headers={"Tailscale-User-Login": MEMBER})
        assert member_owner.status_code == 403
        assert client.get("/v1/accounts/refresh", headers={"Tailscale-User-Login": VIEWER}).status_code == 403
        assert "private-account" not in member.text
        # Members still see ordinary run summaries for their own workspace.
        assert client.get(f"/v1/workspaces/{a.id}/runs", headers={"Tailscale-User-Login": MEMBER}).status_code == 200


def test_shared_local_execution_is_coordinator_owner_only(ts):
    a, c = _workspaces(ts)
    experiment_a = ts.workspace(a.id).experiments.create(
        workspace_id=a.id, name="Exec A", objective="local exec boundary", actor_id=OWNER_ID)
    experiment_c = ts.workspace(c.id).experiments.create(
        workspace_id=c.id, name="Exec C", objective="local exec boundary", actor_id=MEMBER_ID)
    body = {"provider": "local", "account_ref": "selector-not-allowed-for-local"}
    with _client(ts) as client:
        # Member -> guard fires before any local execution path.
        assert client.post(f"/v1/workspaces/{a.id}/experiments/{experiment_a.id}/runs", json=body,
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # A member who owns their own workspace is still not the coordinator owner.
        assert client.post(f"/v1/workspaces/{c.id}/experiments/{experiment_c.id}/runs", json=body,
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # Coordinator owner passes the guard and fails later validation instead (422, not 403).
        assert client.post(f"/v1/workspaces/{a.id}/experiments/{experiment_a.id}/runs", json=body,
                           headers={"Tailscale-User-Login": OWNER}).status_code == 422
        # Proposal approval would launch a local run: workspace owner is not enough.
        assert client.post(f"/v1/workspaces/{c.id}/requests/req-missing/run", json={"confirm": True},
                           headers={"Tailscale-User-Login": MEMBER,
                                    "Idempotency-Key": "approve-1"}).status_code == 403


def test_authorized_local_agent_cli_submission_is_coordinator_owner_only(ts, monkeypatch):
    a, _ = _workspaces(ts)
    # Simulate an owner-authorized local CLI runtime being configured, so the real
    # selects_authorized_runtime predicate evaluates True for the pinned profile.
    monkeypatch.setattr("agent_platform.apps.bootstrap._codex_profile",
                        lambda settings: (SimpleNamespace(), "codex-local"))
    with _client(ts) as client:
        payload = {"text": "run the agent", "task_kind": "EDA",
                   "agent_profile": "codex-local", "runtime_kind": "cli"}
        assert client.post(f"/v1/workspaces/{a.id}/requests", json=payload,
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{a.id}/commands", json=payload,
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # An ordinary member idea request that selects no local runtime is still allowed.
        assert client.post(f"/v1/workspaces/{a.id}/requests",
                           json={"text": "plain idea", "task_kind": "EDA"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 202


# --- offline owner association --------------------------------------------------------

def test_owner_association_is_additive_idempotent_and_refuses_unauthorised_targets(ts):
    a, _ = _workspaces(ts)
    before = ts.catalog.get(a.id)
    original = ts.catalog.role(a.id, OWNER_ID)
    assert original == "owner"
    ts.catalog.add_owner_membership(a.id, OWNER_ID)          # idempotent re-run
    assert ts.catalog.add_owner_membership(a.id, OWNER_ID) is True
    assert ts.catalog.role(a.id, OWNER_ID) == "owner"
    # An existing non-owner membership is never silently promoted.
    with pytest.raises(ConflictError):
        ts.catalog.add_owner_membership(a.id, MEMBER_ID)
    assert ts.catalog.role(a.id, MEMBER_ID) == "member"
    # An unseeded identity cannot be associated.
    with pytest.raises(NotFoundError):
        ts.catalog.add_owner_membership(a.id, tailscale_actor_id("ghost@example.com"))
    # Missing workspace is refused and history is untouched.
    with pytest.raises(NotFoundError):
        ts.catalog.add_owner_membership("00000000-0000-4000-8000-000000000000", OWNER_ID)
    after = ts.catalog.get(a.id)
    assert after.created_by == before.created_by == OWNER_ID


def test_offline_cli_association_and_loopback_serve_guards(tmp_path, capsys):
    project = tmp_path / "proj"
    (project / "agent_platform").mkdir(parents=True)
    # A non-loopback bind is refused before uvicorn is ever imported or started.
    assert cli_main(["--project", str(project), "serve", "--host", "0.0.0.0", "--port", "8799"]) == 2
    assert cli_main(["--project", str(project), "serve", "--host", "10.0.0.7"]) == 2
    # The offline association command is explicit and local-mode only.
    assert cli_main(["--project", str(project), "--workspace", "ws-1",
                     "workspace", "add-owner", "--login", OWNER]) == 2
    assert cli_main(["--project", str(project), "workspace", "add-owner", "--login", OWNER, "--confirm"]) == 2
    assert cli_main(["--project", str(project), "--workspace", "ws-1",
                     "workspace", "add-owner", "--login", OWNER, "--confirm"]) == 2
    captured = capsys.readouterr()
    assert "loopback" in captured.err
    assert "local mode" in captured.err or "AGENT_TAILSCALE_OWNER_LOGIN" in captured.err


# --- real positive paths and hard-fake resource boundaries -----------------------------

def _count_users(catalog_path):
    with sqlite3.connect(catalog_path) as connection:
        return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def test_cached_reads_issue_no_user_writes_and_no_transport_calls(ts, monkeypatch):
    calls = []
    original = Catalog.ensure_user
    def counting(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Catalog, "ensure_user", counting)
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: pytest.fail("a read path must not build an inventory adapter"))
    monkeypatch.setattr(ts.kaggle_gate, "status",
                        lambda account_ref: pytest.fail("a read path must not consult the launch policy"))
    before = _count_users(ts.settings.catalog_path)
    with _client(ts) as client:
        for path in ("/v1/me", "/v1/workspaces"):
            assert client.get(path, headers={"Tailscale-User-Login": OWNER}).status_code == 200
    # Counting method calls as well as rows: an idempotent upsert still writes.
    assert calls == []
    assert _count_users(ts.settings.catalog_path) == before


def test_coordinator_owner_local_run_is_accepted_and_persisted(ts, hard_boundary):
    a, _ = _workspaces(ts)
    payload = {"name": "Owner run", "objective": "owner local run",
               "code_ref": "local:training.linear_synthetic", "config": {"recipe": "training.linear_synthetic"}}
    with _client(ts) as client:
        created = client.post(f"/v1/workspaces/{a.id}/experiments", json=payload,
                              headers={"Tailscale-User-Login": OWNER})
        assert created.status_code == 201, created.text
        experiment_id = created.json()["id"]
        before = _counts(ts, a.id)
        launched = client.post(f"/v1/workspaces/{a.id}/experiments/{experiment_id}/runs",
                               json={"provider": "local", "steps": 2, "seed": 1, "preflight": False},
                               headers={"Tailscale-User-Login": OWNER, "Idempotency-Key": "owner-run-1"})
        assert launched.status_code == 202, launched.text
        after = _counts(ts, a.id)
    # A real run and a real queued job exist; nothing reached job dispatch because the
    # scheduler is stopped, so no local process, adapter or provider call happened.
    assert after["runs"] == before["runs"] + 1
    assert after["jobs"] == before.get("jobs", 0) + 1
    assert hard_boundary == []


def test_denied_launch_and_resume_create_no_state_and_reach_no_adapter(ts, hard_boundary):
    a, c = _workspaces(ts)
    config = {"recipe": "training.linear_synthetic"}
    owner_experiment = ts.workspace(a.id).experiments.create(
        workspace_id=a.id, name="Owner exec", objective="owner", actor_id=OWNER_ID, config=config)
    ts.workspace(a.id).experiments.attach_code(
        owner_experiment.id, code_ref="local:training.linear_synthetic", notebook_path=None, actor_id=OWNER_ID)
    member_experiment = ts.workspace(c.id).experiments.create(
        workspace_id=c.id, name="Member exec", objective="member", actor_id=MEMBER_ID, config=config)
    with _client(ts) as client:
        owner_run = client.post(f"/v1/workspaces/{a.id}/experiments/{owner_experiment.id}/runs",
                                json={"provider": "local", "steps": 2, "seed": 1, "preflight": False},
                                headers={"Tailscale-User-Login": OWNER, "Idempotency-Key": "owner-run-2"})
        assert owner_run.status_code == 202, owner_run.text
        run_id = owner_run.json()["id"]
        baseline_a, baseline_c = _counts(ts, a.id), _counts(ts, c.id)
        denials = [
            (f"/v1/workspaces/{a.id}/experiments/{member_experiment.id}/runs", MEMBER,
             {"provider": "local", "steps": 1, "seed": 1, "preflight": False}),
            (f"/v1/workspaces/{c.id}/experiments/{member_experiment.id}/runs", MEMBER,
             {"provider": "local", "steps": 1, "seed": 1, "preflight": False}),
            (f"/v1/workspaces/{c.id}/experiments/{member_experiment.id}/runs", MEMBER,
             {"provider": "kaggle", "account_ref": "some-account", "accelerator": "CPU"}),
            (f"/v1/workspaces/{a.id}/runs/{run_id}/resume", MEMBER, {"additional_steps": 5}),
            (f"/v1/workspaces/{a.id}/experiments/{owner_experiment.id}/runs", VIEWER,
             {"provider": "local", "steps": 1, "seed": 1, "preflight": False}),
        ]
        for path, login, body in denials:
            response = client.post(path, json=body,
                                   headers={"Tailscale-User-Login": login, "Idempotency-Key": "denied"})
            assert response.status_code == 403, (path, login, response.status_code, response.text)
    assert _counts(ts, a.id) == baseline_a
    assert _counts(ts, c.id) == baseline_c
    # No job dispatch and no launch-policy consultation happened for any denied call.
    assert hard_boundary == []


def test_owner_only_configuration_and_connector_routes_deny_members_and_viewers(ts, hard_boundary):
    a, c = _workspaces(ts)
    config_body = {"baseline": {}, "data": {"path": "agent_platform/data/dataset.csv"}, "evaluation": {}}
    with _client(ts) as client:
        # A member who *owns* workspace c still cannot poison the inputs the owner will approve.
        assert client.put(f"/v1/workspaces/{c.id}/config", json=config_body,
                          headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/experiments",
                           json={"name": "Member recipe", "objective": "member selects executable code"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.put(f"/v1/workspaces/{c.id}/notion", json={"parent_page_id": "0" * 36},
                          headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/notion/initialize", json={"confirm_absent": False},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/notion/sync", json={},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/runs/run_missing/tracking/binding",
                           json={"entity": "e", "project": "p", "remote_run_id": "r"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        assert client.post(f"/v1/workspaces/{c.id}/runs/run_missing/tracking/refresh", json={},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 403
        # A plain viewer is refused on the owner-gated workspace a as well.
        assert client.put(f"/v1/workspaces/{a.id}/config", json=config_body,
                          headers={"Tailscale-User-Login": VIEWER}).status_code == 403
        # Members keep their ordinary collaboration surface.
        assert client.get(f"/v1/workspaces/{c.id}/config",
                          headers={"Tailscale-User-Login": MEMBER}).status_code == 200
        assert client.post(f"/v1/workspaces/{c.id}/requests", json={"text": "member idea", "task_kind": "EDA"},
                           headers={"Tailscale-User-Login": MEMBER}).status_code == 202
    assert hard_boundary == []


def test_offline_cli_association_succeeds_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: _EmptyInventory())
    for name in ("AGENT_AUTH_MODE", "AGENT_CATALOG_PATH", "AGENT_PUBLIC_URL",
                 "AGENT_TAILSCALE_ALLOWED_LOGINS", "AGENT_TAILSCALE_OWNER_LOGIN"):
        monkeypatch.delenv(name, raising=False)
    project = tmp_path / "proj"
    (project / "agent_platform").mkdir(parents=True)
    catalog_path = project / "catalog.sqlite3"
    (project / ".env.platform").write_text(
        "AGENT_AUTH_MODE=local\n"
        f"AGENT_CATALOG_PATH={catalog_path}\n"
        f"AGENT_TAILSCALE_ALLOWED_LOGINS={','.join(ALLOWED)}\n"
        f"AGENT_TAILSCALE_OWNER_LOGIN={OWNER}\n", encoding="utf-8")
    platform = Platform(Settings(catalog_path=catalog_path, auth_mode="local",
                                 tailscale_allowed_logins=ALLOWED, tailscale_owner_login=OWNER))
    platform.initialize()
    platform.scheduler.stop()
    try:
        owned = platform.workspaces.create(name="Owner workspace", slug="owner-ws", actor_id="local-user")
        foreign = platform.workspaces.create(name="Foreign workspace", slug="foreign-ws", actor_id="someone-else")
    finally:
        platform.close()
    base = ["--project", str(project), "--workspace", owned.id, "workspace", "add-owner"]
    # A non-configured login, a missing confirm and a workspace the local owner does not own
    # are all refused before any association happens.
    assert cli_main([*base, "--login", "other@example.com", "--confirm"]) == 2
    assert cli_main([*base, "--login", OWNER]) == 2
    assert cli_main(["--project", str(project), "--workspace", foreign.id,
                     "workspace", "add-owner", "--login", OWNER, "--confirm"]) == 2
    catalog = Catalog(catalog_path, busy_timeout_ms=5000)
    assert catalog.role(owned.id, OWNER_ID) is None
    assert catalog.role(owned.id, "local-user") == "owner"
    assert catalog.get(owned.id).created_by == "local-user"
    # Success, then an idempotent re-run that preserves local ownership and history.
    assert cli_main([*base, "--login", OWNER, "--confirm"]) == 0
    assert catalog.role(owned.id, OWNER_ID) == "owner"
    assert catalog.role(owned.id, "local-user") == "owner"
    assert catalog.get(owned.id).created_by == "local-user"
    assert cli_main([*base, "--login", OWNER, "--confirm"]) == 0
    assert catalog.role(owned.id, OWNER_ID) == "owner"
    assert catalog.role(owned.id, "local-user") == "owner"
    assert catalog.get(owned.id).created_by == "local-user"
    # Shared mode must not be enabled yet: the association refuses to run there.
    (project / ".env.platform").write_text(
        "AGENT_AUTH_MODE=tailscale\n"
        f"AGENT_CATALOG_PATH={catalog_path}\n"
        f"AGENT_PUBLIC_URL={PUBLIC}\n"
        f"AGENT_TAILSCALE_ALLOWED_LOGINS={','.join(ALLOWED)}\n"
        f"AGENT_TAILSCALE_OWNER_LOGIN={OWNER}\n", encoding="utf-8")
    assert cli_main([*base, "--login", OWNER, "--confirm"]) == 2


# --- regression ------------------------------------------------------------------------

def test_local_and_github_modes_keep_their_existing_behaviour(platform):
    with TestClient(create_app(platform=platform), base_url="http://127.0.0.1",
                    client=("127.0.0.1", 50000)) as client:
        me = client.get("/v1/me")
        assert me.status_code == 200 and me.json()["id"] == "local-user" and me.json()["mode"] == "local"
        assert client.get("/v1/accounts").status_code == 200
        # The shared-mode space restriction does not touch local mode.
        created = client.post("/v1/workspaces", json={"name": "Local space", "slug": "local-space"})
        assert created.status_code == 201 and created.json()["role"] == "owner"
    platform.settings = platform.settings.__class__(
        catalog_path=platform.settings.catalog_path, auth_mode="github",
        github_client_id="fixture-id", github_client_secret="fixture-secret",
        github_allowed_logins=("owner",), public_url="https://team.example",
    )
    with TestClient(create_app(platform=platform), base_url="https://team.example",
                    client=("127.0.0.1", 50000)) as client:
        assert client.get("/v1/me").status_code == 401
        assert client.get("/v1/accounts").status_code == 401
        # GitHub mode is unchanged: no session is an authentication failure, not a 403 guard.
        assert client.post("/v1/workspaces", json={"name": "Github space", "slug": "github-space"}).status_code == 401
