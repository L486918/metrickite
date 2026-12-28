"""Workspace hot-loading and offline YAML validation MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from metrickite.errors import SemanticEngineError
from metrickite.mcp_server.state import MCPWorkspaceState
from metrickite.runtime.engine import AnalysisEngine
from metrickite.semantic.loader import load_catalog_from_yaml
from metrickite.workspace import discover_default_db


def register_workspace_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    @tool()
    def load_workspace(
        model_path: str,
        db_path: str | None = None,
        sessions_dir: str | None = None,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        """Hot-load an Ossie model. For audits use strict_ossie=true and db_path set to
        the DuckDB snapshot, local data file or data directory. :memory: has no audit inventory.
        Omit sessions_dir to keep the workspace's persistent sessions directory.
        """
        target_db: Path | str
        if db_path is not None and db_path.strip():
            target_db = ":memory:" if db_path.strip() == ":memory:" else Path(db_path)
        elif state.db_path is not None:
            target_db = ":memory:" if state.db_path == ":memory:" else Path(state.db_path)
        else:
            target_db = discover_default_db()

        target_sessions = Path(sessions_dir) if sessions_dir else state.sessions_dir
        try:
            activated = state.activate(
                Path(model_path),
                target_db,
                target_sessions,
                strict_ossie=strict_ossie,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError):
            return {
                "ok": False,
                "code": "WORKSPACE_LOAD_FAILED",
                "message": "Could not read the model or open the session directory.",
                "repair_hint": "Check model_path, sessions_dir and their permissions.",
            }

        loaded_catalog = activated["catalog"]
        return {
            "ok": True,
            "model_name": loaded_catalog.model_name,
            "ossie_spec_version": loaded_catalog.ossie_spec_version,
            "catalog_version": loaded_catalog.version_hash,
            "db_path": str(target_db),
            "dataset_count": len(loaded_catalog.datasets),
            "metric_count": len(loaded_catalog.metrics),
            "relationship_count": len(loaded_catalog.relationships),
        }

    @tool()
    def validate_model(raw_yaml: str, strict_ossie: bool = True) -> dict[str, Any]:
        """Validate a draft Apache Ossie YAML semantic model against schema, vendor extension gates, and static constraints."""
        engine: AnalysisEngine | None = state.engine
        if engine is not None:
            return engine.validate_model(raw_yaml=raw_yaml, strict_ossie=strict_ossie)
        try:
            compiled = load_catalog_from_yaml(raw_yaml, strict_ossie=strict_ossie)
            return {
                "ok": True,
                "ossie_valid": strict_ossie,
                "model_name": compiled.model_name,
                "model_version": compiled.model_version,
                "catalog_version": compiled.version_hash,
                "dialect": compiled.dialect,
                "dataset_count": len(compiled.datasets),
                "metric_count": len(compiled.metrics),
                "relationship_count": len(compiled.relationships),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()
