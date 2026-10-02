"""Narrow persistence boundary for offline Markdown workspace exports."""
from pathlib import Path
from typing import Any, Protocol


class MarkdownExportStore(Protocol):
    def read_workspace(self, data_dir: Path, workspace_id: str, *, include_logs: bool = False) -> dict[str, Any]: ...
    def write_report(self, data_dir: Path, destination: Path, content: str) -> dict[str, str]: ...
