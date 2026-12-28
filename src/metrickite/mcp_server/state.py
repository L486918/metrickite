"""Mutable standby/active workspace state holder for the FastMCP server."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from metrickite.errors import SemanticEngineError
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.session import SessionStore
from metrickite.semantic.loader import load_catalog
from metrickite.workspace import (
    discover_default_db,
    discover_default_model,
    is_tabular_file_source,
    resolve_sessions_dir,
)


def no_model_error() -> dict[str, Any]:
    """Return a structured repair hint when no semantic model is active."""
    return {
        "ok": False,
        "error_type": "WorkspaceNotConfiguredError",
        "code": "NO_MODEL_LOADED",
        "message": "No Apache Ossie semantic model is loaded in this MetricKite MCP session.",
        "repair_hint": (
            "Run `metrickite profile <data_path>` and `metrickite scaffold <data_path> --output metrickite/model.yaml` "
            "(or use the $metrickite-model skill), then call `load_workspace(model_path=..., db_path=...)`."
        ),
    }


def normalize_db_target(raw: str | Path | None) -> Path | str:
    if raw is None or not str(raw).strip():
        return discover_default_db()
    return ":memory:" if str(raw).strip() == ":memory:" else Path(raw)


class MCPWorkspaceState:
    """Encapsulates active model, executor, catalog, and session store for MCP tools."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        db_path: str | Path | None = None,
        sessions_dir: str | Path | None = None,
    ) -> None:
        explicit_model_raw = model_path if model_path is not None else os.environ.get("METRICKITE_MODEL_PATH")
        explicit_db_raw = db_path if db_path is not None else os.environ.get("METRICKITE_DB_PATH")
        resolved_sessions = resolve_sessions_dir(sessions_dir)

        self.engine: AnalysisEngine | None = None
        self.catalog: Any = None
        self.model_path: str | None = None
        self.db_path: str | None = None
        self.sessions_dir: Path = resolved_sessions
        self.strict_error: str | None = None

        if explicit_model_raw:
            self.activate(
                Path(explicit_model_raw),
                normalize_db_target(explicit_db_raw),
                resolved_sessions,
            )
        else:
            discovered_model = discover_default_model()
            if discovered_model is not None:
                self.activate(
                    discovered_model,
                    normalize_db_target(explicit_db_raw),
                    resolved_sessions,
                )

    def activate(
        self,
        target_model: Path,
        target_db: Path | str,
        target_sessions: Path,
        *,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        """Load a model and switch the active MCP workspace atomically."""
        strict_error = None
        try:
            loaded_catalog = load_catalog(target_model, strict_ossie=True)
        except SemanticEngineError as exc:
            if strict_ossie:
                raise
            loaded_catalog = load_catalog(target_model, strict_ossie=False)
            strict_error = exc.code

        files = is_tabular_file_source(target_db)
        executor = DuckDBExecutor(None if files else target_db, source_path=target_db if files else None)
        store = SessionStore(target_sessions)
        self.catalog = loaded_catalog
        self.engine = AnalysisEngine(catalog=loaded_catalog, executor=executor, session_store=store)
        self.model_path = str(target_model)
        self.db_path = str(target_db)
        self.sessions_dir = target_sessions
        self.strict_error = strict_error
        return {
            "catalog": loaded_catalog,
            "engine": self.engine,
            "model_path": self.model_path,
            "db_path": self.db_path,
            "sessions_dir": target_sessions,
            "strict_error": strict_error,
        }
