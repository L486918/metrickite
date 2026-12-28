"""Load a fresh workspace snapshot without changing an active turn."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from metrickite.errors import SemanticEngineError
from metrickite.mcp_server.server import (
    discover_default_db,
    discover_default_model,
    resolve_sessions_dir,
)
from metrickite.modeling.profiler import SUPPORTED_FILE_SUFFIXES
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.session import SessionStore
from metrickite.semantic.loader import load_catalog


class Workspace:
    def __init__(
        self,
        model: str | Path | None = None,
        db: str | Path | None = None,
        sessions_dir: str | Path | None = None,
        *,
        discover: bool = True,
    ) -> None:
        self.store = SessionStore(resolve_sessions_dir(sessions_dir).resolve())
        self.engine: AnalysisEngine | None = None
        if discover:
            model = model or os.getenv("METRICKITE_MODEL_PATH") or discover_default_model()
            db = db or os.getenv("METRICKITE_DB_PATH") or discover_default_db()
        self.model = Path(model).resolve() if model else None
        db = db or ":memory:"
        self.db: Path | str = Path(db).resolve() if str(db) != ":memory:" else ":memory:"
        key = f"{self.store.store_id}\0{self.model}\0{self.db}"
        self.id = hashlib.sha256(key.encode()).hexdigest()
        self.error: dict[str, Any] | None = None
        self.strict_error: dict[str, Any] | None = None
        if not self.model:
            self.error = {
                "code": "NO_MODEL_LOADED",
                "message": "请在「数据源」中选择本地 DuckDB 文件并绑定语义模型。",
            }
            return
        try:
            try:
                catalog = load_catalog(self.model, strict_ossie=True)
            except SemanticEngineError as exc:
                catalog = load_catalog(self.model, strict_ossie=False)
                self.strict_error = exc.to_dict()
            files = isinstance(self.db, Path) and (
                self.db.is_dir() or self.db.suffix.lower() in SUPPORTED_FILE_SUFFIXES
            )
            executor = DuckDBExecutor(source_path=self.db) if files else DuckDBExecutor(self.db)
            self.engine = AnalysisEngine(catalog, executor, self.store)
        except SemanticEngineError as exc:
            self.error = exc.to_dict()
        except (OSError, ValueError) as exc:
            self.error = {"code": "MODEL_LOAD_FAILED", "message": str(exc)}

    def status(self) -> dict[str, Any]:
        catalog = self.engine.catalog if self.engine else None
        db_exists = self.db == ":memory:" or (isinstance(self.db, Path) and self.db.exists())
        return {
            "id": self.id,
            "model_path": str(self.model) if self.model else None,
            "db_path": str(self.db),
            "sessions_dir": str(self.store.base_dir),
            "ready": bool(catalog) and not self.error and db_exists,
            "model_name": catalog.model_name if catalog else None,
            "catalog_version": catalog.version_hash if catalog else None,
            "metric_count": len(catalog.metrics) if catalog else 0,
            "error": self.error,
            "strict_error": self.strict_error,
        }
