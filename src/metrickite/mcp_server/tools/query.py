"""Semantic search, SQL compilation, query execution, comparison, and attribution MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from metrickite.compiler.query import OrderClause, dump_order
from metrickite.mcp_server.state import MCPWorkspaceState, no_model_error
from metrickite.runtime.engine import AnalysisEngine


def register_query_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    @tool()
    def search_metrics(query: str, layer: str | None = None, tag: str | None = None) -> dict[str, Any]:
        """Search semantic catalog metrics by keyword, synonym, or ai_context, optionally filtered by layer or tag."""
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.search_metrics(query=query, layer=layer, tag=tag)

    @tool()
    def describe_metric(metric_name: str) -> dict[str, Any]:
        """Inspect a metric's definition, expression, Ossie datatype, additivity, guardrails, allowed grains, and reachable dimensions."""
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.describe_metric(metric_name=metric_name)

    @tool(annotations={"readOnlyHint": True})
    def explain_query(
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Dry-run plan and compile a metric query into dialect SQL and join paths without querying the database."""
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.explain_query(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=dump_order(order_by),
            explicit_paths=explicit_paths,
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def query_metrics(
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Run a metric query over [start_date, end_date) and save a frame. Prefer this MCP tool over shell CLI; cite the returned citation in user-facing answers."""
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.query_metrics(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=dump_order(order_by),
            explicit_paths=explicit_paths,
            session_id=session_id,
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def compare_periods(
        metrics: list[str],
        current_start: str,
        current_end: str,
        baseline_start: str,
        baseline_end: str,
        dimensions: list[str] | None = None,
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        order_by: list[OrderClause] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Outer-align and compare current vs baseline metrics with cell-level calculation lineage.

        Use order_by on <metric>_abs_change or <metric>_rel_change and limit for deterministic
        Top-N. The relative change is a decimal ratio, so display 0.117 as 11.7%. Never replace
        this calculation with shell SQL, Python or mental arithmetic. Cite the returned citation.
        """
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.compare_periods(
            metrics=metrics,
            dimensions=dimensions,
            current_start=current_start,
            current_end=current_end,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
            time_dimension=time_dimension,
            filters=filters,
            explicit_paths=explicit_paths,
            session_id=session_id,
            order_by=dump_order(order_by),
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def breakdown_contribution(
        metric: str,
        current_start: str,
        current_end: str,
        baseline_start: str,
        baseline_end: str,
        by_dimension: str,
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Decompose period-over-period change along `by_dimension` (additive delta or exact Rate/Mix). Prefer this MCP tool over manual Python; cite the returned citation in user-facing answers."""
        engine: AnalysisEngine | None = state.engine
        if engine is None:
            return no_model_error()
        return engine.breakdown_contribution(
            metric=metric,
            current_start=current_start,
            current_end=current_end,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
            by_dimension=by_dimension,
            time_dimension=time_dimension,
            filters=filters,
            explicit_paths=explicit_paths,
            session_id=session_id,
        )
