"""Offline, read-only Markdown report export command."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from agent_platform.apps.bootstrap import build_report_exporter


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        prog="python -m agent_platform.apps.export_report",
        description="Export one workspace history report from read-only SQLite snapshots.",
    )
    command.add_argument("--data-dir", required=True, type=Path, help="coordinator data directory")
    command.add_argument("--workspace-id", required=True, help="generated workspace ID")
    command.add_argument("--destination", required=True, type=Path, help="new output directory; must not exist")
    command.add_argument("--include-logs", action="store_true", help="include bounded log excerpts in collapsed details")
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = build_report_exporter().export(
            args.data_dir, args.workspace_id, args.destination, include_logs=args.include_logs
        )
        print(json.dumps({"ok": True, **result}, sort_keys=True))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
