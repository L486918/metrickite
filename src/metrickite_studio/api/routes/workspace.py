"""Health and active workspace lifecycle endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from metrickite_studio.api.deps import get_sources, get_workspace
from metrickite_studio.services.sources import Sources
from metrickite_studio.services.workspace import Workspace

router = APIRouter(prefix="/api")


@router.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@router.get("/workspace")
async def workspace(ws: Annotated[Workspace, Depends(get_workspace)]) -> dict[str, Any]:
    return ws.status()


@router.post("/workspace/reload")
async def reload_status(
    manager: Annotated[Sources, Depends(get_sources)],
) -> dict[str, Any]:
    return (await manager.reload()).status()
