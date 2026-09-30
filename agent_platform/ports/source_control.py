from dataclasses import dataclass
from typing import Mapping, Protocol


@dataclass(slots=True)
class SourceRevision:
    repository: str
    branch: str
    commit_sha: str


class SourceControl(Protocol):
    """GitHub/Git implementations satisfy this contract for code-producing agents."""

    def read_text(self, repository: str, ref: str, path: str) -> str: ...
    def commit_files(
        self,
        repository: str,
        *,
        base_ref: str,
        branch: str,
        files: Mapping[str, str],
        message: str,
    ) -> SourceRevision: ...
