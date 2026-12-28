"""Shared pytest fixtures and optional Studio collection guard for MetricKite (溯鸢)."""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.fixtures.builders import build_commerce_warehouse

_STUDIO_AVAILABLE = all(
    find_spec(name) is not None for name in ("fastapi", "aiosqlite", "pydantic_ai")
)


def pytest_ignore_collect(collection_path: Path) -> bool:
    """Skip Studio test packages when optional ``studio`` dependencies are not installed."""
    return (not _STUDIO_AVAILABLE) and ("studio" in collection_path.parts)


@pytest.fixture(scope="session")
def warehouse_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create a deterministic temporary DuckDB warehouse once per test session."""
    db_file = tmp_path_factory.mktemp("warehouse") / "warehouse.duckdb"
    return build_commerce_warehouse(db_file)


@pytest.fixture(scope="session")
def model_yaml_path() -> Path:
    """Return path to the primary Apache Ossie superset semantic model fixture."""
    return ROOT_DIR / "tests" / "fixtures" / "commerce_warehouse.yaml"


@pytest.fixture(scope="session")
def pure_ossie_yaml_path() -> Path:
    """Return path to the zero-extension pure Apache Ossie retail fixture."""
    return ROOT_DIR / "tests" / "fixtures" / "pure_ossie_retail.yaml"
