"""Short-lived stdlib SQLite connections with explicit durable write settings."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3


def connect(path: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    database = Path(path)
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        database, timeout=busy_timeout_ms / 1000, isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection):
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


class SQLiteSession:
    """Workspace transaction boundary; a service call owns its connection."""

    def __init__(self, path: str | Path, workspace_id: str, *, busy_timeout_ms: int = 5000):
        self.path = Path(path)
        self.workspace_id = workspace_id
        self.busy_timeout_ms = busy_timeout_ms
        self._connection: ContextVar[sqlite3.Connection | None] = ContextVar(
            f"workspace_connection_{id(self)}", default=None
        )

    @contextmanager
    def transaction(self):
        current = self._connection.get()
        if current is not None:
            yield
            return
        connection = connect(self.path, busy_timeout_ms=self.busy_timeout_ms)
        token = self._connection.set(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            self._connection.reset(token)
            connection.close()

    @contextmanager
    def connection(self):
        current = self._connection.get()
        if current is not None:
            yield current
            return
        connection = connect(self.path, busy_timeout_ms=self.busy_timeout_ms)
        try:
            yield connection
        finally:
            connection.close()
