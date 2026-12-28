"""Shared offline helpers for Studio unit, integration, and E2E tests."""

from __future__ import annotations

import json
from typing import Any

from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from metrickite_studio.agent import StudioDeps, TraceCapability
from metrickite_studio.dal import StudioDB

DATES = {
    "current_start": "2026-07-01",
    "current_end": "2026-08-01",
    "baseline_start": "2026-06-01",
    "baseline_end": "2026-07-01",
}
QUERY = {"metrics": ["gross_sales"], "start_date": "2026-07-01", "end_date": "2026-08-01"}


async def make_deps(ws: Any, events: list[tuple[str, dict[str, Any]]]) -> StudioDeps:
    db = StudioDB(ws.store.base_dir.parent / "studio.db")
    await db.initialize()
    await db.save_workspace(ws.status())
    sid = ws.store.create_session()
    thread = await db.create_thread(ws.id, sid, "Sales")
    mid = await db.begin_turn(thread["id"], "销售额", "strict")
    observer = TraceCapability(db, mid, lambda name, data: events.append((name, data)))
    return StudioDeps(engine=ws.engine, session_id=sid, observer=observer)


def binding(token: str = "a", **kwargs: Any) -> dict[str, Any]:
    return {"token": token, "frame_id": "f_001", "column": "gross_sales", "row": 0, **kwargs}


def scripted_model(calls: list[tuple[str, dict[str, Any]]], answer: dict[str, Any]) -> FunctionModel:
    remaining = iter(calls)

    def respond(messages: Any, info: Any) -> ModelResponse:
        name, args = next(remaining, (info.output_tools[0].name, answer))
        return ModelResponse(parts=[ToolCallPart(name, args)])

    return FunctionModel(respond)


def ask(client: Any, prompt: str = "销售") -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    thread = client.post("/api/threads", json={"title": prompt}).json()
    response = client.post(f"/api/threads/{thread['id']}/turns", json={"prompt": prompt})
    assert response.headers["content-type"].startswith("text/event-stream"), response.text
    return thread, [
        (block.splitlines()[0][7:], json.loads(block.splitlines()[1][6:]))
        for block in response.text.strip().split("\n\n")
    ]
