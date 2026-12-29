"""PydanticAI capability recording tool execution traces and emitting SSE events."""

from __future__ import annotations

from collections.abc import Callable
from time import perf_counter
from typing import Any

from pydantic import BaseModel
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability

from metrickite.observability import enrich_tool_span
from metrickite_studio.dal import StudioDB

_STRIPPED_RESULT_KEYS = frozenset({"cell_evidence_ids", "compiled_sql", "limit_probe_sql"})
_SUMMARY_KEYS = (
    "code",
    "message",
    "row_count",
    "returned_row_count",
    "count",
    "metric_count",
    "limit_truncated",
    "parent_frame_ids",
)


def _json_safe_args(args: dict[str, Any]) -> dict[str, Any]:
    def convert(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump()
        if isinstance(value, list):
            return [convert(item) for item in value]
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        return value

    return {key: convert(val) for key, val in args.items() if val is not None}


def _strip_large_fields(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in _STRIPPED_RESULT_KEYS}


class TraceCapability(AbstractCapability[Any]):
    """PydanticAI capability that records tool execution traces and emits SSE progress events."""

    def __init__(
        self,
        db: StudioDB,
        message_id: str,
        emit: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self.db = db
        self.message_id = message_id
        self.emit = emit
        self.step = 0
        self.last_validation_error: str | None = None

    async def wrap_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: Any,
        tool_def: Any,
        args: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
    ) -> Any:
        self.step += 1
        step = self.step
        name = tool_def.name
        safe_args = _json_safe_args(args)
        event = {"step": step, "tool": name}
        self.emit("step_start", event)
        self.emit("tool_call", {**event, "args": safe_args})

        started = perf_counter()
        try:
            result = await handler(args)
        except Exception as exc:
            elapsed = round((perf_counter() - started) * 1000)
            summary = {"code": type(exc).__name__, "message": str(exc)}
            await self.db.add_step(self.message_id, step, name, safe_args, summary, None, elapsed, "error")
            self.emit(
                "tool_result",
                {**event, "frame_id": None, "elapsed_ms": elapsed, "status": "error", "summary": summary},
            )
            raise

        elapsed = round((perf_counter() - started) * 1000)
        if isinstance(result, dict):
            enrich_tool_span(name, result)
            summary = {k: result[k] for k in _SUMMARY_KEYS if k in result}
            frame_id = result.get("frame_id")
            status = "ok" if result.get("ok") else "error"
            model_result = _strip_large_fields(result)
        else:
            summary = {}
            frame_id = None
            status = "ok"
            model_result = result

        await self.db.add_step(self.message_id, step, name, safe_args, summary, frame_id, elapsed, status)
        self.emit(
            "tool_result",
            {**event, "frame_id": frame_id, "elapsed_ms": elapsed, "status": status, "summary": summary},
        )
        return model_result

    async def record_validation_error(
        self, retry: int, message: str, *, max_retries: int = 1
    ) -> None:
        self.step += 1
        self.last_validation_error = message
        retrying = retry < max_retries
        event = "validation_retry" if retrying else "validation_failed"
        await self.db.add_step(
            self.message_id, self.step, event, {}, {"message": message}, None, 0, "error"
        )
        if retrying:
            self.emit(event, {"step": self.step, "message": message})
