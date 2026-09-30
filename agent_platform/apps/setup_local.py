"""Create an ignored local environment; never print credentials."""
from pathlib import Path
import secrets


def main() -> None:
    path = Path(".env.platform")
    if path.exists():
        print("Local environment already exists; retained.")
        return
    password = secrets.token_hex(24)
    path.write_text(
        f"POSTGRES_PASSWORD={password}\nAGENT_DB_PORT=55432\n"
        f"AGENT_CATALOG_URL=postgresql+psycopg://ailab:{password}@127.0.0.1:55432/ailab_catalog\n"
        "AGENT_AUTH_MODE=local\nAGENT_LOCAL_USER=local-user\n", encoding="utf-8",
    )
    print("Created .env.platform (ignored by Git); local single-user mode.")


if __name__ == "__main__":
    main()
