"""High-level analysis engine coordinating catalog, planner, SQL builder, executor, and session store."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import ValidationError

from metrickite.analysis.operators import (
    compare_periods_df,
    compute_additive_contribution,
    compute_rate_mix_contribution,
)
from metrickite.compiler.planner import QueryPlanner
from metrickite.compiler.query import (
    FilterClause,
    HavingClause,
    MetricQuery,
    OrderClause,
)
from metrickite.compiler.sql_builder import SqlBuilder
from metrickite.errors import SemanticEngineError, StructuredQueryError, suggest_candidates
from metrickite.runtime.executor import QueryExecutor, df_to_json_records
from metrickite.runtime.session import SessionStore
from metrickite.semantic.catalog import CompiledSemanticCatalog
from metrickite.semantic.loader import load_catalog_from_yaml
from metrickite.semantic.ossie_validator import (
    METRICKITE_VENDOR_NAME,
    SUPPORTED_EXTENSION_KEYS,
)
from metrickite.semantic.schema import AiContextInfo


MAX_PREVIEW_ROWS = 50
METRICKITE_VERSION = "0.3.0"
METRICKITE_CN_NAME = "溯鸢"
METRICKITE_VISION = "让 AI Agent 理解业务指标，探索数据变化，追溯分析结论"


def _ai_context_to_dict(ai: AiContextInfo) -> dict[str, Any] | None:
    payload: dict[str, Any] = {}
    if ai.instructions:
        payload["instructions"] = ai.instructions
    if ai.synonyms:
        payload["synonyms"] = list(ai.synonyms)
    if ai.examples:
        payload["examples"] = list(ai.examples)
    return payload or None


def _parse_date_or_datetime(value: str | date | datetime, field_name: str) -> date | datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise StructuredQueryError(
            code="INVALID_DATE_FORMAT",
            message=f"Invalid date/datetime string for '{field_name}': '{value}'. Expected ISO YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS.",
            expected="YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS",
            received=value,
            repair_hint=f"Pass '{field_name}' as ISO date 'YYYY-MM-DD' or datetime 'YYYY-MM-DDTHH:MM:SS'.",
        )
    text = value.strip()
    if "T" in text or " " in text or ":" in text:
        try:
            return datetime.fromisoformat(text)
        except ValueError as exc:
            raise StructuredQueryError(
                code="INVALID_DATE_FORMAT",
                message=f"Invalid datetime string for '{field_name}': '{value}': {exc}",
                expected="YYYY-MM-DDTHH:MM:SS",
                received=value,
                repair_hint=f"Pass '{field_name}' as ISO datetime 'YYYY-MM-DDTHH:MM:SS'.",
            ) from exc
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise StructuredQueryError(
            code="INVALID_DATE_FORMAT",
            message=f"Invalid date string for '{field_name}': '{value}'. Expected YYYY-MM-DD.",
            expected="YYYY-MM-DD",
            received=value,
            repair_hint=f"Pass '{field_name}' as ISO date string 'YYYY-MM-DD'.",
        ) from exc


def _parse_filters(raw_filters: list[dict[str, Any]] | None) -> list[FilterClause]:
    if not raw_filters:
        return []
    parsed: list[FilterClause] = []
    for item in raw_filters:
        try:
            parsed.append(FilterClause.model_validate(item))
        except ValidationError as exc:
            raise StructuredQueryError(
                code="INVALID_FILTER_CLAUSE",
                message=f"Invalid filter clause {item}: {exc}",
                expected={"field": "<dataset>.<col>", "op": "=|!=|in|>|>=|<|<=", "value": "..."},
                received=item,
                repair_hint="Each filter must provide field, op, and value.",
            ) from exc
    return parsed


def _parse_having(raw_having: list[dict[str, Any]] | None) -> list[HavingClause]:
    if not raw_having:
        return []
    parsed: list[HavingClause] = []
    for item in raw_having:
        try:
            parsed.append(HavingClause.model_validate(item))
        except ValidationError as exc:
            raise StructuredQueryError(
                code="INVALID_HAVING_CLAUSE",
                message=f"Invalid having clause {item}: {exc}",
                expected={"metric": "<metric_name>", "op": "=|!=|>|>=|<|<=", "value": 0},
                received=item,
                repair_hint="Each having clause must provide metric, op, and numeric value.",
            ) from exc
    return parsed


def _parse_order_by(raw_order: list[dict[str, Any]] | None) -> list[OrderClause]:
    if not raw_order:
        return []
    parsed: list[OrderClause] = []
    for item in raw_order:
        try:
            parsed.append(OrderClause.model_validate(item))
        except ValidationError as exc:
            raise StructuredQueryError(
                code="INVALID_ORDER_BY_CLAUSE",
                message=f"Invalid order_by clause {item}: {exc}",
                expected={"field": "<metric_or_dimension>", "direction": "asc|desc"},
                received=item,
                repair_hint="Each order_by clause must provide field and optional direction ('asc'/'desc').",
            ) from exc
    return parsed


class AnalysisEngine:
    """Orchestrates deterministic semantic queries, period comparisons, breakdowns, and session auditing."""

    def __init__(
        self,
        catalog: CompiledSemanticCatalog,
        executor: QueryExecutor,
        session_store: SessionStore,
    ) -> None:
        self.catalog = catalog
        self.planner = QueryPlanner(catalog)
        self.sql_builder = SqlBuilder(catalog)
        self.executor = executor
        self.session_store = session_store

    def get_capabilities(self) -> dict[str, Any]:
        """Return MetricKite engine metadata, Apache Ossie spec version, and supported extension keys."""
        return {
            "ok": True,
            "engine": "metrickite",
            "cn_name": METRICKITE_CN_NAME,
            "vision": METRICKITE_VISION,
            "version": METRICKITE_VERSION,
            "ossie_spec_version": self.catalog.ossie_spec_version,
            "vendor_name": METRICKITE_VENDOR_NAME,
            "extension_version": self.catalog.metrickite_ext_version,
            "supported_extension_keys": sorted(SUPPORTED_EXTENSION_KEYS),
            "dialect": self.catalog.dialect,
            "model_name": self.catalog.model_name,
            "catalog_version": self.catalog.version_hash,
            "dataset_count": len(self.catalog.datasets),
            "metric_count": len(self.catalog.metrics),
            "relationship_count": len(self.catalog.relationships),
        }

    def validate_model(
        self, raw_yaml: str, *, strict_ossie: bool = True
    ) -> dict[str, Any]:
        """Validate a draft Apache Ossie YAML semantic model and return structured diagnostics."""
        try:
            compiled = load_catalog_from_yaml(raw_yaml, strict_ossie=strict_ossie)
            return {
                "ok": True,
                "ossie_valid": strict_ossie,
                "model_name": compiled.model_name,
                "model_version": compiled.model_version,
                "catalog_version": compiled.version_hash,
                "dialect": compiled.dialect,
                "dataset_count": len(compiled.datasets),
                "metric_count": len(compiled.metrics),
                "relationship_count": len(compiled.relationships),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    def search_metrics(
        self, query: str, layer: str | None = None, tag: str | None = None
    ) -> dict[str, Any]:
        docs = self.catalog.search_metrics(query=query, layer=layer, tag=tag)
        metrics_payload: list[dict[str, Any]] = []
        for d in docs:
            entry: dict[str, Any] = {
                "name": d.name,
                "description": d.description,
                "metric_type": d.metric_type,
                "additivity": d.additivity,
                "unit": d.unit,
                "root_datasets": list(d.root_datasets),
                "layers": list(d.layers),
                "tags": list(d.tags),
                "synonyms": list(d.synonyms),
            }
            if d.ai_instructions or d.ai_examples:
                ai_entry: dict[str, Any] = {}
                if d.ai_instructions:
                    ai_entry["instructions"] = d.ai_instructions
                if d.ai_examples:
                    ai_entry["examples"] = list(d.ai_examples)
                entry["ai_context"] = ai_entry
            metrics_payload.append(entry)

        payload: dict[str, Any] = {
            "ok": True,
            "model_name": self.catalog.model_name,
            "ossie_version": self.catalog.model_version,
            "catalog_version": self.catalog.version_hash,
            "count": len(docs),
            "metrics": metrics_payload,
        }
        model_ai = _ai_context_to_dict(self.catalog.ai_context)
        if model_ai is not None:
            payload["ai_context"] = model_ai
        if self.catalog.playbook:
            payload["playbook"] = list(self.catalog.playbook)
        return payload

    def describe_metric(self, metric_name: str) -> dict[str, Any]:
        m = self.catalog.metrics.get(metric_name)
        if m is None:
            return StructuredQueryError(
                code="UNKNOWN_METRIC",
                message=f"Metric '{metric_name}' not found in catalog.",
                received=metric_name,
                candidates=suggest_candidates(metric_name, self.catalog.metrics.keys()),
                repair_hint="Call search_metrics to locate valid metric names.",
            ).to_dict()

        roots = self.catalog.metric_root_datasets[metric_name]
        allowed_grains = list(self.catalog.metric_allowed_grains(metric_name))
        min_grains = [
            self.catalog.datasets[r].min_grain
            for r in roots
            if self.catalog.datasets[r].min_grain is not None
        ]
        time_policies = {
            r: self.catalog.datasets[r].time_policy_mode for r in roots
        }
        payload: dict[str, Any] = {
            "ok": True,
            "model_name": self.catalog.model_name,
            "ossie_version": self.catalog.model_version,
            "catalog_version": self.catalog.version_hash,
            "name": m.name,
            "description": m.description,
            "expression": m.expression_raw,
            "datatype": m.ossie_datatype,
            "metric_type": m.metric_type,
            "additivity": m.additivity,
            "enforce_pk_grain": m.enforce_pk_grain,
            "unit": m.unit,
            "zero_division": m.zero_division,
            "root_datasets": list(roots),
            "resolved_base_metrics": list(self.catalog.resolved_base_metrics[metric_name]),
            "allowed_grains": allowed_grains,
            "min_grain": min_grains[0] if len(min_grains) == 1 else None,
            "time_policy_modes": time_policies,
            "ratio_components": (
                m.ratio_components.model_dump() if m.ratio_components is not None else None
            ),
            "filters": [f.model_dump() for f in m.filters],
            "tags": list(m.tags),
            "synonyms": list(m.synonyms),
            "guardrails": list(m.guardrails),
            "reachable_dimensions": list(self.catalog.metric_reachable_dimensions[metric_name]),
            "playbook": list(self.catalog.playbook),
        }
        metric_ai = _ai_context_to_dict(m.ai_context)
        if metric_ai is not None:
            payload["ai_context"] = metric_ai
        return payload

    def explain_query(
        self,
        *,
        metrics: list[str],
        dimensions: list[str] | None = None,
        start_date: str | date | datetime | None = None,
        end_date: str | date | datetime | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Dry-run plan and compile SQL without querying the database."""
        try:
            mq = self._build_metric_query(
                metrics=metrics,
                dimensions=dimensions,
                start_date=start_date,
                end_date=end_date,
                time_grain=time_grain,
                time_dimension=time_dimension,
                filters=filters,
                having=having,
                order_by=order_by,
                explicit_paths=explicit_paths,
                limit=limit,
            )
            plan = self.planner.plan(mq)
            sql = self.sql_builder.build(plan)
            return {
                "ok": True,
                "catalog_version": self.catalog.version_hash,
                "dialect": self.catalog.dialect,
                "compiled_sql": sql,
                "expected_columns": list(plan.expected_columns),
                "subqueries": [
                    {
                        "bucket_alias": sq.bucket_alias,
                        "root_dataset": sq.root_dataset,
                        "base_metrics": list(sq.base_metrics),
                        "join_paths": [
                            {
                                "relationship": j.relationship.name,
                                "from_alias": j.from_alias,
                                "to_alias": j.alias,
                                "to_dataset": j.relationship.to_dataset,
                            }
                            for j in sq.joins
                        ],
                    }
                    for sq in plan.subqueries
                ],
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    def query_metrics(
        self,
        *,
        metrics: list[str],
        dimensions: list[str] | None = None,
        start_date: str | date | datetime | None = None,
        end_date: str | date | datetime | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        try:
            mq = self._build_metric_query(
                metrics=metrics,
                dimensions=dimensions,
                start_date=start_date,
                end_date=end_date,
                time_grain=time_grain,
                time_dimension=time_dimension,
                filters=filters,
                having=having,
                order_by=order_by,
                explicit_paths=explicit_paths,
                limit=limit,
            )
            plan = self.planner.plan(mq)
            sql = self.sql_builder.build(plan)
            df = self.executor.execute(sql, expected_columns=plan.expected_columns)
            sid = self.session_store.ensure_session(session_id)
            meta = self.session_store.save_frame(
                sid,
                df,
                operation="query_metrics",
                catalog_version=self.catalog.version_hash,
                query=mq.model_dump(mode="json"),
                compiled_sql=sql,
            )
            return {
                "ok": True,
                "session_id": sid,
                "frame_id": meta["frame_id"],
                "catalog_version": self.catalog.version_hash,
                "compiled_sql": sql,
                "columns": meta["columns"],
                "row_count": meta["row_count"],
                "truncated": meta["row_count"] > MAX_PREVIEW_ROWS,
                "rows": df_to_json_records(df, max_rows=MAX_PREVIEW_ROWS),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    def compare_periods(
        self,
        *,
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
    ) -> dict[str, Any]:
        try:
            c_start = _parse_date_or_datetime(current_start, "current_start")
            c_end = _parse_date_or_datetime(current_end, "current_end")
            b_start = _parse_date_or_datetime(baseline_start, "baseline_start")
            b_end = _parse_date_or_datetime(baseline_end, "baseline_end")
            filter_clauses = _parse_filters(filters)
            dims = list(dict.fromkeys(dimensions or []))
            unique_metrics = list(dict.fromkeys(metrics))
            paths = dict(explicit_paths or {})

            cur_query = MetricQuery(
                metrics=unique_metrics,
                dimensions=dims,
                time_range=(c_start, c_end),  # type: ignore[arg-type]
                time_grain="total",
                time_dimension=time_dimension,
                filters=filter_clauses,
                explicit_paths=paths,
            )
            base_query = MetricQuery(
                metrics=unique_metrics,
                dimensions=dims,
                time_range=(b_start, b_end),  # type: ignore[arg-type]
                time_grain="total",
                time_dimension=time_dimension,
                filters=filter_clauses,
                explicit_paths=paths,
            )
            cur_plan = self.planner.plan(cur_query)
            base_plan = self.planner.plan(base_query)
            cur_sql = self.sql_builder.build(cur_plan)
            base_sql = self.sql_builder.build(base_plan)

            cur_df = self.executor.execute(cur_sql, expected_columns=cur_plan.expected_columns)
            base_df = self.executor.execute(base_sql, expected_columns=base_plan.expected_columns)
            compared_df = compare_periods_df(cur_df, base_df, dims, unique_metrics)

            sid = self.session_store.ensure_session(session_id)
            cur_meta = self.session_store.save_frame(
                sid,
                cur_df,
                operation="compare_periods_current",
                catalog_version=self.catalog.version_hash,
                query=cur_query.model_dump(mode="json"),
                compiled_sql=cur_sql,
            )
            base_meta = self.session_store.save_frame(
                sid,
                base_df,
                operation="compare_periods_baseline",
                catalog_version=self.catalog.version_hash,
                query=base_query.model_dump(mode="json"),
                compiled_sql=base_sql,
            )
            cmp_meta = self.session_store.save_frame(
                sid,
                compared_df,
                operation="compare_periods",
                catalog_version=self.catalog.version_hash,
                query={
                    "metrics": unique_metrics,
                    "dimensions": dims,
                    "current_range": [c_start.isoformat(), c_end.isoformat()],
                    "baseline_range": [b_start.isoformat(), b_end.isoformat()],
                    "time_dimension": time_dimension,
                    "filters": filters or [],
                    "explicit_paths": paths,
                },
                compiled_sql=f"-- CURRENT:\n{cur_sql}\n\n-- BASELINE:\n{base_sql}",
                parent_frame_ids=[cur_meta["frame_id"], base_meta["frame_id"]],
            )
            return {
                "ok": True,
                "session_id": sid,
                "frame_id": cmp_meta["frame_id"],
                "parent_frame_ids": cmp_meta["parent_frame_ids"],
                "catalog_version": self.catalog.version_hash,
                "columns": cmp_meta["columns"],
                "row_count": cmp_meta["row_count"],
                "truncated": cmp_meta["row_count"] > MAX_PREVIEW_ROWS,
                "rows": df_to_json_records(compared_df, max_rows=MAX_PREVIEW_ROWS),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    def breakdown_contribution(
        self,
        *,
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
        try:
            if metric not in self.catalog.metrics:
                raise StructuredQueryError(
                    code="UNKNOWN_METRIC",
                    message=f"Metric '{metric}' not found in catalog.",
                    received=metric,
                    candidates=suggest_candidates(metric, self.catalog.metrics.keys()),
                    repair_hint="Call search_metrics to locate valid metric names.",
                )

            m_def = self.catalog.metrics[metric]
            if m_def.additivity != "additive" and m_def.ratio_components is None:
                supported = self.catalog.suggest_alternative_metrics(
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

            c_start = _parse_date_or_datetime(current_start, "current_start")
            c_end = _parse_date_or_datetime(current_end, "current_end")
            b_start = _parse_date_or_datetime(baseline_start, "baseline_start")
            b_end = _parse_date_or_datetime(baseline_end, "baseline_end")
            filter_clauses = _parse_filters(filters)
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
            )
            base_query = MetricQuery(
                metrics=fetch_metrics,
                dimensions=[by_dimension],
                time_range=(b_start, b_end),  # type: ignore[arg-type]
                time_grain="total",
                time_dimension=time_dimension,
                filters=filter_clauses,
                explicit_paths=paths,
            )
            cur_plan = self.planner.plan(cur_query)
            base_plan = self.planner.plan(base_query)
            cur_sql = self.sql_builder.build(cur_plan)
            base_sql = self.sql_builder.build(base_plan)

            cur_df = self.executor.execute(cur_sql, expected_columns=cur_plan.expected_columns)
            base_df = self.executor.execute(base_sql, expected_columns=base_plan.expected_columns)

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

            sid = self.session_store.ensure_session(session_id)
            cur_meta = self.session_store.save_frame(
                sid,
                cur_df,
                operation="breakdown_current",
                catalog_version=self.catalog.version_hash,
                query=cur_query.model_dump(mode="json"),
                compiled_sql=cur_sql,
            )
            base_meta = self.session_store.save_frame(
                sid,
                base_df,
                operation="breakdown_baseline",
                catalog_version=self.catalog.version_hash,
                query=base_query.model_dump(mode="json"),
                compiled_sql=base_sql,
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
            bd_meta = self.session_store.save_frame(
                sid,
                result.df,
                operation="breakdown_contribution",
                catalog_version=self.catalog.version_hash,
                query={
                    "metric": metric,
                    "by_dimension": by_dimension,
                    "current_range": [c_start.isoformat(), c_end.isoformat()],
                    "baseline_range": [b_start.isoformat(), b_end.isoformat()],
                    "time_dimension": time_dimension,
                    "filters": filters or [],
                    "explicit_paths": paths,
                },
                compiled_sql=f"-- CURRENT:\n{cur_sql}\n\n-- BASELINE:\n{base_sql}",
                parent_frame_ids=[cur_meta["frame_id"], base_meta["frame_id"]],
                summary=summary,
            )

            return {
                "ok": True,
                "session_id": sid,
                "frame_id": bd_meta["frame_id"],
                "parent_frame_ids": bd_meta["parent_frame_ids"],
                "catalog_version": self.catalog.version_hash,
                **summary,
                "columns": bd_meta["columns"],
                "row_count": bd_meta["row_count"],
                "truncated": bd_meta["row_count"] > MAX_PREVIEW_ROWS,
                "rows": df_to_json_records(result.df, max_rows=MAX_PREVIEW_ROWS),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    def inspect_session(
        self, session_id: str, frame_id: str | None = None
    ) -> dict[str, Any]:
        try:
            if frame_id is None:
                frames = self.session_store.list_frames(session_id)
                return {
                    "ok": True,
                    "session_id": session_id,
                    "frame_count": len(frames),
                    "frames": [
                        {
                            "frame_id": f["frame_id"],
                            "operation": f["operation"],
                            "catalog_version": f["catalog_version"],
                            "row_count": f["row_count"],
                            "executed_at": f["executed_at"],
                            "parent_frame_ids": f.get("parent_frame_ids", []),
                        }
                        for f in frames
                    ],
                }

            df, meta = self.session_store.load_frame(session_id, frame_id)
            return {
                "ok": True,
                "session_id": session_id,
                "frame_id": meta["frame_id"],
                "operation": meta["operation"],
                "catalog_version": meta["catalog_version"],
                "executed_at": meta["executed_at"],
                "query": meta.get("query", {}),
                "compiled_sql": meta.get("compiled_sql"),
                "parent_frame_ids": meta.get("parent_frame_ids", []),
                "summary": meta.get("summary", {}),
                "columns": meta["columns"],
                "row_count": meta["row_count"],
                "truncated": meta["row_count"] > MAX_PREVIEW_ROWS,
                "rows": df_to_json_records(df, max_rows=MAX_PREVIEW_ROWS),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    @staticmethod
    def _build_metric_query(
        *,
        metrics: list[str],
        dimensions: list[str] | None,
        start_date: str | date | datetime | None,
        end_date: str | date | datetime | None,
        time_grain: str,
        time_dimension: str | None,
        filters: list[dict[str, Any]] | None,
        having: list[dict[str, Any]] | None,
        order_by: list[dict[str, Any]] | None,
        explicit_paths: dict[str, list[str]] | None,
        limit: int,
    ) -> MetricQuery:
        if (start_date is None) != (end_date is None):
            raise StructuredQueryError(
                code="INVALID_TIME_RANGE",
                message="Both start_date and end_date must be provided together, or both omitted.",
                expected="[start_date, end_date) or both None",
                received={"start_date": start_date, "end_date": end_date},
                repair_hint="Provide both start_date and end_date, or omit both for optional/timeless datasets.",
            )
        time_range: tuple[date, date] | tuple[datetime, datetime] | None = None
        if start_date is not None and end_date is not None:
            start = _parse_date_or_datetime(start_date, "start_date")
            end = _parse_date_or_datetime(end_date, "end_date")
            time_range = (start, end)  # type: ignore[assignment]

        return MetricQuery(
            metrics=metrics,
            dimensions=list(dimensions or []),
            time_range=time_range,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=_parse_filters(filters),
            having=_parse_having(having),
            order_by=_parse_order_by(order_by),
            explicit_paths=dict(explicit_paths or {}),
            limit=limit,
        )
