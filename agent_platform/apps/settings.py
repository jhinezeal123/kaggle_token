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
    busy_timeout_ms: int = 5000
    auth_mode: str = "local"
    local_user: str = "local-user"
    github_client_id: str = ""
    github_client_secret: str = field(default="", repr=False)
    github_allowed_logins: tuple[str, ...] = ()
    public_url: str = "http://127.0.0.1:8780"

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

    @classmethod
    def from_env(cls, *, project_root: Path | None = None):
        root=Path(project_root).resolve() if project_root is not None else None
        env = environment(str(root/".env.platform") if root else ".env.platform")
        catalog_path=Path(env.get("AGENT_CATALOG_PATH", ".runtime/platform/catalog.sqlite3"))
        if root and not catalog_path.is_absolute():catalog_path=root/catalog_path
        return cls(
            catalog_path=catalog_path,
            busy_timeout_ms=int(env.get("AGENT_SQLITE_BUSY_TIMEOUT_MS", "5000")),
            auth_mode=env.get("AGENT_AUTH_MODE", "local"),
            local_user=env.get("AGENT_LOCAL_USER", "local-user"),
            github_client_id=env.get("AGENT_GITHUB_CLIENT_ID", ""),
            github_client_secret=env.get("AGENT_GITHUB_CLIENT_SECRET", ""),
            github_allowed_logins=tuple(x.strip().lower() for x in env.get("AGENT_GITHUB_ALLOWED_LOGINS", "").split(",") if x.strip()),
            public_url=env.get("AGENT_PUBLIC_URL", "http://127.0.0.1:8780").rstrip("/"),
        )
