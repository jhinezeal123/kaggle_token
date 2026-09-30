from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


def engine_for(url):
    return create_engine(
        url, pool_pre_ping=True, pool_size=2, max_overflow=2, pool_timeout=10,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=10000 -c lock_timeout=5000"},
        hide_parameters=True,
    )


def migrate(engine, kind: str) -> None:
    """Migrate under a DB-scoped session lock; API/worker startup can race safely."""
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations" / kind))
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(416173)"))
        connection.commit()
        try:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()
        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(416173)"))
            connection.commit()


class WorkspaceSession:
    def __init__(self, engine, workspace_id):
        self.engine = engine
        self.workspace_id = workspace_id
        self._connection = ContextVar(f"workspace_connection_{id(self)}", default=None)

    @contextmanager
    def transaction(self):
        if self._connection.get() is not None:
            yield
            return
        with self.engine.begin() as connection:
            token = self._connection.set(connection)
            try:
                yield
            finally:
                self._connection.reset(token)

    @contextmanager
    def connection(self):
        current = self._connection.get()
        if current is not None:
            yield current
        else:
            with self.engine.connect() as connection:
                yield connection
