"""Query planner: validation, guardrails, multi-hop join binding, and dataset bucketing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from sqlglot import exp

from metrickite.compiler.query import FilterClause, HavingClause, MetricQuery, OrderClause
from metrickite.errors import StructuredQueryError, suggest_candidates
from metrickite.semantic.catalog import (
    CompiledDataset,
    CompiledField,
    CompiledRelationship,
    CompiledSemanticCatalog,
)
from metrickite.semantic.time_grain import (
    ParsedTimeGrain,
    effective_allowed_calendar_grains,
    is_grain_allowed,
    parse_time_grain,
    spans_multiple_periods,
)


@dataclass(frozen=True)
class DimensionSpec:
    qualified_name: str
    cte_col: str
    dataset: str
    field: str


@dataclass(frozen=True)
class JoinStep:
    alias: str
    from_alias: str
    relationship: CompiledRelationship
    target_source: str


@dataclass(frozen=True)
class ResolvedField:
    qualified_name: str
    cte_col: str
    table_alias: str
    column_name: str
    field_ast: exp.Expression
    data_type: str


@dataclass(frozen=True)
class ResolvedFilter:
    table_alias: str
    column_name: str
    field_ast: exp.Expression
    op: Literal["=", "!=", "in", ">", ">=", "<", "<="]
    value: Any
    data_type: str


@dataclass(frozen=True)
class SubQueryPlan:
    bucket_alias: str
    root_dataset: str
    dataset: CompiledDataset
    base_metrics: tuple[str, ...]
    joins: tuple[JoinStep, ...]
    dimensions: tuple[ResolvedField, ...]
    filters: tuple[ResolvedFilter, ...]
    time_column: str | None
    time_field_ast: exp.Expression | None
    time_column_type: str | None
    partition_format: str | None
    time_table_alias: str = "base"


@dataclass(frozen=True)
class CompiledQueryPlan:
    query: MetricQuery
    requested_metrics: tuple[str, ...]
    dimensions: tuple[DimensionSpec, ...]
    time_grain: str
    parsed_time_grain: ParsedTimeGrain
    time_range: tuple[date, date] | tuple[datetime, datetime] | None
    having: tuple[HavingClause, ...]
    order_by: tuple[OrderClause, ...]
    subqueries: tuple[SubQueryPlan, ...]
    limit: int
    expected_columns: tuple[str, ...]


def _safe_cte_col(qualified_name: str) -> str:
    return qualified_name.replace(".", "__")


def _is_calendar_time(field: CompiledField) -> bool:
    return field.is_time and field.data_type in ("date", "timestamp")


def _to_datetime(val: date | datetime) -> datetime:
    if isinstance(val, datetime):
        return val
    return datetime(val.year, val.month, val.day)


class QueryPlanner:
    """Validate structured MetricQuery against CompiledSemanticCatalog and plan CTE buckets."""

    def __init__(self, catalog: CompiledSemanticCatalog) -> None:
        self.catalog = catalog

    def plan(self, query: MetricQuery) -> CompiledQueryPlan:
        requested_metrics = tuple(dict.fromkeys(query.metrics))
        requested_dims = tuple(dict.fromkeys(query.dimensions))

        # 1. Metric existence check
        for m_name in requested_metrics:
            if m_name not in self.catalog.metrics:
                raise StructuredQueryError(
                    code="UNKNOWN_METRIC",
                    message=f"Metric '{m_name}' is not defined in semantic catalog.",
                    expected=list(self.catalog.metrics.keys()),
                    received=m_name,
                    candidates=suggest_candidates(m_name, self.catalog.metrics.keys()),
                    repair_hint="Call search_metrics to discover valid metric names.",
                )

        # 2. Time grain syntax check
        try:
            parsed_grain = parse_time_grain(query.time_grain)
        except ValueError as exc:
            raise StructuredQueryError(
                code="INVALID_TIME_GRAIN",
                message=str(exc),
                received=query.time_grain,
                repair_hint="Use 'total', a standard calendar grain ('minute'..'year'), or ISO-8601 duration (e.g. 'PT15M').",
            ) from exc

        reachable_pool = self._common_reachable_dimensions(requested_metrics)

        # 3. Dimension & filter field validation
        dim_fields: list[CompiledField] = []
        for dim_name in requested_dims:
            cf = self.catalog.fields.get(dim_name)
            if cf is None:
                raise StructuredQueryError(
                    code="UNKNOWN_DIMENSION",
                    message=f"Dimension '{dim_name}' does not exist in semantic catalog.",
                    received=dim_name,
                    candidates=suggest_candidates(dim_name, reachable_pool or self.catalog.fields.keys()),
                    repair_hint="Use fully-qualified '<dataset>.<field>' from describe_metric's reachable_dimensions.",
                )
            if not cf.is_dimension:
                raise StructuredQueryError(
                    code="INVALID_DIMENSION_FIELD",
                    message=f"Field '{dim_name}' is not marked as a queryable dimension.",
                    received=dim_name,
                    candidates=list(reachable_pool),
                    repair_hint="Choose a dimension field from describe_metric's reachable_dimensions.",
                )
            dim_fields.append(cf)

        filter_fields: list[tuple[FilterClause, CompiledField]] = []
        for flt in query.filters:
            cf = self.catalog.fields.get(flt.field)
            if cf is None:
                raise StructuredQueryError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"Filter field '{flt.field}' does not exist in semantic catalog.",
                    received=flt.field,
                    candidates=suggest_candidates(flt.field, reachable_pool or self.catalog.fields.keys()),
                    repair_hint="Use fully-qualified '<dataset>.<field>' in filters.",
                )
            self._validate_filter_value(flt)
            filter_fields.append((flt, cf))

        # 4. Time range, policy, time_dimension, & grain guard
        if query.time_range is not None:
            start, end = query.time_range
            if _to_datetime(start) >= _to_datetime(end):
                raise StructuredQueryError(
                    code="INVALID_TIME_RANGE",
                    message=f"time_range start ({start}) must be strictly earlier than end ({end}) for half-open [start, end).",
                    expected="start < end",
                    received=[start.isoformat(), end.isoformat()],
                    repair_hint="Provide half-open [start_date, end_date) with start_date < end_date.",
                )

        involved_roots = self._ordered_roots(requested_metrics)
        time_fields: dict[str, CompiledField | None] = {}

        for root_name in involved_roots:
            ds = self.catalog.datasets[root_name]
            time_field = self._resolve_time_field(ds, query.time_dimension)
            time_fields[root_name] = time_field

            if query.time_range is None:
                if ds.time_policy_mode == "required":
                    raise StructuredQueryError(
                        code="TIME_RANGE_REQUIRED",
                        message=(
                            f"Dataset '{root_name}' requires an explicit time_range "
                            "to prevent unbounded full-table scans."
                        ),
                        expected="[start_date, end_date)",
                        repair_hint="Provide start_date and end_date (half-open [start_date, end_date)).",
                    )
            else:
                if ds.time_policy_mode == "none" and query.time_dimension is None:
                    raise StructuredQueryError(
                        code="TIME_RANGE_NOT_SUPPORTED",
                        message=(
                            f"Dataset '{root_name}' has time_policy='none' (timeless snapshot) "
                            "and does not accept a time_range filter."
                        ),
                        repair_hint="Omit start_date and end_date when querying timeless snapshot datasets.",
                    )
                if ds.max_range_days is not None:
                    start, end = query.time_range
                    span = _to_datetime(end) - _to_datetime(start)
                    if span > timedelta(days=ds.max_range_days):
                        span_days = round(span.total_seconds() / 86400.0, 2)
                        raise StructuredQueryError(
                            code="TIME_RANGE_TOO_WIDE",
                            message=(
                                f"Requested time_range spans {span_days} days, exceeding maximum "
                                f"{ds.max_range_days} days for dataset '{root_name}'."
                            ),
                            expected=f"<= {ds.max_range_days} days",
                            received=f"{span_days} days",
                            repair_hint=f"Split or narrow time_range to {ds.max_range_days} days or fewer.",
                        )

            if parsed_grain.kind != "total":
                allowed_list = self._grain_alternatives(ds, time_field, parsed_grain)
                if allowed_list is not None:
                    first_metric = next(
                        (
                            m
                            for m in requested_metrics
                            if root_name in self.catalog.metric_root_datasets[m]
                        ),
                        requested_metrics[0],
                    )
                    alt_candidates = self.catalog.suggest_alternative_metrics(
                        first_metric, required_grain=parsed_grain.raw
                    )
                    hint_parts = []
                    if allowed_list:
                        hint_parts.append(
                            f"Use one of allowed grains {allowed_list} for '{root_name}'"
                        )
                    else:
                        hint_parts.append(f"Use time_grain='total' for '{root_name}'")
                    if alt_candidates:
                        hint_parts.append(
                            f"or switch to finer-grain metrics such as {alt_candidates[:3]}"
                        )
                    raise StructuredQueryError(
                        code="UNSUPPORTED_TIME_GRAIN",
                        message=(
                            f"Dataset '{root_name}' (layer={ds.layer}) does not support "
                            f"time_grain='{parsed_grain.raw}'. Allowed grains: {allowed_list}."
                        ),
                        expected=allowed_list or ["total"],
                        received=parsed_grain.raw,
                        candidates=alt_candidates,
                        repair_hint="; ".join(hint_parts) + ".",
                    )
                if time_field is None:
                    raise StructuredQueryError(
                        code="MISSING_TIME_COLUMN",
                        message=(
                            f"Dataset '{root_name}' has no time column available for "
                            f"time_grain='{parsed_grain.raw}'."
                        ),
                        repair_hint="Use time_grain='total' or specify a valid time_dimension.",
                    )

        # 5. Guard the same base metrics we will aggregate, including dependencies
        # of nested derived metrics even when their components are not requested.
        base_metrics = tuple(dict.fromkeys(
            base for name in requested_metrics for base in self.catalog.resolved_base_metrics[name]
        ))
        self._check_additivity_guard(base_metrics, requested_dims, query, parsed_grain)

        # 6. Bucket base metrics by root_dataset & bind unique multi-hop join paths
        bucket_metrics: dict[str, list[str]] = {}
        for base_name in base_metrics:
            root = self.catalog.metrics[base_name].root_dataset
            assert root is not None
            bucket_metrics.setdefault(root, []).append(base_name)

        dim_specs = tuple(
            DimensionSpec(
                qualified_name=cf.qualified_name,
                cte_col=_safe_cte_col(cf.qualified_name),
                dataset=cf.dataset,
                field=cf.name,
            )
            for cf in dim_fields
        )

        target_fields: dict[str, set[str]] = {}
        for field in dim_fields + [cf for _, cf in filter_fields]:
            target_fields.setdefault(field.dataset, set()).add(field.qualified_name)
        # Only a qualified override can name a shared calendar. Local defaults
        # and unqualified overrides belong to their own root, never to a peer.
        for root, field in time_fields.items():
            if field is not None and field.dataset != root:
                target_fields.setdefault(field.dataset, set()).add(field.qualified_name)
        if query.explicit_paths:
            # A root-specific choice overrides the default only for that root.
            # Reject typos and defaults shadowed for every root, even on unique joins.
            pairs = {
                f"{root}->{target}": target
                for root in bucket_metrics
                for target in target_fields
                if root != target
            }
            active_keys = {
                key if key in query.explicit_paths else target for key, target in pairs.items()
            }
            for key in query.explicit_paths:
                if key not in active_keys:
                    raise StructuredQueryError(
                        code="INVALID_EXPLICIT_PATH",
                        message=f"Path key '{key}' does not select a join in this query.",
                        received=key,
                        candidates=list(pairs),
                        repair_hint=(
                            "Use a target dataset or 'root->target' for a requested join. "
                            "Remove unused or fully overridden paths."
                        ),
                    )

        subqueries: list[SubQueryPlan] = []
        for idx, (root_name, base_names) in enumerate(bucket_metrics.items()):
            bucket_alias = f"cte_{idx}"
            root_ds = self.catalog.datasets[root_name]
            time_field = time_fields[root_name]
            time_ds = self.catalog.datasets[time_field.dataset] if time_field else root_ds
            is_partition = time_field is not None and time_field.name == time_ds.partition_key
            time_type = time_field.data_type if time_field else None
            if time_field is not None and (is_partition or query.time_dimension is None):
                time_type = time_ds.time_column_type or time_type

            joins, alias_by_dataset = self._resolve_bucket_joins(
                root_name=root_name,
                target_fields=target_fields,
                explicit_paths=query.explicit_paths,
            )

            resolved_dims = tuple(
                ResolvedField(
                    qualified_name=cf.qualified_name,
                    cte_col=_safe_cte_col(cf.qualified_name),
                    table_alias=alias_by_dataset[cf.dataset],
                    column_name=cf.expression,
                    field_ast=cf.ast,
                    data_type=cf.data_type,
                )
                for cf in dim_fields
            )

            resolved_filters = tuple(
                ResolvedFilter(
                    table_alias=alias_by_dataset[cf.dataset],
                    column_name=cf.expression,
                    field_ast=cf.ast,
                    op=flt.op,
                    value=flt.value,
                    data_type=cf.data_type,
                )
                for flt, cf in filter_fields
            )

            subqueries.append(
                SubQueryPlan(
                    bucket_alias=bucket_alias,
                    root_dataset=root_name,
                    dataset=root_ds,
                    base_metrics=tuple(base_names),
                    joins=joins,
                    dimensions=resolved_dims,
                    filters=resolved_filters,
                    time_column=time_field.expression if time_field else None,
                    time_field_ast=time_field.ast if time_field else None,
                    time_column_type=time_type,
                    partition_format=time_ds.partition_format if is_partition else None,
                    time_table_alias=alias_by_dataset[time_ds.name],
                )
            )

        expected_cols: list[str] = []
        if parsed_grain.kind != "total":
            expected_cols.append("time_bucket")
        expected_cols.extend(d.qualified_name for d in dim_specs)
        expected_cols.extend(requested_metrics)

        # 7. Validate having & order_by clauses
        for h in query.having:
            if h.metric not in requested_metrics:
                raise StructuredQueryError(
                    code="HAVING_METRIC_NOT_REQUESTED",
                    message=f"HAVING metric '{h.metric}' must be included in query metrics {list(requested_metrics)}.",
                    expected=list(requested_metrics),
                    received=h.metric,
                    candidates=suggest_candidates(h.metric, requested_metrics),
                    repair_hint="Add the metric to `metrics` or reference one of the requested metrics in `having`.",
                )

        for o in query.order_by:
            if o.field not in expected_cols:
                raise StructuredQueryError(
                    code="INVALID_ORDER_BY_FIELD",
                    message=f"order_by field '{o.field}' is not in query output columns {expected_cols}.",
                    expected=expected_cols,
                    received=o.field,
                    candidates=suggest_candidates(o.field, expected_cols),
                    repair_hint="Order by a requested metric, dimension ('<dataset>.<field>'), or 'time_bucket'.",
                )

        return CompiledQueryPlan(
            query=query,
            requested_metrics=requested_metrics,
            dimensions=dim_specs,
            time_grain=parsed_grain.raw,
            parsed_time_grain=parsed_grain,
            time_range=query.time_range,
            having=tuple(query.having),
            order_by=tuple(query.order_by),
            subqueries=tuple(subqueries),
            limit=query.limit,
            expected_columns=tuple(expected_cols),
        )

    def _resolve_time_field(
        self, ds: CompiledDataset, override_time_dim: str | None
    ) -> CompiledField | None:
        if override_time_dim is None:
            col_name = ds.partition_key or ds.default_time
            return ds.fields[col_name] if col_name is not None else None

        if "." in override_time_dim:
            cf = self.catalog.fields.get(override_time_dim)
        else:
            cf = ds.fields.get(override_time_dim)

        if cf is not None and (cf.dataset == ds.name or _is_calendar_time(cf)):
            return cf

        raise StructuredQueryError(
            code="INVALID_TIME_DIMENSION",
            message=f"Unknown or invalid time_dimension '{override_time_dim}' for '{ds.name}'.",
            received=override_time_dim,
            candidates=[
                f.qualified_name for f in self.catalog.fields.values()
                if (f.dataset == ds.name and (f.is_time or f.name == ds.partition_key))
                or (_is_calendar_time(f) and (ds.name, f.dataset) in self.catalog.path_cache)
            ],
            repair_hint="Choose a local time field or a reachable '<dataset>.<date_or_timestamp>'.",
        )

    def _grain_alternatives(
        self, root: CompiledDataset, field: CompiledField | None, requested: ParsedTimeGrain
    ) -> list[str] | None:
        """Return None when supported, otherwise the compatible grains for the error hint."""
        limits = [(root.allowed_grains, root.min_grain)]
        if field is not None and field.dataset != root.name:
            # Facts with only foreign keys have no local grain. An explicit
            # calendar supplies its precision without overriding declared limits.
            limits = [
                (ds.allowed_grains, ds.min_grain)
                for ds in (root, self.catalog.datasets[field.dataset])
                if ds.allowed_grains or ds.min_grain
            ]
            limits.append(((), "day" if field.data_type == "date" else "second"))

        def supported(grain: ParsedTimeGrain) -> bool:
            return all(
                is_grain_allowed(grain, allowed_grains=allowed, min_grain=minimum)
                for allowed, minimum in limits
            )

        if supported(requested):
            return None
        # Explicit lists may include intervals absent from the calendar hierarchy.
        choices = next((allowed for allowed, _ in limits if allowed), ())
        choices = choices or effective_allowed_calendar_grains(*limits[0])
        return [g for g in choices if supported(parse_time_grain(g))]

    def _common_reachable_dimensions(self, metric_names: tuple[str, ...]) -> list[str]:
        if not metric_names:
            return []
        first = list(self.catalog.metric_reachable_dimensions.get(metric_names[0], ()))
        common = set(first)
        for m in metric_names[1:]:
            common &= set(self.catalog.metric_reachable_dimensions.get(m, ()))
        return [d for d in first if d in common]

    def _ordered_roots(self, metric_names: tuple[str, ...]) -> list[str]:
        roots: list[str] = []
        for m_name in metric_names:
            for r in self.catalog.metric_root_datasets[m_name]:
                if r not in roots:
                    roots.append(r)
        return roots

    @staticmethod
    def _validate_filter_value(flt: FilterClause) -> None:
        if flt.op == "in":
            if not isinstance(flt.value, (list, tuple, set)) or len(flt.value) == 0:
                raise StructuredQueryError(
                    code="INVALID_FILTER_VALUE",
                    message=f"Filter '{flt.field} in ...' requires a non-empty list of values.",
                    expected="non-empty list",
                    received=flt.value,
                    repair_hint="Pass a non-empty list for 'in' filters.",
                )
        else:
            if isinstance(flt.value, (list, tuple, dict, set)):
                raise StructuredQueryError(
                    code="INVALID_FILTER_VALUE",
                    message=f"Filter '{flt.field} {flt.op}' expects a scalar value, got {type(flt.value).__name__}.",
                    expected="scalar value",
                    received=flt.value,
                    repair_hint="Use 'in' for lists or provide a scalar value.",
                )
            if flt.value is None and flt.op in (">", ">=", "<", "<="):
                raise StructuredQueryError(
                    code="INVALID_FILTER_VALUE",
                    message=f"Comparison operator '{flt.op}' on '{flt.field}' cannot take NULL/None.",
                    received=None,
                    repair_hint="Provide a non-null comparison value.",
                )

    def _check_additivity_guard(
        self,
        base_metrics: tuple[str, ...],
        requested_dims: tuple[str, ...],
        query: MetricQuery,
        parsed_grain: ParsedTimeGrain,
    ) -> None:
        pinned_eq_fields = {flt.field for flt in query.filters if flt.op == "="}
        dim_or_pinned = set(requested_dims) | pinned_eq_fields

        for m_name in base_metrics:
            m = self.catalog.metrics[m_name]
            if m.additivity == "additive":
                continue

            requires_time_guard = m.additivity == "semi_additive" or (
                m.additivity == "non_additive" and m.enforce_pk_grain
            )
            requires_pk_guard = m.additivity == "non_additive" and m.enforce_pk_grain

            if not requires_time_guard and not requires_pk_guard:
                continue

            assert m.root_dataset is not None
            ds = self.catalog.datasets[m.root_dataset]
            alt_candidates = self.catalog.suggest_alternative_metrics(
                m_name, require_rollable=True
            )
            allowed_list = list(
                effective_allowed_calendar_grains(ds.allowed_grains, ds.min_grain)
            )

            if (
                requires_time_guard
                and parsed_grain.kind == "total"
                and query.time_range is not None
                and spans_multiple_periods(
                    query.time_range[0],
                    query.time_range[1],
                    allowed_grains=ds.allowed_grains,
                    min_grain=ds.min_grain,
                )
            ):
                alt_hint = (
                    f" or use rollable metrics such as {alt_candidates[:3]}"
                    if alt_candidates
                    else ""
                )
                expected_grain = allowed_list[0] if allowed_list else "single native period"
                raise StructuredQueryError(
                    code="NON_ADDITIVE_ROLLUP_FORBIDDEN",
                    message=(
                        f"Non-additive metric '{m_name}' on '{ds.name}' cannot be rolled up "
                        f"across multiple periods with time_grain='total' "
                        f"({query.time_range[0]}..{query.time_range[1]})."
                    ),
                    expected=f"time_grain='{expected_grain}' or single native period",
                    received={
                        "time_grain": parsed_grain.raw,
                        "time_range": [
                            query.time_range[0].isoformat(),
                            query.time_range[1].isoformat(),
                        ],
                    },
                    candidates=alt_candidates,
                    repair_hint=(
                        f"Set time_grain='{expected_grain}' and include native grouping keys"
                        f"{alt_hint}."
                    ),
                )

            if requires_pk_guard:
                non_time_pks = [
                    pk for pk in ds.primary_key if pk != ds.default_time and pk != ds.partition_key
                ]
                missing_pks = [
                    f"{ds.name}.{pk}" for pk in non_time_pks if f"{ds.name}.{pk}" not in dim_or_pinned
                ]
                if missing_pks:
                    alt_hint = (
                        f", or switch to rollable metrics {alt_candidates[:3]}"
                        if alt_candidates
                        else ""
                    )
                    raise StructuredQueryError(
                        code="NON_ADDITIVE_ROLLUP_FORBIDDEN",
                        message=(
                            f"Non-additive metric '{m_name}' requires native grain keys {missing_pks} "
                            "to be in dimensions or pinned via '=' filters."
                        ),
                        expected=missing_pks,
                        received=list(requested_dims),
                        candidates=alt_candidates,
                        repair_hint=f"Add {missing_pks} to dimensions (or '=' filter){alt_hint}.",
                    )

    def _resolve_bucket_joins(
        self,
        *,
        root_name: str,
        target_fields: dict[str, set[str]],
        explicit_paths: dict[str, list[str]],
    ) -> tuple[tuple[JoinStep, ...], dict[str, str]]:
        alias_by_dataset: dict[str, str] = {root_name: "base"}
        joins: list[JoinStep] = []
        seen_rel_edges: dict[tuple[str, str], str] = {}
        dim_idx = 0

        for target, fields in target_fields.items():
            if target == root_name:
                continue
            paths = self.catalog.path_cache.get((root_name, target), ())
            if not paths:
                raise StructuredQueryError(
                    code="DIMENSION_UNREACHABLE",
                    message=(
                        f"No valid relationship path from root dataset '{root_name}' to "
                        f"'{target}' for {', '.join(sorted(fields))}."
                    ),
                    received=target,
                    candidates=list(self.catalog.dataset_reachable_dimensions.get(root_name, ())),
                    repair_hint=(
                        f"Use one of the reachable dimensions for '{root_name}', "
                        "or query metrics sharing a common dimension table."
                    ),
                )

            key = f"{root_name}->{target}"
            explicit = explicit_paths.get(key, explicit_paths.get(target))
            if explicit is None and len(paths) == 1:
                chosen_path = paths[0]
            else:
                options = [[r.name for r in path] for path in paths]
                if explicit not in options:
                    raise StructuredQueryError(
                        code="AMBIGUOUS_JOIN_PATH" if explicit is None else "INVALID_EXPLICIT_PATH",
                        message=(
                            f"Multiple join paths exist from '{root_name}' to '{target}'."
                            if explicit is None
                            else f"Path {explicit} does not match any valid path for '{key}'."
                        ),
                        expected=options,
                        received=explicit,
                        candidates=[" -> ".join(names) for names in options],
                        repair_hint=(
                            f"Set explicit_paths[\"{key}\"] to one of the relationship "
                            "arrays in expected, in the given order."
                        ),
                    )
                chosen_path = paths[options.index(explicit)]

            cur_alias = "base"
            for rel in chosen_path:
                edge_key = (cur_alias, rel.name)
                if edge_key in seen_rel_edges:
                    cur_alias = seen_rel_edges[edge_key]
                    alias_by_dataset.setdefault(rel.to_dataset, cur_alias)
                    continue
                next_alias = f"d_{dim_idx}"
                dim_idx += 1
                target_source = self.catalog.datasets[rel.to_dataset].source
                joins.append(
                    JoinStep(
                        alias=next_alias,
                        from_alias=cur_alias,
                        relationship=rel,
                        target_source=target_source,
                    )
                )
                seen_rel_edges[edge_key] = next_alias
                alias_by_dataset.setdefault(rel.to_dataset, next_alias)
                cur_alias = next_alias
            alias_by_dataset[target] = cur_alias

        return tuple(joins), alias_by_dataset
