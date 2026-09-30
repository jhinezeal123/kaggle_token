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
    catalog_url: str = field(repr=False)
    auth_mode: str = "local"
    local_user: str = "local-user"
    max_workspace_pools: int = 8
    github_client_id: str = ""
    github_client_secret: str = field(default="", repr=False)
    github_allowed_logins: tuple[str, ...] = ()
    public_url: str = "http://127.0.0.1:8780"

    def __post_init__(self):
        if self.auth_mode not in {"local", "github"}:
            raise ValueError("AGENT_AUTH_MODE must be local or github")
        if self.auth_mode == "github" and (
            not self.github_client_id or not self.github_client_secret or not self.github_allowed_logins
            or not self.public_url.startswith("https://")
        ):
            raise ValueError("Team mode requires GitHub OAuth credentials, allowed logins and an HTTPS AGENT_PUBLIC_URL")

    @classmethod
    def from_env(cls):
        env = environment()
        url = env.get("AGENT_CATALOG_URL", "")
        if not url:
            raise ValueError("Set AGENT_CATALOG_URL or run python -m agent_platform.apps.setup_local")
        return cls(
            catalog_url=url, auth_mode=env.get("AGENT_AUTH_MODE", "local"),
            local_user=env.get("AGENT_LOCAL_USER", "local-user"),
            github_client_id=env.get("AGENT_GITHUB_CLIENT_ID", ""),
            github_client_secret=env.get("AGENT_GITHUB_CLIENT_SECRET", ""),
            github_allowed_logins=tuple(x.strip().lower() for x in env.get("AGENT_GITHUB_ALLOWED_LOGINS", "").split(",") if x.strip()),
            public_url=env.get("AGENT_PUBLIC_URL", "http://127.0.0.1:8780").rstrip("/"),
        )
