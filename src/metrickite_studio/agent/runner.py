"""Singleton PydanticAI Vertical Data Agent using declarative @tool functions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from opentelemetry.trace import Status, StatusCode
from pydantic import Field
from pydantic_ai import Agent, AgentRetries, ModelRetry, RunContext
from pydantic_ai.models import Model

from metrickite.compiler.query import FilterClause, HavingClause, OrderClause, dump_clauses
from metrickite.errors import SemanticEngineError
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.frame_reader import read_frame

from metrickite_studio.agent.guardrails import StudioAnswer, resolve_answer
from metrickite_studio.agent.llm import configured_model
from metrickite_studio.agent.observability import (
    build_instrumentation_capability,
    record_answer_delivery_attributes,
    validation_span,
)
from metrickite_studio.agent.tracing import TraceCapability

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


@dataclass
class StudioDeps:
    """Per-turn domain dependencies injected into the singleton PydanticAI agent."""

    engine: AnalysisEngine
    session_id: str
    mode: Literal["strict", "normal"] = "strict"
    observer: TraceCapability | None = None
    resolved_answer: dict[str, Any] | None = None
    tracer_provider: Any | None = None


studio_agent: Agent[StudioDeps, StudioAnswer] = Agent(
    name="metrickite-studio",
    deps_type=StudioDeps,
    output_type=StudioAnswer,
    retries=AgentRetries(tools=2, output=3),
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
    with validation_span(
        retry=ctx.retry,
        max_retries=ctx.max_retries,
        mode=deps.mode,
        tracer_provider=deps.tracer_provider,
    ) as span:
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
            if span.is_recording():
                span.set_attribute("metrickite.validation.ok", False)
                span.set_attribute("metrickite.validation.will_retry", ctx.retry < ctx.max_retries)
                span.set_attribute("metrickite.validation.error", hint)
                span.set_status(Status(StatusCode.ERROR, hint))
            if deps.observer is not None:
                await deps.observer.record_validation_error(
                    ctx.retry, hint, max_retries=ctx.max_retries
                )
            raise ModelRetry(hint) from exc
        if span.is_recording():
            span.set_attribute("metrickite.validation.ok", True)
            record_answer_delivery_attributes(span, deps.resolved_answer)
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
        capabilities: list[Any] = []
        instrumentation = build_instrumentation_capability(tracer_provider=deps.tracer_provider)
        if instrumentation is not None:
            capabilities.append(instrumentation)
        if deps.observer is not None:
            capabilities.append(deps.observer)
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
