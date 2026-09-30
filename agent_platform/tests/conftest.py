import pytest

from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings


@pytest.fixture
def platform(tmp_path):
    app = Platform(Settings(catalog_path=tmp_path / "catalog.sqlite3"))
    app.initialize()
    try:
        yield app
    finally:
        app.close()
