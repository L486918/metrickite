"""Read-only semantic model visualization endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from metrickite_studio.api.deps import get_sources, get_workspace
from metrickite_studio.services.catalog import project
from metrickite_studio.services.sources import Sources
from metrickite_studio.services.workspace import Workspace

router = APIRouter(prefix="/api/model")


async def _describe(ws: Workspace) -> dict[str, Any]:
    if not ws.engine:
        detail = {**(ws.error or {}), "status": "failed", "model_path": str(ws.model)}
        raise HTTPException(422, detail=detail)
    return await asyncio.to_thread(project, ws.engine.catalog, ws.db, ws.strict_error)


@router.get("")
async def get_model(ws: Annotated[Workspace, Depends(get_workspace)]) -> dict[str, Any]:
    return await _describe(ws)


@router.post("/reload")
async def reload_model(sources: Annotated[Sources, Depends(get_sources)]) -> dict[str, Any]:
    return await _describe(await sources.reload())
