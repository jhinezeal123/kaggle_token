from dataclasses import dataclass, field
import os
from pathlib import Path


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
    public_url: str = "http://127.0.0.1:8780"
    codex_cli_enabled: bool = False
    codex_model: str = "gpt-6-luna"
    codex_reasoning_effort: str = "max"
    codex_max_minutes: int = 5
    codex_max_repairs: int = 0
    wandb_reader_enabled: bool = False

    def __post_init__(self):
        if self.busy_timeout_ms < 100 or self.busy_timeout_ms > 30000:
            raise ValueError("AGENT_SQLITE_BUSY_TIMEOUT_MS must be between 100 and 30000")
        if self.auth_mode not in {"local", "github"}:
            raise ValueError("AGENT_AUTH_MODE must be local or github")
        if self.auth_mode == "github" and (
            not self.github_client_id or not self.github_client_secret or not self.github_allowed_logins
            or not self.public_url.startswith("https://")
        ):
            raise ValueError("Team mode requires GitHub OAuth credentials, allowed logins and an HTTPS AGENT_PUBLIC_URL")
        if self.codex_reasoning_effort not in {"low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ValueError("AGENT_CODEX_REASONING_EFFORT is not supported")
        if self.codex_cli_enabled and (self.codex_model != "gpt-6-luna" or self.codex_reasoning_effort != "max"):
            raise ValueError("Codex profile requires the owner-approved gpt-6-luna model at max reasoning effort")
        if type(self.codex_max_minutes) is not int or not 1<=self.codex_max_minutes<=120 or type(self.codex_max_repairs) is not int or not 0<=self.codex_max_repairs<=3:
            raise ValueError("Codex owner budget caps must be 1–120 minutes and 0–3 repairs")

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
        return cls(
            catalog_path=catalog_path,
            kaggle_account_root=kaggle_account_root,
            busy_timeout_ms=int(env.get("AGENT_SQLITE_BUSY_TIMEOUT_MS", "5000")),
            auth_mode=env.get("AGENT_AUTH_MODE", "local"),
            local_user=env.get("AGENT_LOCAL_USER", "local-user"),
            github_client_id=env.get("AGENT_GITHUB_CLIENT_ID", ""),
            github_client_secret=env.get("AGENT_GITHUB_CLIENT_SECRET", ""),
            notion_api_token=env.get("AGENT_NOTION_TOKEN", ""),
            github_allowed_logins=tuple(x.strip().lower() for x in env.get("AGENT_GITHUB_ALLOWED_LOGINS", "").split(",") if x.strip()),
            public_url=env.get("AGENT_PUBLIC_URL", "http://127.0.0.1:8780").rstrip("/"),
            codex_cli_enabled=env.get("AGENT_CODEX_CLI_ENABLED", "false").lower() == "true",
            codex_model=env.get("AGENT_CODEX_MODEL", "gpt-6-luna"),
            codex_reasoning_effort=env.get("AGENT_CODEX_REASONING_EFFORT", "max"),
            codex_max_minutes=int(env.get("AGENT_CODEX_MAX_MINUTES", "5")),
            codex_max_repairs=int(env.get("AGENT_CODEX_MAX_REPAIRS", "0")),
            wandb_reader_enabled=env.get("AGENT_WANDB_READER_ENABLED", "false").lower() == "true",
        )
