"""Local DuckDB bindings and file discovery. Each turn keeps an immutable Workspace snapshot."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import duckdb
from sqlglot import to_table
from sqlglot.errors import SqlglotError

from metrickite_studio.dal import StudioDB
from metrickite_studio.services.workspace import Workspace


class SourceError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        self.status = status
        super().__init__(message)


def list_workspace_files(kind: Literal["db", "model"]) -> list[str]:
    """List up to 250 local DuckDB or YAML files under the launch directory."""
    suffixes = (".duckdb",) if kind == "db" else (".yaml", ".yml")
    paths: list[str] = []
    for folder, dirs, names in os.walk("."):
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d not in {"node_modules", "__pycache__"}
        )
        for name in sorted(names):
            path = Path(folder) / name
            if name.startswith(".") or path.suffix.lower() not in suffixes or path.is_symlink():
                continue
            if path.is_file():
                paths.append(str(path))
                if len(paths) == 250:
                    return paths
    return paths


def _file(raw: str, extensions: tuple[str, ...], label: str) -> Path:
    try:
        path = Path(raw).expanduser().resolve()
        if path.suffix.lower() not in extensions:
            raise SourceError(f"{label}请选择 {' 或 '.join(extensions)} 文件。")
        if path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise SourceError(f"{label}文件不存在或不可读，请检查本地路径。")


def _check_tables(ws: Workspace) -> None:
    if not ws.engine:
        return
    try:
        with duckdb.connect(str(ws.db), read_only=True) as conn:
            rows = conn.execute(
                "SELECT table_catalog, table_schema, table_name FROM information_schema.tables"
            ).fetchall()
    except duckdb.Error as exc:
        raise SourceError(
            "无法只读打开 DuckDB，请检查文件格式、读取权限或其他进程的写锁。"
        ) from exc
    tables = {tuple(part.lower() for part in row) for row in rows}
    available = {row[1:] for row in tables}
    missing = []
    for dataset in ws.engine.catalog.datasets.values():
        try:
            table = to_table(dataset.source)
        except SqlglotError as exc:
            raise SourceError(f"请检查数据集 {dataset.name} 的来源表名。") from exc
        ref = ((table.db or "main").lower(), table.name.lower())
        matched = (table.catalog.lower(), *ref) in tables if table.catalog else ref in available
        if not matched:
            missing.append(dataset.source)
    if missing:
        raise SourceError("语义模型引用了库中不存在的表或视图 · " + "、".join(missing[:5]))


def load_source(
    model_path: str, db_path: str, sessions_dir: str | Path | None
) -> Workspace:
    model = _file(model_path, (".yaml", ".yml"), "语义模型")
    db = _file(db_path, (".duckdb",), "数据库")
    ws = Workspace(model, db, sessions_dir)
    if ws.error:
        raise SourceError(f"语义模型加载失败（{ws.error['code']}），请检查 YAML 语法和模型定义。")
    _check_tables(ws)
    return ws


def _is_pair(ws: Workspace) -> bool:
    return (
        ws.engine is not None
        and ws.model is not None
        and ws.model.suffix.lower() in {".yaml", ".yml"}
        and ws.model.is_file()
        and isinstance(ws.db, Path)
        and ws.db.suffix.lower() == ".duckdb"
    )


def _launch(
    model: str | Path | None,
    db: str | Path | None,
    sessions_dir: str | Path | None,
    *,
    discover: bool = True,
) -> Workspace:
    ws = Workspace(model, db, sessions_dir, discover=discover)
    if _is_pair(ws):
        try:
            _check_tables(ws)
        except SourceError as exc:
            ws.error = {"code": "SOURCE_UNAVAILABLE", "message": str(exc)}
    return ws


def _registration(ws: Workspace, sources: list[dict[str, Any]]) -> dict[str, str]:
    for source in sources:
        if source["db_path"] == str(ws.db) and source["model_path"] == str(ws.model):
            return source
    names = {s["name"].casefold() for s in sources}
    assert isinstance(ws.db, Path)
    name = stem = ws.db.stem[:72]
    index = 1
    while name.casefold() in names:
        index += 1
        name = f"{stem} ({index})"
    return {"id": uuid4().hex, "name": name}


class Sources:
    """Owns the active Workspace snapshot and persisted DuckDB/model bindings."""

    def __init__(
        self,
        store: StudioDB,
        model: str | Path | None,
        db: str | Path | None,
        sessions_dir: str | Path | None,
    ) -> None:
        self.store = store
        self.model = model
        self.db = db
        self.sessions_dir = sessions_dir
        self.lock = asyncio.Lock()
        self.active_id: str | None = None
        self.discover = True
        self.workspace: Workspace = Workspace(sessions_dir=sessions_dir, discover=False)

    async def _snapshot(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace.status(),
            "active_id": self.active_id,
            "sources": await self.store.sources(),
        }

    async def snapshot(self) -> dict[str, Any]:
        async with self.lock:
            return await self._snapshot()

    async def reload(self, *, startup: bool = False) -> Workspace:
        async with self.lock:
            if startup:
                explicit = (
                    self.model
                    or self.db
                    or os.getenv("METRICKITE_MODEL_PATH")
                    or os.getenv("METRICKITE_DB_PATH")
                )
                selection = await self.store.selection()
                if selection and not explicit:
                    self.active_id = selection["source_id"]
                    self.discover = False
            sources = await self.store.sources()
            source = next((s for s in sources if s["id"] == self.active_id), None)
            if source:
                model, db = source["model_path"], source["db_path"]
            elif self.discover:
                model, db = self.model, self.db
            else:
                model, db = None, None
            ws = await asyncio.to_thread(
                _launch, model, db, self.sessions_dir, discover=self.discover
            )
            if ws.status()["ready"] and _is_pair(ws):
                source = source or _registration(ws, sources)
                await self.store.save_workspace(ws.status(), source=source)
                self.active_id = source["id"]
            else:
                await self.store.save_workspace(ws.status())
            self.workspace = ws
            return ws

    async def change(
        self,
        *,
        source_id: str | None = None,
        values: dict[str, Any] | None = None,
        remove: bool = False,
    ) -> dict[str, Any]:
        async with self.lock:
            sources = await self.store.sources()
            source = next((s for s in sources if s["id"] == source_id), None)
            if source_id is not None and source is None:
                raise SourceError("数据源不存在，请刷新页面。", 404)
            if remove:
                ws = self.workspace
                if source_id == self.active_id:
                    ws = await asyncio.to_thread(
                        Workspace, sessions_dir=self.sessions_dir, discover=False
                    )
                await self.store.save_workspace(ws.status(), remove=source_id)
                if source_id == self.active_id:
                    self.active_id = None
                    self.discover = False
            else:
                data = values or source
                assert data is not None
                ws = await asyncio.to_thread(
                    load_source, data["model_path"], data["db_path"], self.sessions_dir
                )
                for other in sources:
                    if other["id"] == source_id:
                        continue
                    if other["db_path"] == str(ws.db) and other["model_path"] == str(ws.model):
                        raise SourceError(
                            f"该文件和模型已绑定到「{other['name']}」，请直接使用。", 409
                        )
                    if other["name"].casefold() == data["name"].casefold():
                        raise SourceError("该数据源名称已使用，请更换名称。", 409)
                binding = {"id": source_id or uuid4().hex, "name": data["name"]}
                await self.store.save_workspace(ws.status(), source=binding)
                self.active_id = binding["id"]
            self.workspace = ws
            return await self._snapshot()
