from typing import ContextManager, Protocol


class UnitOfWork(Protocol):
    def transaction(self) -> ContextManager[None]: ...
