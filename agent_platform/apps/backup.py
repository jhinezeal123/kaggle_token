"""Offline owner-operated SQLite backup/restore command; never starts the app."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from agent_platform.apps.bootstrap import build_backup_adapter


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        prog="python -m agent_platform.apps.backup",
        description="Create or restore an idle local coordinator data directory.",
    )
    actions = command.add_subparsers(dest="action", required=True)
    backup = actions.add_parser("backup", help="snapshot an idle data directory")
    backup.add_argument("--data-dir", required=True, type=Path)
    backup.add_argument("--destination", required=True, type=Path)
    restore = actions.add_parser("restore", help="restore into a new data directory")
    restore.add_argument("--backup", required=True, type=Path)
    restore.add_argument("--destination", required=True, type=Path)
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    adapter = build_backup_adapter()
    try:
        result = (
            adapter.backup(args.data_dir, args.destination)
            if args.action == "backup"
            else adapter.restore(args.backup, args.destination)
        )
        print(json.dumps({"ok": True, **result}, sort_keys=True))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
