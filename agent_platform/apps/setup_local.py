"""Create an ignored single-PC configuration without credentials or services."""

from pathlib import Path


def main() -> None:
    path = Path(".env.platform")
    if path.exists():
        print("Local environment already exists; retained.")
        return
    path.write_text(
        "AGENT_CATALOG_PATH=.runtime/platform/catalog.sqlite3\n"
        "AGENT_AUTH_MODE=local\nAGENT_LOCAL_USER=local-user\n",
        encoding="utf-8",
    )
    print("Created .env.platform (ignored by Git); no database service or credentials are needed.")


if __name__ == "__main__":
    main()
