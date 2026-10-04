from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from agent_platform.ports.member_jobs import MEMBER_LOCAL_PROFILE

TAILSCALE_ACTOR_PREFIX = "tailscale:"
TAILSCALE_LOGIN_MAX = 320
RESERVED_AGENT_CLI_PROFILE = "codex-local"
_LOGIN_BODY = re.compile(r"^[^\s,\x00-\x1f\x7f]+$")
_DNS_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
# Mirrors the request profile contract in application/research_service.py.
_AGENT_CLI_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _has_control(value: str) -> bool:
    return any(character < " " or character == "\x7f" for character in value)


def _agent_cli_argv(raw: str) -> tuple[str, ...]:
    """Parse the configured argv vector. JSON only: never shell-split a command line."""
    if not raw.strip():
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("AGENT_CLI_ARGS must be a JSON array of strings") from exc
    if not isinstance(parsed, list) or any(not isinstance(part, str) for part in parsed):
        raise ValueError("AGENT_CLI_ARGS must be a JSON array of strings")
    return tuple(parsed)


def tailscale_actor_id(login: str) -> str:
    """Canonical actor id for a verified Serve login (mirrors the github:<id> convention)."""
    return TAILSCALE_ACTOR_PREFIX + login


def canonical_tailscale_login(value: str) -> str:
    """Canonical Serve login, shared by settings, auth and the CLI.

    Control characters are rejected on the raw value *before* surrounding spaces are
    removed, so a smuggled CR/LF/TAB can never canonicalise into an allowlisted login.
    """
    if not isinstance(value, str):
        raise ValueError("Tailscale login must be a string")
    if _has_control(value):
        raise ValueError("Tailscale login must not contain control characters")
    login = value.strip().lower()
    if not login or len(login) > TAILSCALE_LOGIN_MAX or not _LOGIN_BODY.match(login):
        raise ValueError("Tailscale login is empty, overlong, or contains invalid characters")
    return login


def canonical_https_origin(value: str) -> str:
    """Return the canonical lowercase HTTPS DNS origin, or raise when the value is not one.

    Serve publishes a MagicDNS name, so the configured origin is deliberately limited to a
    DNS host: IP literals (including bracketed IPv6) are rejected rather than half-supported.
    Every rejection happens before parsing, because urlsplit silently deletes CR/LF/TAB.

    The canonical spelling omits the default HTTPS port: ``https://host:443`` is accepted on
    input and returned as ``https://host``, so the stored origin is exactly what a browser
    serialises in its ``Origin`` header (which omits ``:443``). Any non-default port is kept
    exactly as written. Exactly one trailing slash is tolerated on input and never returned;
    two or more are a path, not a spelling, and are rejected.
    """
    if not isinstance(value, str):
        raise ValueError("AGENT_PUBLIC_URL must be a string")
    if _has_control(value) or any(character.isspace() for character in value):
        raise ValueError("AGENT_PUBLIC_URL must not contain control characters or whitespace")
    candidate = value[:-1] if value.endswith("/") else value
    parts = urlsplit(candidate)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("AGENT_PUBLIC_URL must be an https origin in tailscale mode")
    host = parts.hostname
    if host != host.lower() or len(host) > 253 or not _DNS_HOST.match(host):
        raise ValueError("AGENT_PUBLIC_URL must be a lowercase DNS host, not an IP literal or wildcard")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # An IPv4 literal also matches the DNS label pattern; reject it explicitly.
        raise ValueError("AGENT_PUBLIC_URL must be a DNS name, not an IP literal")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("AGENT_PUBLIC_URL has a malformed or out-of-range port") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("AGENT_PUBLIC_URL port must be from 1 to 65535")
    origin = f"https://{host}{f':{port}' if port not in (None, 443) else ''}"
    accepted = {origin}
    if port == 443:
        # The explicit default spelling is the same audience, so it is normalised, not refused.
        accepted.add(f"https://{host}:443")
    # Reconstructing and comparing rejects userinfo, paths, queries, fragments, stray colons,
    # non-canonical port spellings (`:0443`, `:+443`, `:`) and anything urlsplit normalises.
    if candidate not in accepted:
        raise ValueError("AGENT_PUBLIC_URL must be a canonical HTTPS origin without path, query or fragment")
    return origin


