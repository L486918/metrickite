"""Shared pytest fixtures for MetricKite (溯鸢) tests."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.fixtures.builders import build_commerce_warehouse


@pytest.fixture(autouse=True)
def isolate_trace_store(tmp_path, monkeypatch):
    """Real tool calls in tests must never append to a developer's local trace history."""
    monkeypatch.setenv("METRICKITE_TRACES_DIR", str(tmp_path / "test-traces"))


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
