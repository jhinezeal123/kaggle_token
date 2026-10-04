"""Bounded filesystem adapter for immutable proposal source and pinned data."""
from __future__ import annotations

import re
import stat
from pathlib import Path

from agent_platform.ports.research_proposals import ProposalFiles


_REQUEST_ID = re.compile(r"^req_[a-f0-9]{32}$")
_HELPER_PATH = re.compile(r"^source/[A-Za-z_][A-Za-z0-9_]{0,63}\.py$")
_TEMPLATE_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,120}\.py$")


class LocalResearchProposalInputs:
    def __init__(self, research_root: Path, data_root: Path, *,
                 workloads_root: Path | None = None):
        configured_research = Path(research_root).absolute()
        configured_data = Path(data_root).absolute()
        # The source package root is independent of the storage data root: when no
        # explicit root is injected we bind the workloads tree of this imported
        # checkout, which is the same repository the bootstrap module runs from.
        configured_workloads = (Path(workloads_root).absolute() if workloads_root is not None
                                else Path(__file__).resolve().parents[2] / "workloads")
        self._assert_unredirected_root(configured_research)
        self._assert_unredirected_root(configured_data)
        self._assert_unredirected_root(configured_workloads)
        self.research_root = configured_research.resolve()
        self.data_root = configured_data.resolve()
        self.workloads_root = configured_workloads.resolve()

    @staticmethod
    def _is_redirect(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
            is_junction = getattr(path, "is_junction", None)
            if callable(is_junction) and is_junction():
                return True
            attributes = getattr(path.lstat(), "st_file_attributes", 0)
            reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            return bool(attributes & reparse_point)
        except OSError:
            return False

    @classmethod
    def _assert_unredirected_root(cls, root: Path) -> None:
        cursor = root
        while True:
            if cls._is_redirect(cursor):
                raise ValueError("Configured managed root cannot contain a symlink, junction, or reparse point")
            parent = cursor.parent
            if parent == cursor:
                return
            cursor = parent

    @staticmethod
    def _read_bounded(path: Path, *, root: Path, limit: int) -> bytes:
        cursor = path
        while True:
            if LocalResearchProposalInputs._is_redirect(cursor):
                raise ValueError("Managed input cannot contain a symlink, junction, or reparse point")
            if cursor == root:
                break
            if root not in cursor.parents:
                raise ValueError("Managed input escaped its configured root")
            cursor = cursor.parent
        resolved = path.resolve(strict=True)
        if root not in resolved.parents or not resolved.is_file():
            raise ValueError("Proposal input is outside its managed root")
        size = resolved.stat().st_size
        if size < 1 or size > limit:
            raise ValueError("Proposal input is empty or exceeds its size limit")
        return resolved.read_bytes()

    def read_proposal(self, request_id: str, *,
                      helper_paths: tuple[str, ...] = ()) -> ProposalFiles:
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ValueError("Research proposal identifier is invalid")
        root = self.research_root / request_id
        if root.parent != self.research_root:
            raise ValueError("Research proposal path escaped its managed root")
        source_root = root / "source"
        source = self._read_bounded(source_root / "workload.py", root=root, limit=2_000_000)
        helpers: dict[str, bytes] = {}
        if helper_paths:
            if len(helper_paths) > 5 or len(set(helper_paths)) != len(helper_paths):
                raise ValueError("Declared proposal helpers are invalid")
            for relative in helper_paths:
                if (not isinstance(relative, str) or not _HELPER_PATH.fullmatch(relative)):
                    raise ValueError("Declared proposal helper path is invalid")
                helpers[relative] = self._read_bounded(source_root / relative, root=root,
                                                       limit=2_000_000)
        diff = self._read_bounded(root / "proposed.diff", root=root, limit=2_000_000)
        return ProposalFiles(source=source, diff=diff, helpers=helpers)

    def read_workload_module(self, relative_path: str) -> bytes:
        """Read one declared owner template module from the managed workloads tree.

        The tree is bound at construction time to the source package of this imported
        checkout (or to an explicitly injected root) and is never derived from the
        storage data root, the working directory, the client or the environment.
        """
        if (not isinstance(relative_path, str) or "\\" in relative_path
                or Path(relative_path).is_absolute()):
            raise ValueError("Declared template path is invalid")
        parts = relative_path.split("/")
        if parts[:2] != ["agent_platform", "workloads"] or len(parts) != 3:
            raise ValueError("Declared template path is outside the managed workloads tree")
        if not _TEMPLATE_PATH.fullmatch(parts[2]):
            raise ValueError("Declared template name is invalid")
        if self.workloads_root.name != "workloads":
            raise ValueError("Configured workloads root is not a workloads tree")
        return self._read_bounded(self.workloads_root / parts[2], root=self.workloads_root,
                                  limit=2_000_000)

    def read_dataset(self, relative_path: str) -> bytes:
        if (not isinstance(relative_path, str) or not relative_path
                or "\\" in relative_path or Path(relative_path).is_absolute()
                or any(part in {"", ".", ".."} for part in relative_path.split("/"))):
            raise ValueError("Pinned dataset path is invalid")
        parts=relative_path.split("/")
        if parts[:2]==["agent_platform","data"]:
            parts=parts[2:]
        if not parts:
            raise ValueError("Pinned dataset path is invalid")
        path = self.data_root.joinpath(*parts)
        if self.data_root.is_symlink():
            raise ValueError("Managed data root cannot be a symbolic link")
        return self._read_bounded(path, root=self.data_root, limit=100_000_000)
