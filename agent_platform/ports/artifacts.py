from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol


@dataclass(slots=True)
class StoredArtifact:
    uri: str
    content_hash: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ArtifactStore(Protocol):
    def put(self, *, workspace_id: str, name: str, content: BinaryIO, metadata: dict[str, Any] | None = None) -> StoredArtifact: ...
    def open(self, uri: str) -> BinaryIO: ...
    def delete(self, uri: str) -> None: ...
