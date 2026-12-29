"""SSE turn producer with sanitized provider errors."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from time import perf_counter
from typing import Any, Literal

from opentelemetry.trace import Status, StatusCode
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelHTTPError,
    ModelTimeoutError,
    UnexpectedModelBehavior,
)

from metrickite_studio.agent import (
    ConfigurationError,
    StudioDeps,
    TraceCapability,
    analyze,
    build_history,
)
from metrickite_studio.agent.observability import (
    include_content_enabled,
    record_answer_delivery_attributes,
    studio_turn_span,
)
from metrickite_studio.dal import StudioDB
from metrickite_studio.services.workspace import Workspace

logger = logging.getLogger(__name__)

_HTTP_STATUS_MESSAGES = {
    401: "模型服务鉴权失败，请检查 OPENAI_API_KEY。",
    402: "模型服务余额不足，请检查账户余额。",
    403: "模型服务拒绝访问，请检查 API 密钥权限。",
    404: "找不到模型或接口，请检查模型名和服务地址。",
    429: "模型请求受限，请检查额度或稍后重试。",
}


def sanitize_model_error(exc: Exception) -> dict[str, str]:
    """Sanitize provider exceptions so credentials and prompts never leak to the client."""
    code = type(exc).__name__
    if isinstance(exc, ConfigurationError):
        return {"code": code, "message": str(exc)}
    if isinstance(exc, ModelHTTPError):
        message = _HTTP_STATUS_MESSAGES.get(
            exc.status_code, "模型服务请求失败，请检查模型配置或稍后重试。"
        )
        reason = f"{code} · HTTP {exc.status_code}"
        body = exc.body
        api_msg = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                api_msg = err["message"]
            elif isinstance(body.get("message"), str):
                api_msg = body["message"]
        if api_msg and exc.status_code not in {401, 403}:
            reason = f"{reason} · {api_msg[:200]}"
        return {"code": code, "message": message, "reason": reason}
    if isinstance(exc, (ModelTimeoutError, TimeoutError)):
        return {"code": code, "message": "模型请求超时，请检查网络或稍后重试。", "reason": code}
    if isinstance(exc, ModelConnectionError):
        reason = f"{code} · {exc.phase}" if exc.phase else code
        return {
            "code": code,
            "message": "无法连接模型服务，请检查 OPENAI_BASE_URL、网络和代理。",
            "reason": reason,
        }
    if isinstance(exc, UnexpectedModelBehavior):
        return {
            "code": code,
            "message": "模型输出未通过验证，请检查问题和数字引用后重试。",
            "reason": code,
        }
    if isinstance(exc, ModelAPIError):
        return {
            "code": code,
            "message": "模型调用失败，请检查模型名和服务地址。",
            "reason": code,
        }
    return {"code": code, "message": "分析失败，请检查执行记录和数据源。", "reason": code}


_error_detail = sanitize_model_error


async def stream_turn(
    *,
    db: StudioDB,
    active: set[str],
    agent_model: Any,
    ws: Workspace,
    thread: dict[str, Any],
    message_id: str,
    prompt: str,
    mode: Literal["strict", "normal"],
    prior: list[dict[str, Any]],
    tracer_provider: Any | None = None,
) -> AsyncIterator[str]:
    """Run one analysis turn, streaming PydanticAI tool and validation events as SSE."""
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    def emit(name: str, data: dict[str, Any]) -> None:
        queue.put_nowait((name, {"message_id": message_id, **data}))

    assert ws.engine is not None
    observer = TraceCapability(db, message_id, emit)
    deps = StudioDeps(
        engine=ws.engine,
        session_id=thread["metrickite_session_id"],
        mode=mode,
        observer=observer,
        tracer_provider=tracer_provider,
    )

    async def run() -> None:
        started = perf_counter()
        with studio_turn_span(
            thread_id=thread["id"],
            session_id=thread["metrickite_session_id"],
            message_id=message_id,
            mode=mode,
            prompt=prompt,
            workspace_id=thread.get("workspace_id"),
            tracer_provider=tracer_provider,
        ) as turn_span:
            try:
                answer = await analyze(prompt, deps, model=agent_model, history=build_history(prior))
            except Exception as exc:  # noqa: BLE001 - sanitize provider errors inside the SSE stream
                detail = sanitize_model_error(exc)
                message = detail["message"]
                reason = detail.get("reason")
                if turn_span.is_recording():
                    turn_span.set_attribute("metrickite.error_code", detail["code"])
                    if observer.last_validation_error:
                        turn_span.set_attribute(
                            "metrickite.last_validation_error", observer.last_validation_error
                        )
                    turn_span.set_status(Status(StatusCode.ERROR, reason or detail["code"]))
                extra = (
                    f" | last_validation_error={observer.last_validation_error}"
                    if observer.last_validation_error
                    else ""
                )
                logger.error(
                    "Studio analysis failed [%s] %s %s%s",
                    message_id,
                    reason or detail["code"],
                    message,
                    extra,
                )
                observer.step += 1
                await db.add_step(
                    message_id,
                    observer.step,
                    "error",
                    {},
                    detail,
                    None,
                    round((perf_counter() - started) * 1000),
                    "error",
                )
                await db.finish(
                    message_id, f"{message}\n\n{reason}" if reason else message, status="error"
                )
                emit("error", detail)
            else:
                if turn_span.is_recording():
                    record_answer_delivery_attributes(turn_span, answer)
                    if include_content_enabled():
                        turn_span.set_attribute("langfuse.trace.output", answer["template"])
                await db.finish(message_id, **answer)
                emit("answer_final", answer)
            finally:
                queue.put_nowait(None)

    task = asyncio.create_task(run())
    try:
        while (item := await queue.get()) is not None:
            name, data = item
            yield f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await db.finish(message_id, "连接已断开。", status="error")
        active.discard(thread["id"])
