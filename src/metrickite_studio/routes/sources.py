"""Local DuckDB and semantic model binding endpoints."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..deps import get_sources
from ..sources import Sources, load_source


async def local_only(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).hostname not in {"127.0.0.1", "localhost", "testserver"}:
        raise HTTPException(403, "请在本机打开 Studio。")
    if (
        request.method == "POST"
        and request.headers.get("content-type", "").split(";")[0] != "application/json"
    ):
        raise HTTPException(415, "请使用 JSON 提交数据源配置。")


router = APIRouter(prefix="/api/sources", dependencies=[Depends(local_only)])


class Binding(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: str | None = None
    name: str = Field(min_length=1, max_length=80)
    db_path: str = Field(min_length=1, max_length=4096)
    model_path: str = Field(min_length=1, max_length=4096)


@router.get("")
async def list_sources(sources: Annotated[Sources, Depends(get_sources)]) -> dict[str, Any]:
    return await sources.snapshot()


@router.get("/files")
def list_files(kind: Literal["db", "model"]) -> list[str]:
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


@router.post("/test")
def test_source(
    data: Binding,
    sources: Annotated[Sources, Depends(get_sources)],
) -> dict[str, Any]:
    ws = load_source(data.model_path, data.db_path, sources.sessions_dir)
    assert ws.engine is not None
    catalog = ws.engine.catalog
    return {
        "model_name": catalog.model_name,
        "dataset_count": len(catalog.datasets),
        "metric_count": len(catalog.metrics),
        "strict": ws.strict_error is None,
    }


@router.post("")
async def save_source(
    data: Binding,
    sources: Annotated[Sources, Depends(get_sources)],
) -> dict[str, Any]:
    return await sources.change(source_id=data.id, values=data.model_dump())


@router.post("/{source_id}/activate")
async def activate_source(
    source_id: str,
    sources: Annotated[Sources, Depends(get_sources)],
) -> dict[str, Any]:
    return await sources.change(source_id=source_id)


@router.post("/{source_id}/remove")
async def remove_source(
    source_id: str,
    sources: Annotated[Sources, Depends(get_sources)],
) -> dict[str, Any]:
    return await sources.change(source_id=source_id, remove=True)
