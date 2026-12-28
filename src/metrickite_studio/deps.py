"""Typed FastAPI dependency providers for Studio routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from .db import StudioDB
from .sources import Sources
from .workspace import Workspace


def get_db(request: Request) -> StudioDB:
    return request.app.state.db


def get_sources(request: Request) -> Sources:
    return request.app.state.sources


def get_workspace(sources: Annotated[Sources, Depends(get_sources)]) -> Workspace:
    return sources.workspace


def get_active_threads(request: Request) -> set[str]:
    return request.app.state.active


def get_agent_model(request: Request) -> Any:
    return request.app.state.model


async def get_thread(thread_id: str, db: Annotated[StudioDB, Depends(get_db)]) -> dict[str, Any]:
    thread = await db.thread(thread_id)
    if not thread:
        raise HTTPException(404, "对话不存在")
    return thread
