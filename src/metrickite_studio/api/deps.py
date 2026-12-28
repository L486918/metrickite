"""Typed FastAPI dependency providers and local-origin guard for Studio routes."""

from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request

from metrickite_studio.dal import StudioDB
from metrickite_studio.services.sources import Sources
from metrickite_studio.services.workspace import Workspace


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


async def local_only(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).hostname not in {"127.0.0.1", "localhost", "testserver"}:
        raise HTTPException(403, "请在本机打开 Studio。")
    if (
        request.method == "POST"
        and request.headers.get("content-type", "").split(";")[0] != "application/json"
    ):
        raise HTTPException(415, "请使用 JSON 提交数据源配置。")
