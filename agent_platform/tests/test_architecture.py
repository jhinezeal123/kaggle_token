"""Boundary tests prevent reintroducing vendor/storage dependencies into the core."""
import ast
from pathlib import Path


def test_core_dependency_direction():
    root = Path(__file__).parents[1]
    forbidden = {"fastapi", "httpx", "sqlite3", "sqlalchemy", "psycopg", "kaggle", "kaggle_pool", "wandb"}
    for directory in ("domain", "ports", "application"):
        for path in (root / directory).glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    assert name.split(".")[0] not in forbidden, (path, name)
                    assert not name.startswith(("agent_platform.infrastructure", "agent_platform.providers", "agent_platform.apps")), (path, name)
                    if directory in {"ports", "domain"}:
                        assert not name.startswith("agent_platform.application"), (path, name)
