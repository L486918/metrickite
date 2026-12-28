"""Singleton PydanticAI agent using declarative @tool functions and TraceCapability."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from urllib.request import getproxies

from dotenv import dotenv_values
from httpx2 import AsyncHTTPTransport
from pydantic import BaseModel, Field
from pydantic_ai import Agent, AgentRetries, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.models import Model, create_async_httpx2_client
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider

from metrickite.compiler.query import FilterClause, HavingClause, OrderClause, dump_clauses
from metrickite.errors import SemanticEngineError
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.frame_reader import read_frame

from .answer import StudioAnswer, resolve_answer
from .db import StudioDB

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

STUDIO_INSTRUCTIONS = (
    "你是 MetricKite（溯鸢）本地数据分析助手。使用语义层工具探索口径并查询数据，"
    "所有日期范围均采用左闭右开 [start, end)。\n"
    "1. 列举或分类可用指标时，调用 search_metrics（query 留空）获取完整目录；"
    "仅需指标清单时不要逐项调用 describe_metric。\n"
    "2. 正式回答中每个具体业务数字都必须在 template 里使用唯一的 {token} 占位符，"
    "并在 bindings 中提供对应 frame_id、row（从 0 开始）和 column。严禁手写未绑定的计算结果。\n"
    "3. 展示多行明细或排行时，优先在 tables 中引用已保存的 frame_id 和列名"
    "（排行需先在查询时按指标 desc 排序，再设 ranked=true），由系统确定性渲染。\n"
    "4. 涉及比例或同比可用 percent/signed_percent，金额可用 amount；"
    "口径限制或截断说明写入 caveats，且 caveats 中不要包含 {token} 占位符。\n"
    "5. 无法获取可靠证据时，直接用文字说明原因，不要编造数字。"
)


class ConfigurationError(ValueError):
    """Raised when required LLM environment variables or .env entries are missing or invalid."""


def configured_model() -> OpenAIChatModel:
    """Resolve the OpenAI-compatible chat model from os.environ (falling back to cwd .env)."""
    env_path = Path.cwd() / ".env"
    file_values: dict[str, str | None] = {}
    if env_path.is_file():
        try:
            file_values = dotenv_values(env_path, interpolate=False, encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ConfigurationError("无法读取启动目录下的 .env，请检查文件权限和 UTF-8 编码。") from exc

    def setting(name: str) -> str:
        # Workspace .env takes precedence over shell env so stale shell exports
        # never mix providers (e.g. shell OPENAI_BASE_URL with .env DeepSeek key).
        file_val = (file_values.get(name) or "").strip()
        if file_val:
            return file_val
        return (os.getenv(name) or "").strip()

    raw_model = setting("METRICKITE_STUDIO_MODEL")
    api_key = setting("OPENAI_API_KEY")
    base_url = setting("OPENAI_BASE_URL").rstrip("/")
    if not api_key or not raw_model:
        raise ConfigurationError(
            "请设置 METRICKITE_STUDIO_MODEL 和 OPENAI_API_KEY（环境变量或启动目录下的 .env），"
            "兼容网关另设 OPENAI_BASE_URL。"
        )

    is_deepseek_prefix = raw_model.startswith("deepseek:")
    model_name = raw_model.removeprefix("openai:").removeprefix("deepseek:")
    scheme = "https"
    hostname: str | None = None
    if base_url:
        endpoint = urlsplit(base_url)
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.path.endswith("/chat/completions")
            or endpoint.query
            or endpoint.fragment
        ):
            raise ConfigurationError(
                "OPENAI_BASE_URL 请填写服务根地址（http/https），去掉 /chat/completions 和查询参数。"
            )
        scheme = endpoint.scheme
        hostname = endpoint.hostname

    http_client = None
    if setting("METRICKITE_STUDIO_IPV4") == "1":
        proxies = getproxies()
        if not (proxies.get(scheme) or proxies.get("all")):
            http_client = create_async_httpx2_client(
                transport=AsyncHTTPTransport(local_address="0.0.0.0")
            )

    if hostname == "api.deepseek.com" or (is_deepseek_prefix and not base_url):
        provider = DeepSeekProvider(
            api_key=api_key,
            base_url=base_url or "https://api.deepseek.com",
            http_client=http_client,
        )
        return OpenAIChatModel(
            model_name,
            provider=provider,
            settings={"thinking": False},
            profile=OpenAIModelProfile(openai_chat_thinking_false_body={"thinking": {"type": "disabled"}}),
        )
    provider = OpenAIProvider(api_key=api_key, base_url=base_url or None, http_client=http_client)
    return OpenAIChatModel(model_name, provider=provider)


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


@dataclass
class StudioDeps:
    """Per-turn domain dependencies injected into the singleton PydanticAI agent."""

    engine: AnalysisEngine
    session_id: str
    mode: Literal["strict", "normal"] = "strict"
    observer: TraceCapability | None = None
    resolved_answer: dict[str, Any] | None = None


class TraceCapability(AbstractCapability[StudioDeps]):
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

    async def wrap_tool_execute(
        self,
        ctx: RunContext[StudioDeps],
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

    async def record_validation_error(self, retry: int, message: str) -> None:
        self.step += 1
        event = "validation_retry" if retry == 0 else "validation_failed"
        await self.db.add_step(
            self.message_id, self.step, event, {}, {"message": message}, None, 0, "error"
        )
        if retry == 0:
            self.emit(event, {"step": self.step, "message": message})


studio_agent: Agent[StudioDeps, StudioAnswer] = Agent(
    deps_type=StudioDeps,
    output_type=StudioAnswer,
    retries=AgentRetries(tools=2, output=1),
    instructions=STUDIO_INSTRUCTIONS,
)


async def _run_core(fn: Callable[..., dict[str, Any]], /, **kwargs: Any) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(fn, **kwargs)
    except SemanticEngineError as exc:
        return exc.to_dict()
    except (ValueError, OSError, KeyError, TypeError):
        return {"ok": False, "code": "INVALID_TOOL_INPUT", "message": "请检查工具参数和本地数据。"}


@studio_agent.tool
async def search_metrics(
    ctx: RunContext[StudioDeps],
    query: str = "",
    layer: str | None = None,
    tag: str | None = None,
) -> dict[str, Any]:
    """Search metrics in the semantic catalog by name, synonym, or description.

    Args:
        query: Search keyword. Pass an empty string to list all available metrics.
        layer: Optional business layer filter.
        tag: Optional tag filter.
    """
    return await _run_core(ctx.deps.engine.search_metrics, query=query, layer=layer, tag=tag)


@studio_agent.tool
async def describe_metric(ctx: RunContext[StudioDeps], metric_name: str) -> dict[str, Any]:
    """Retrieve a metric's formula, unit, reachable dimensions, and guardrails.

    Args:
        metric_name: Exact metric identifier from search_metrics.
    """
    return await _run_core(ctx.deps.engine.describe_metric, metric_name=metric_name)


@studio_agent.tool
async def query_metrics(
    ctx: RunContext[StudioDeps],
    metrics: list[str],
    dimensions: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    time_grain: str = "total",
    time_dimension: str | None = None,
    filters: list[FilterClause] | None = None,
    having: list[HavingClause] | None = None,
    order_by: list[OrderClause] | None = None,
    explicit_paths: dict[str, list[str]] | None = None,
    limit: Annotated[int, Field(ge=1, le=10000)] = 1000,
) -> dict[str, Any]:
    """Run a deterministic semantic query and persist the result frame.

    Args:
        metrics: One or more metric names to aggregate.
        dimensions: Optional qualified dimensions in ``dataset.field`` form.
        start_date: Inclusive ISO start date or datetime for ``[start_date, end_date)``.
        end_date: Exclusive ISO end date or datetime.
        time_grain: Aggregation grain such as ``total``, ``day``, ``week``, ``month``.
        time_dimension: Optional explicit time dimension when multiple exist.
        filters: Optional row-level filter predicates.
        having: Optional post-aggregation metric predicates.
        order_by: Optional sorting clauses applied before LIMIT.
        explicit_paths: Optional join path disambiguation map.
        limit: Maximum grouped rows to save (1..10000).
    """
    return await _run_core(
        ctx.deps.engine.query_metrics,
        session_id=ctx.deps.session_id,
        metrics=metrics,
        dimensions=dimensions,
        start_date=start_date,
        end_date=end_date,
        time_grain=time_grain,
        time_dimension=time_dimension,
        filters=dump_clauses(filters),
        having=dump_clauses(having),
        order_by=dump_clauses(order_by),
        explicit_paths=explicit_paths,
        limit=limit,
    )


@studio_agent.tool
async def compare_periods(
    ctx: RunContext[StudioDeps],
    metrics: list[str],
    current_start: str,
    current_end: str,
    baseline_start: str,
    baseline_end: str,
    dimensions: list[str] | None = None,
    time_dimension: str | None = None,
    filters: list[FilterClause] | None = None,
    order_by: list[OrderClause] | None = None,
    limit: Annotated[int, Field(ge=1, le=10000)] | None = None,
    explicit_paths: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Compare metrics across two half-open ISO date ranges with parent frame lineage.

    Args:
        metrics: One or more metric names to compare.
        current_start: Inclusive start date of the current period.
        current_end: Exclusive end date of the current period.
        baseline_start: Inclusive start date of the baseline period.
        baseline_end: Exclusive end date of the baseline period.
        dimensions: Optional qualified grouping dimensions.
        time_dimension: Optional explicit time dimension.
        filters: Optional row-level filter predicates applied to both periods.
        order_by: Optional sorting clauses on the comparison frame.
        limit: Optional Top-N limit after full comparison.
        explicit_paths: Optional join path disambiguation map.
    """
    return await _run_core(
        ctx.deps.engine.compare_periods,
        session_id=ctx.deps.session_id,
        metrics=metrics,
        current_start=current_start,
        current_end=current_end,
        baseline_start=baseline_start,
        baseline_end=baseline_end,
        dimensions=dimensions,
        time_dimension=time_dimension,
        filters=dump_clauses(filters),
        order_by=dump_clauses(order_by),
        limit=limit,
        explicit_paths=explicit_paths,
    )


