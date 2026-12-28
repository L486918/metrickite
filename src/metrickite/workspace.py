"""Shared local workspace discovery and tabular source helpers."""

from __future__ import annotations

import os
from pathlib import Path

from metrickite.modeling.sources import SUPPORTED_FILE_SUFFIXES


def discover_default_model() -> Path | None:
    """Locate a default Apache Ossie model file in the current working directory."""
    cwd = Path.cwd().resolve()
    for rel in ("metrickite/model.yaml", "models/model.yaml", "model.yaml"):
        candidate = cwd / rel
        if candidate.is_file():
            return candidate
    return None


def discover_default_db() -> Path | str:
    """Locate a default DuckDB database in cwd, or fall back to ``:memory:``."""
    cwd = Path.cwd().resolve()
    cwd_warehouse = cwd / "warehouse.duckdb"
    if cwd_warehouse.is_file():
        return cwd_warehouse
    duckdb_files = sorted(p for p in cwd.iterdir() if p.is_file() and p.suffix.lower() == ".duckdb")
    if len(duckdb_files) == 1:
        return duckdb_files[0]
    return ":memory:"


def resolve_sessions_dir(explicit: str | Path | None = None) -> Path:
    """Resolve the persistent session frame storage directory."""
    if explicit is not None:
        return Path(explicit)
    env_val = os.environ.get("METRICKITE_SESSIONS_DIR")
    if env_val:
        return Path(env_val)
    return Path.cwd().resolve() / ".metrickite" / "sessions"


def is_tabular_file_source(path: Path | str) -> bool:
    """Return True when ``path`` points to a local Parquet/CSV/JSON file or directory."""
    return isinstance(path, Path) and (
        path.is_dir() or path.suffix.lower() in SUPPORTED_FILE_SUFFIXES
    )
