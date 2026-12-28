"""Local DuckDB and semantic model binding endpoints."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from metrickite_studio.api.deps import get_sources, local_only
from metrickite_studio.services.sources import Sources, list_workspace_files, load_source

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
    return list_workspace_files(kind)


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