@studio_agent.tool
async def breakdown_contribution(
    ctx: RunContext[StudioDeps],
    metric: str,
    by_dimension: str,
    current_start: str,
    current_end: str,
    baseline_start: str,
    baseline_end: str,
    time_dimension: str | None = None,
    filters: list[FilterClause] | None = None,
    explicit_paths: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Decompose period-over-period metric change along a qualified dimension.

    Args:
        metric: Additive metric or ratio metric with ``ratio_components``.
        by_dimension: Qualified dimension in ``dataset.field`` form.
        current_start: Inclusive start date of the current period.
        current_end: Exclusive end date of the current period.
        baseline_start: Inclusive start date of the baseline period.
        baseline_end: Exclusive end date of the baseline period.
        time_dimension: Optional explicit time dimension.
        filters: Optional row-level filter predicates.
        explicit_paths: Optional join path disambiguation map.
    """
    return await _run_core(
        ctx.deps.engine.breakdown_contribution,
        session_id=ctx.deps.session_id,
        metric=metric,
        by_dimension=by_dimension,
        current_start=current_start,
        current_end=current_end,
        baseline_start=baseline_start,
        baseline_end=baseline_end,
        time_dimension=time_dimension,
        filters=dump_clauses(filters),
        explicit_paths=explicit_paths,
    )


@studio_agent.tool
async def read_frame_rows(
    ctx: RunContext[StudioDeps],
    frame_id: str,
    cursor: str | None = None,
    page_size: Annotated[int, Field(ge=1, le=1000)] = 20,
) -> dict[str, Any]:
    """Read saved rows from an existing frame without re-running SQL.

    Args:
        frame_id: Saved frame identifier in the current session.
        cursor: Optional pagination cursor returned by a previous call.
        page_size: Number of rows to return per page (1..1000).
    """
    return await _run_core(
        read_frame,
        store=ctx.deps.engine.session_store,
        session_id=ctx.deps.session_id,
        frame_id=frame_id,
        cursor=cursor,
        page_size=page_size,
        delivery_mode="page",
    )


@studio_agent.output_validator
async def validate_studio_answer(ctx: RunContext[StudioDeps], output: StudioAnswer) -> StudioAnswer:
    deps = ctx.deps
    try:
        deps.resolved_answer = await asyncio.to_thread(
            resolve_answer,
            output,
            deps.engine.session_store,
            deps.session_id,
            allow_literals=(deps.mode == "normal" or ctx.retry > 0),
            catalog=deps.engine.catalog,
        )
    except (SemanticEngineError, ValueError, OSError, KeyError, IndexError) as exc:
        hint = (
            str(exc)
            if isinstance(exc, (SemanticEngineError, ValueError))
            else "证据不可用，请重新查询。"
        )
        if deps.observer is not None:
            await deps.observer.record_validation_error(ctx.retry, hint)
        raise ModelRetry(hint) from exc
    return output


async def analyze(
    prompt: str,
    deps: StudioDeps,
    *,
    model: Model | str | None = None,
    history: list[Any] | None = None,
) -> dict[str, Any]:
    """Run the singleton Studio agent for one turn and return the verified delivery payload."""
    async with AsyncExitStack() as stack:
        active_model: Model | str
        if model is None:
            built = configured_model()
            stack.push_async_callback(built.client.close)
            active_model = built
        else:
            active_model = model
        capabilities = [deps.observer] if deps.observer is not None else ()
        await studio_agent.run(
            prompt,
            deps=deps,
            model=active_model,
            message_history=history,
            capabilities=capabilities,
        )
    if deps.resolved_answer is None:
        raise RuntimeError("Agent completed without a validated delivery payload.")
    return deps.resolved_answer
