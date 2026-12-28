"""Multi-frame analysis workflows extracted from AnalysisEngine."""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from metrickite.analysis.operators import (
    compare_periods_df,
    compute_additive_contribution,
    compute_rate_mix_contribution,
)
from metrickite.compiler.query import FilterClause, MetricQuery
from metrickite.errors import SemanticEngineError, StructuredQueryError, suggest_candidates
from metrickite.runtime.delivery import frame_payload, parse_order_by, sort_frame
from metrickite.runtime.derived_lineage import (
    attach_compare_cell_calculations,
    breakdown_cell_calculations,
    frame_indexes,
)
from metrickite.runtime.evidence import UNKNOWN_DATA_VERSION

if TYPE_CHECKING:
    from metrickite.runtime.engine import AnalysisEngine


def _analysis_lineage(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    return {
        "execution_source": "analysis",
        "limit_truncated": current["limit_truncated"] or baseline["limit_truncated"],
        "business_scope": {
            "current": current["business_scope"],
            "baseline": baseline["business_scope"],
        },
        "compiled_sql": (
            f"-- CURRENT:\n{current['compiled_sql']}\n\n"
            f"-- BASELINE:\n{baseline['compiled_sql']}"
        ),
        "parent_frame_ids": [current["frame_id"], baseline["frame_id"]],
    }


def run_compare_periods(
    engine: AnalysisEngine,
    *,
    engine_version: str,
    parse_dt: Any,
    parse_filters: Any,
    metrics: list[str],
    dimensions: list[str] | None = None,
    current_start: str | date | datetime,
    current_end: str | date | datetime,
    baseline_start: str | date | datetime,
    baseline_end: str | date | datetime,
    time_dimension: str | None = None,
    filters: list[dict[str, Any]] | None = None,
    explicit_paths: dict[str, list[str]] | None = None,
    session_id: str | None = None,
    order_by: list[dict[str, Any]] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Compare metrics across two half-open ranges with cell-level calculation lineage."""
    try:
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000
        ):
            raise StructuredQueryError(
                "INVALID_COMPARE_LIMIT", "compare_periods limit must be an integer from 1 to 10000.",
            )
        c_start = parse_dt(current_start, "current_start")
        c_end = parse_dt(current_end, "current_end")
        b_start = parse_dt(baseline_start, "baseline_start")
        b_end = parse_dt(baseline_end, "baseline_end")
        filter_clauses: list[FilterClause] = parse_filters(filters)
        dims = list(dict.fromkeys(dimensions or []))
        unique_metrics = list(dict.fromkeys(metrics))
        paths = dict(explicit_paths or {})
        period_days = max((c_end - c_start).days, (b_end - b_start).days)
        if period_days > 366:
            raise StructuredQueryError(
                "COMPARE_TIME_RANGE_TOO_WIDE",
                "Each compare_periods range may cover at most one full calendar year.",
                expected="<= 366 days per period",
                received={"current_days": (c_end - c_start).days, "baseline_days": (b_end - b_start).days},
                repair_hint="Split a multi-year investigation into separate comparisons.",
            )

        comparison_planner = engine.planner
        if period_days == 366:
            comparison_planner = copy(engine.planner)
            comparison_planner.catalog = replace(
                engine.catalog,
                datasets={
                    name: replace(
                        dataset,
                        max_range_days=(
                            366 if dataset.max_range_days == 365 else dataset.max_range_days
                        ),
                    )
                    for name, dataset in engine.catalog.datasets.items()
                },
            )

        cur_query = MetricQuery(
            metrics=unique_metrics,
            dimensions=dims,
            time_range=(c_start, c_end),  # type: ignore[arg-type]
            time_grain="total",
            time_dimension=time_dimension,
            filters=filter_clauses,
            explicit_paths=paths,
            limit=10000,
        )
        base_query = MetricQuery(
            metrics=unique_metrics,
            dimensions=dims,
            time_range=(b_start, b_end),  # type: ignore[arg-type]
            time_grain="total",
            time_dimension=time_dimension,
            filters=filter_clauses,
            explicit_paths=paths,
            limit=10000,
        )
        cur_plan = comparison_planner.plan(cur_query)
        base_plan = comparison_planner.plan(base_query)
        with engine.executor.snapshot():
            cur_df, cur_lineage = engine._execute_plan(cur_plan)
            base_df, base_lineage = engine._execute_plan(base_plan)
        parent_frames_complete = not (
            cur_lineage["limit_truncated"] or base_lineage["limit_truncated"]
        )
        if limit is not None and not parent_frames_complete:
            raise StructuredQueryError(
                "COMPARE_TOP_N_SOURCE_INCOMPLETE",
                "Top-N comparison requires complete current and baseline candidate frames.",
                repair_hint=(
                    "Narrow the dimensions or filters to at most 10000 candidate groups per period. "
                    "MetricKite will not rank a truncated candidate set."
                ),
            )
        compared_df = compare_periods_df(cur_df, base_df, dims, unique_metrics)
        order = parse_order_by(order_by)
        compared_df = sort_frame(compared_df, order).reset_index(drop=True)
        truncated = limit is not None and len(compared_df) > limit
        if limit is not None:
            compared_df = compared_df.head(limit).reset_index(drop=True)

        sid = engine.session_store.ensure_session(session_id)
        cur_meta = engine.session_store.save_frame(
            sid,
            cur_df,
            operation="compare_periods_current",
            catalog_version=engine.catalog.version_hash,
            **cur_lineage,
        )
        base_meta = engine.session_store.save_frame(
            sid,
            base_df,
            operation="compare_periods_baseline",
            catalog_version=engine.catalog.version_hash,
            **base_lineage,
        )
        current_index = frame_indexes(
            cur_meta["frame_id"], cur_df, cur_meta, dims, unique_metrics,
        )
        baseline_index = frame_indexes(
            base_meta["frame_id"], base_df, base_meta, dims, unique_metrics,
        )
        cell_calculations = attach_compare_cell_calculations(
            compared_df, cur_meta["frame_id"], base_meta["frame_id"],
            current_index, baseline_index,
        )
        comparison_lineage = _analysis_lineage(cur_meta, base_meta)
        comparison_lineage["cell_calculations"] = cell_calculations
        comparison_lineage["data_version"] = cur_meta["data_version"]
        comparison_lineage["engine_version"] = engine_version
        if cur_meta["data_version"] != base_meta["data_version"]:
            comparison_lineage["data_version"] = UNKNOWN_DATA_VERSION
        comparison_lineage["limit_truncated"] = (
            truncated or comparison_lineage["limit_truncated"]
        )
        comparison_lineage["business_scope"]["comparison"] = {
            "operator": "compare_periods",
            "source_columns": {
                f"{metric}_current": {"frame_id": cur_meta["frame_id"], "column": metric}
                for metric in unique_metrics
            } | {
                f"{metric}_baseline": {"frame_id": base_meta["frame_id"], "column": metric}
                for metric in unique_metrics
            },
            "relative_change_denominator": "ABS(baseline_value)",
            "missing_value_policy": "null_without_zero_imputation",
            "parent_frames_complete": parent_frames_complete,
            "parent_candidate_limit": 10000,
            "selection": "top_n_after_full_outer_comparison" if limit is not None else "full_comparison",
        }
        cmp_meta = engine.session_store.save_frame(
            sid,
            compared_df,
            operation="compare_periods",
            catalog_version=engine.catalog.version_hash,
            query={
                "metrics": unique_metrics,
                "dimensions": dims,
                "current_range": [c_start.isoformat(), c_end.isoformat()],
                "baseline_range": [b_start.isoformat(), b_end.isoformat()],
                "time_dimension": time_dimension,
                "filters": filters or [],
                "explicit_paths": paths,
                "order_by": [clause.model_dump() for clause in order],
                "limit": limit,
            },
            **comparison_lineage,
        )
        return frame_payload(compared_df, cmp_meta)
    except SemanticEngineError as exc:
        return exc.to_dict()


def run_breakdown_contribution(
    engine: AnalysisEngine,
    *,
    engine_version: str,
    parse_dt: Any,
    parse_filters: Any,
    metric: str,
    current_start: str | date | datetime,
    current_end: str | date | datetime,
    baseline_start: str | date | datetime,
    baseline_end: str | date | datetime,
    by_dimension: str,
    time_dimension: str | None = None,
    filters: list[dict[str, Any]] | None = None,
    explicit_paths: dict[str, list[str]] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Decompose period-over-period change along a dimension with cell-level lineage."""
    try:
        if metric not in engine.catalog.metrics:
            raise StructuredQueryError(
                code="UNKNOWN_METRIC",
                message=f"Metric '{metric}' not found in catalog.",
                received=metric,
                candidates=suggest_candidates(metric, engine.catalog.metrics.keys()),
                repair_hint="Call search_metrics to locate valid metric names.",
            )

        m_def = engine.catalog.metrics[metric]
        if m_def.additivity != "additive" and m_def.ratio_components is None:
            supported = engine.catalog.suggest_alternative_metrics(
                metric, require_breakdown_capable=True
            )
            hint_examples = f" (such as {supported[:3]})" if supported else ""
            raise StructuredQueryError(
                code="BREAKDOWN_NOT_SUPPORTED",
                message=(
                    f"Metric '{metric}' (additivity={m_def.additivity}) has no ratio_components "
                    "and cannot be decomposed by breakdown_contribution."
                ),
                received=metric,
                candidates=supported,
                repair_hint=(
                    "Use an additive metric or a derived ratio metric with "
                    f"ratio_components{hint_examples}."
                ),
            )

        c_start = parse_dt(current_start, "current_start")
        c_end = parse_dt(current_end, "current_end")
        b_start = parse_dt(baseline_start, "baseline_start")
        b_end = parse_dt(baseline_end, "baseline_end")
        filter_clauses = parse_filters(filters)
        paths = dict(explicit_paths or {})

        if m_def.additivity == "additive":
            fetch_metrics = [metric]
        else:
            assert m_def.ratio_components is not None
            fetch_metrics = [
                m_def.ratio_components.numerator,
                m_def.ratio_components.denominator,
            ]

        cur_query = MetricQuery(
            metrics=fetch_metrics,
            dimensions=[by_dimension],
            time_range=(c_start, c_end),  # type: ignore[arg-type]
            time_grain="total",
            time_dimension=time_dimension,
            filters=filter_clauses,
            explicit_paths=paths,
            limit=10000,
        )
        base_query = MetricQuery(
            metrics=fetch_metrics,
            dimensions=[by_dimension],
            time_range=(b_start, b_end),  # type: ignore[arg-type]
            time_grain="total",
            time_dimension=time_dimension,
            filters=filter_clauses,
            explicit_paths=paths,
            limit=10000,
        )
        cur_plan = engine.planner.plan(cur_query)
        base_plan = engine.planner.plan(base_query)
        cur_df, cur_lineage = engine._execute_plan(cur_plan)
        base_df, base_lineage = engine._execute_plan(base_plan)

        if m_def.additivity == "additive":
            result = compute_additive_contribution(
                cur_df, base_df, by_dimension=by_dimension, metric=metric
            )
        else:
            assert m_def.ratio_components is not None
            result = compute_rate_mix_contribution(
                cur_df,
                base_df,
                by_dimension=by_dimension,
                metric=metric,
                numerator=m_def.ratio_components.numerator,
                denominator=m_def.ratio_components.denominator,
                scale=m_def.ratio_components.scale,
            )

        sid = engine.session_store.ensure_session(session_id)
        cur_meta = engine.session_store.save_frame(
            sid,
            cur_df,
            operation="breakdown_current",
            catalog_version=engine.catalog.version_hash,
            **cur_lineage,
        )
        base_meta = engine.session_store.save_frame(
            sid,
            base_df,
            operation="breakdown_baseline",
            catalog_version=engine.catalog.version_hash,
            **base_lineage,
        )
        breakdown_lineage = _analysis_lineage(cur_meta, base_meta)
        breakdown_lineage["engine_version"] = engine_version
        breakdown_lineage["data_version"] = cur_meta["data_version"]
        if cur_meta["data_version"] != base_meta["data_version"]:
            breakdown_lineage["data_version"] = UNKNOWN_DATA_VERSION
        breakdown_lineage["cell_calculations"] = breakdown_cell_calculations(
            result.df,
            result,
            {"df": cur_df, "meta": cur_meta},
            {"df": base_df, "meta": base_meta},
            cur_meta["frame_id"],
            base_meta["frame_id"],
            by_dimension,
            metric,
            m_def.ratio_components.numerator if m_def.ratio_components is not None else None,
            m_def.ratio_components.denominator if m_def.ratio_components is not None else None,
        )
        summary = {
            "metric": result.metric,
            "by_dimension": result.by_dimension,
            "method": result.method,
            "baseline_total": result.baseline_total,
            "current_total": result.current_total,
            "total_delta": result.total_delta,
            "reconciliation_error": result.reconciliation_error,
            "note": result.note,
        }
        bd_meta = engine.session_store.save_frame(
            sid,
            result.df,
            operation="breakdown_contribution",
            catalog_version=engine.catalog.version_hash,
            query={
                "metric": metric,
                "by_dimension": by_dimension,
                "current_range": [c_start.isoformat(), c_end.isoformat()],
                "baseline_range": [b_start.isoformat(), b_end.isoformat()],
                "time_dimension": time_dimension,
                "filters": filters or [],
                "explicit_paths": paths,
            },
            summary=summary,
            **breakdown_lineage,
        )

        return {**frame_payload(result.df, bd_meta), **summary}
    except SemanticEngineError as exc:
        return exc.to_dict()
