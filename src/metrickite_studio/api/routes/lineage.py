"""Offline cell lineage and paginated frame endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from metrickite.errors import SemanticEngineError

from metrickite_studio.api.deps import get_thread
from metrickite_studio.services.lineage import Lineage

router = APIRouter(prefix="/api/lineage")


async def _checked(fn, *args) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(fn, *args)
    except SemanticEngineError as exc:
        status = (
            404 if exc.code.endswith("NOT_FOUND") else 422 if exc.code.startswith("INVALID") else 409
        )
        raise HTTPException(
            status, {"code": exc.code, "message": exc.message, "verified_at_read": False}
        ) from exc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(
            409,
            {
                "code": "FRAME_EVIDENCE_MISMATCH",
                "message": "证据不可读或校验失败。",
                "verified_at_read": False,
            },
        ) from exc


@router.get("/cell")
async def cell_lineage(
    frame_id: str,
    column: str,
    thread: Annotated[dict[str, Any], Depends(get_thread)],
    row: int = Query(ge=0),
) -> dict[str, Any]:
    return await _checked(Lineage(thread).cell, frame_id, row, column)


@router.get("/frame")
async def frame_page(
    frame_id: str,
    thread: Annotated[dict[str, Any], Depends(get_thread)],
    cursor: str | None = None,
    page_size: int = Query(20, ge=1, le=1000),
) -> dict[str, Any]:
    return await _checked(Lineage(thread).page, frame_id, cursor, page_size)