def environment(path: str = ".env.platform") -> dict[str, str]:
    values = {}
    if Path(path).is_file():
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                name, value = line.split("=", 1)
                values[name.strip()] = value.strip()
    return {**values, **os.environ}


@dataclass(frozen=True)
class Settings:
    catalog_path: Path = field(default=Path(".runtime/platform/catalog.sqlite3"), repr=False)
    # Optional separate owner directory holding accounts.json and the account
    # credential files. None keeps the legacy project-root behaviour.
    kaggle_account_root: Path | None = field(default=None, repr=False)
    busy_timeout_ms: int = 5000
    auth_mode: str = "local"
    local_user: str = "local-user"
    github_client_id: str = ""
    github_client_secret: str = field(default="", repr=False)
    notion_api_token: str = field(default="", repr=False)
    github_allowed_logins: tuple[str, ...] = ()
    tailscale_allowed_logins: tuple[str, ...] = ()
    tailscale_owner_login: str = ""
    public_url: str = "http://127.0.0.1:8780"
    codex_cli_enabled: bool = False
    codex_model: str = "gpt-6-luna"
    codex_reasoning_effort: str = "max"
    codex_max_minutes: int = 5
    codex_max_repairs: int = 0
    agent_cli_enabled: bool = False
    agent_cli_profile: str = "local-cli"
    member_cli_enabled: bool = False
    agent_cli_executable: str = ""
    agent_cli_args: tuple[str, ...] = ()
    agent_cli_env_passthrough: tuple[str, ...] = ()
    agent_cli_max_minutes: int = 5
    agent_cli_max_repairs: int = 0
    wandb_reader_enabled: bool = False

    def __post_init__(self):
        if self.busy_timeout_ms < 100 or self.busy_timeout_ms > 30000:
            raise ValueError("AGENT_SQLITE_BUSY_TIMEOUT_MS must be between 100 and 30000")
        if self.auth_mode not in {"local", "github", "tailscale"}:
            raise ValueError("AGENT_AUTH_MODE must be local, github or tailscale")
        if self.auth_mode == "github" and (
            not self.github_client_id or not self.github_client_secret or not self.github_allowed_logins
            or not self.public_url.startswith("https://")
        ):
            raise ValueError("Team mode requires GitHub OAuth credentials, allowed logins and an HTTPS AGENT_PUBLIC_URL")
        if not isinstance(self.tailscale_owner_login, str):
            raise ValueError("AGENT_TAILSCALE_OWNER_LOGIN must be a string")
        if not isinstance(self.tailscale_allowed_logins, tuple) or any(
                not isinstance(login, str) for login in self.tailscale_allowed_logins):
            raise ValueError("AGENT_TAILSCALE_ALLOWED_LOGINS must be a tuple of logins")
        # Validated in every mode: the offline owner association needs the owner login
        # configured while auth_mode is still "local", before any HTTPS origin exists.
        if self.tailscale_allowed_logins:
            allowed = tuple(canonical_tailscale_login(login) for login in self.tailscale_allowed_logins)
            if allowed != self.tailscale_allowed_logins:
                raise ValueError("AGENT_TAILSCALE_ALLOWED_LOGINS must contain canonical lowercase logins")
            if len(set(allowed)) != len(allowed):
                raise ValueError("AGENT_TAILSCALE_ALLOWED_LOGINS must not repeat a login")
            if not self.tailscale_owner_login:
                raise ValueError("AGENT_TAILSCALE_OWNER_LOGIN is required when an allowlist is configured")
            if canonical_tailscale_login(self.tailscale_owner_login) not in allowed:
                raise ValueError("AGENT_TAILSCALE_OWNER_LOGIN must be one of the allowed logins")
            if canonical_tailscale_login(self.tailscale_owner_login) != self.tailscale_owner_login:
                raise ValueError("AGENT_TAILSCALE_OWNER_LOGIN must be a canonical lowercase login")
        elif self.tailscale_owner_login:
            # The owner login alone is valid in local mode: it is what the offline
            # `workspace add-owner` association checks against, before shared mode exists.
            if canonical_tailscale_login(self.tailscale_owner_login) != self.tailscale_owner_login:
                raise ValueError("AGENT_TAILSCALE_OWNER_LOGIN must be a canonical lowercase login")
        if self.auth_mode == "tailscale":
            if not self.tailscale_allowed_logins:
                raise ValueError("Tailscale mode requires AGENT_TAILSCALE_ALLOWED_LOGINS")
            # A directly constructed Settings must already be canonical. Environment parsing
            # normalises the tolerated spellings (one trailing slash, explicit default :443),
            # so a value that is still non-canonical here is a caller error and fails fast
            # instead of being silently reinterpreted.
            if canonical_https_origin(self.public_url) != self.public_url:
                raise ValueError("Tailscale mode requires a canonical HTTPS AGENT_PUBLIC_URL origin")
        if self.codex_reasoning_effort not in {"low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ValueError("AGENT_CODEX_REASONING_EFFORT is not supported")
        if self.codex_cli_enabled and (self.codex_model != "gpt-6-luna" or self.codex_reasoning_effort != "max"):
            raise ValueError("Codex profile requires the owner-approved gpt-6-luna model at max reasoning effort")
        if type(self.codex_max_minutes) is not int or not 1<=self.codex_max_minutes<=120 or type(self.codex_max_repairs) is not int or not 0<=self.codex_max_repairs<=3:
            raise ValueError("Codex owner budget caps must be 1–120 minutes and 0–3 repairs")
        if self.codex_cli_enabled and self.agent_cli_enabled:
            raise ValueError("AGENT_CODEX_CLI_ENABLED and AGENT_CLI_ENABLED cannot both authorize a runtime")
        if not isinstance(self.agent_cli_profile, str) or not _AGENT_CLI_PROFILE.fullmatch(self.agent_cli_profile):
            raise ValueError("AGENT_CLI_PROFILE must be 1-120 characters of letters, digits, dot, dash or underscore")
        if self.agent_cli_profile in {RESERVED_AGENT_CLI_PROFILE, MEMBER_LOCAL_PROFILE}:
            raise ValueError("AGENT_CLI_PROFILE is reserved for an existing composition")
        if not isinstance(self.agent_cli_executable, str) or "\x00" in self.agent_cli_executable:
            raise ValueError("AGENT_CLI_EXECUTABLE must be a string without NUL")
        if self.agent_cli_enabled and not self.agent_cli_executable.strip():
            raise ValueError("AGENT_CLI_ENABLED requires AGENT_CLI_EXECUTABLE")
        if self.agent_cli_enabled and not Path(self.agent_cli_executable.strip()).expanduser().is_absolute():
            raise ValueError("AGENT_CLI_EXECUTABLE must be an absolute path")
        if not isinstance(self.agent_cli_args, tuple) or len(self.agent_cli_args) > 64 or any(
                not isinstance(part, str) or "\x00" in part or len(part) > 4096 for part in self.agent_cli_args):
            raise ValueError("AGENT_CLI_ARGS must be at most 64 NUL-free strings")
        if not isinstance(self.agent_cli_env_passthrough, tuple) or any(
                not isinstance(name, str) or not _ENV_NAME.fullmatch(name)
                for name in self.agent_cli_env_passthrough):
            raise ValueError("AGENT_CLI_ENV_PASSTHROUGH must be environment variable names")
        if type(self.agent_cli_max_minutes) is not int or not 1<=self.agent_cli_max_minutes<=120 or type(self.agent_cli_max_repairs) is not int or not 0<=self.agent_cli_max_repairs<=3:
            raise ValueError("Local agent CLI owner budget caps must be 1–120 minutes and 0–3 repairs")

    @classmethod
    def from_env(cls, *, project_root: Path | None = None):
        root=Path(project_root).resolve() if project_root is not None else None
        env = environment(str(root/".env.platform") if root else ".env.platform")
        catalog_path=Path(env.get("AGENT_CATALOG_PATH", ".runtime/platform/catalog.sqlite3"))
        if root and not catalog_path.is_absolute():catalog_path=root/catalog_path
        account_root=env.get("AGENT_KAGGLE_ACCOUNT_ROOT", "").strip()
        kaggle_account_root=Path(account_root) if account_root else None
        if root and kaggle_account_root is not None and not kaggle_account_root.is_absolute():
            kaggle_account_root=root/kaggle_account_root
        auth_mode=env.get("AGENT_AUTH_MODE", "local")
        public_url=env.get("AGENT_PUBLIC_URL", "http://127.0.0.1:8780")
        if auth_mode == "tailscale":
            # Validate the raw configured value. Stripping path characters first would accept
            # "https://host////" as a bare origin; only the canonical spelling, exactly one
            # trailing slash, or the explicit default :443 spelling is admitted, then normalised.
            public_url=canonical_https_origin(public_url)
        else:
            public_url=public_url.rstrip("/")
        owner_env=env.get("AGENT_TAILSCALE_OWNER_LOGIN", "")
        tailscale_owner_login=canonical_tailscale_login(owner_env) if owner_env.strip() else ""
        return cls(
            catalog_path=catalog_path,
            kaggle_account_root=kaggle_account_root,
            busy_timeout_ms=int(env.get("AGENT_SQLITE_BUSY_TIMEOUT_MS", "5000")),
            auth_mode=auth_mode,
            local_user=env.get("AGENT_LOCAL_USER", "local-user"),
            github_client_id=env.get("AGENT_GITHUB_CLIENT_ID", ""),
            github_client_secret=env.get("AGENT_GITHUB_CLIENT_SECRET", ""),
            notion_api_token=env.get("AGENT_NOTION_TOKEN", ""),
            github_allowed_logins=tuple(x.strip().lower() for x in env.get("AGENT_GITHUB_ALLOWED_LOGINS", "").split(",") if x.strip()),
            tailscale_allowed_logins=tuple(canonical_tailscale_login(x) for x in env.get("AGENT_TAILSCALE_ALLOWED_LOGINS", "").split(",") if x.strip()),
            tailscale_owner_login=tailscale_owner_login,
            public_url=public_url,
            codex_cli_enabled=env.get("AGENT_CODEX_CLI_ENABLED", "false").lower() == "true",
            codex_model=env.get("AGENT_CODEX_MODEL", "gpt-6-luna"),
            codex_reasoning_effort=env.get("AGENT_CODEX_REASONING_EFFORT", "max"),
            codex_max_minutes=int(env.get("AGENT_CODEX_MAX_MINUTES", "5")),
            codex_max_repairs=int(env.get("AGENT_CODEX_MAX_REPAIRS", "0")),
            agent_cli_enabled=env.get("AGENT_CLI_ENABLED", "false").lower() == "true",
            agent_cli_profile=env.get("AGENT_CLI_PROFILE", "local-cli").strip(),
            member_cli_enabled=env.get("MEMBER_CLI_ENABLED", "false").lower() == "true",
            agent_cli_executable=env.get("AGENT_CLI_EXECUTABLE", ""),
            agent_cli_args=_agent_cli_argv(env.get("AGENT_CLI_ARGS", "")),
            agent_cli_env_passthrough=tuple(x.strip() for x in env.get("AGENT_CLI_ENV_PASSTHROUGH", "").split(",") if x.strip()),
            agent_cli_max_minutes=int(env.get("AGENT_CLI_MAX_MINUTES", "5")),
            agent_cli_max_repairs=int(env.get("AGENT_CLI_MAX_REPAIRS", "0")),
            wandb_reader_enabled=env.get("AGENT_WANDB_READER_ENABLED", "false").lower() == "true",
        )
