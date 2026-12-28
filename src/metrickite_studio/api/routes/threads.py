"""Thread, message, trace, and SSE turn endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from metrickite_studio.api.deps import (
    get_active_threads,
    get_agent_model,
    get_db,
    get_thread,
    get_workspace,
)
from metrickite_studio.dal import StudioDB
from metrickite_studio.services.turns import stream_turn
from metrickite_studio.services.workspace import Workspace

router = APIRouter(prefix="/api")


class ThreadRequest(BaseModel):
    title: str = Field(default="新对话", max_length=128)
    workspace_id: str | None = None


class TurnRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=16000)
    mode: Literal["normal", "strict"] = "strict"


@router.get("/threads")
async def list_threads(db: Annotated[StudioDB, Depends(get_db)]) -> list[dict[str, Any]]:
    return await db.threads()


@router.post("/threads", status_code=201)
async def create_thread(
    db: Annotated[StudioDB, Depends(get_db)],
    ws: Annotated[Workspace, Depends(get_workspace)],
    data: ThreadRequest | None = None,
) -> dict[str, Any]:
    if data and data.workspace_id is not None and data.workspace_id != ws.id:
        raise HTTPException(409, "数据源已在其他页面切换，请刷新后再提问。")
    thread = await db.create_thread(
        ws.id, await asyncio.to_thread(ws.store.create_session), (data or ThreadRequest()).title
    )
    return {k: v for k, v in thread.items() if k not in {"sessions_dir", "db_path"}}


@router.get("/threads/{thread_id}/messages")
async def list_messages(
    thread_id: str,
    db: Annotated[StudioDB, Depends(get_db)],
    _thread: Annotated[dict[str, Any], Depends(get_thread)],
) -> list[dict[str, Any]]:
    return await db.messages(thread_id)


@router.delete("/threads/{thread_id}", status_code=204)
async def delete_thread(
    thread_id: str,
    db: Annotated[StudioDB, Depends(get_db)],
    _thread: Annotated[dict[str, Any], Depends(get_thread)],
    active: Annotated[set[str], Depends(get_active_threads)],
) -> None:
    if thread_id in active:
        raise HTTPException(409, "对话正在执行，无法删除。")
    await db.delete_thread(thread_id)


@router.get("/messages/{message_id}/trace")
async def get_trace(
    message_id: str,
    db: Annotated[StudioDB, Depends(get_db)],
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
) -> dict[str, Any]:
    if not await db.message(message_id):
        raise HTTPException(404, "消息不存在")
    steps = await db.trace(message_id, offset, limit + 1)
    return {"steps": steps[:limit], "next_offset": offset + limit if len(steps) > limit else None}


@router.post("/threads/{thread_id}/turns")
async def run_turn(
    thread_id: str,
    data: TurnRequest,
    db: Annotated[StudioDB, Depends(get_db)],
    ws: Annotated[Workspace, Depends(get_workspace)],
    thread: Annotated[dict[str, Any], Depends(get_thread)],
    active: Annotated[set[str], Depends(get_active_threads)],
    agent_model: Annotated[Any, Depends(get_agent_model)],
) -> StreamingResponse:
    if not ws.status()["ready"] or thread["workspace_id"] != ws.id:
        raise HTTPException(409, "当前工作区未就绪或已切换，请检查模型、数据源并新建对话。")
    if thread_id in active:
        raise HTTPException(409, "对话正在执行。")
    active.add(thread_id)
    try:
        prior = await db.messages(thread_id)
        message_id = await db.begin_turn(thread_id, data.prompt, data.mode)
        return StreamingResponse(
            stream_turn(
                db=db,
                active=active,
                agent_model=agent_model,
                ws=ws,
                thread=thread,
                message_id=message_id,
                prompt=data.prompt,
                mode=data.mode,
                prior=prior,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except BaseException:
        active.discard(thread_id)
        raise
