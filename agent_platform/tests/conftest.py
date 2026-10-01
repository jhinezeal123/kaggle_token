import pytest

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings


@pytest.fixture
def platform(tmp_path, monkeypatch):
    # Tests must never discover or persist the developer's ignored account registry.
    class EmptyInventory:
        def discover(self): return []
        def refresh(self, account_ref): raise AssertionError("unexpected account refresh")
    monkeypatch.setattr("agent_platform.apps.bootstrap.LocalKaggleAccountInventory",
                        lambda *args, **kwargs: EmptyInventory())
    app = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3"))
    app.initialize()
    try:
        yield app
    finally:
        app.close()
