"""Narrow immutable inputs used when an owner accepts a saved research proposal."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class ProposalFiles:
    source: bytes
    diff: bytes
    helpers: dict[str, bytes] = field(default_factory=dict)


class ResearchProposalInputs(Protocol):
    def read_proposal(self, request_id: str, *,
                      helper_paths: tuple[str, ...] = ()) -> ProposalFiles: ...
    def read_dataset(self, relative_path: str) -> bytes: ...
    def read_workload_module(self, relative_path: str) -> bytes: ...


def canonical_proposal_diff(files: dict[str, bytes]) -> bytes:
    """Return the exact canonical patch bytes used by ResearchService."""
    return "\n".join(
        f"FILE {name}\n" + data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        for name, data in sorted(files.items())
    ).encode("utf-8")
