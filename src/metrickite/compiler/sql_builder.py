"""SQLGlot AST-based SQL builder for CompiledQueryPlan."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Mapping

from sqlglot import exp, to_table

from metrickite.compiler.planner import CompiledQueryPlan, ResolvedFilter, SubQueryPlan
from metrickite.errors import StructuredQueryError
from metrickite.semantic.catalog import CompiledField, CompiledSemanticCatalog
from metrickite.semantic.schema import MetricFilterDef
from metrickite.semantic.time_grain import ParsedTimeGrain


_GRAIN_STRFTIME_FORMAT: dict[str, str] = {
    "year": "%Y",
    "quarter": "%Y-%m-%d",
    "month": "%Y-%m",
    "week": "%Y-%m-%d",
    "day": "%Y-%m-%d",
    "hour": "%Y-%m-%d %H:%M:%S",
    "minute": "%Y-%m-%d %H:%M:%S",
    "second": "%Y-%m-%d %H:%M:%S",
}


class SqlBuilder:
    """Construct SQLGlot ASTs from CompiledQueryPlan and render dialect SQL."""

    def __init__(self, catalog: CompiledSemanticCatalog) -> None:
        self.catalog = catalog

    def build_ast(self, plan: CompiledQueryPlan) -> exp.Expression:
        """Build complete WITH ... SELECT AST without mutating catalog ASTs."""
        if not plan.subqueries:
            raise StructuredQueryError(
                code="EMPTY_QUERY_PLAN",
                message="CompiledQueryPlan contains no subqueries.",
                repair_hint="Include at least one metric in MetricQuery.",
            )

        ctes: list[exp.CTE] = []
        bucket_by_base: dict[str, str] = {}
        for sq in plan.subqueries:
            cte_select = self._build_subquery_ast(sq, plan)
            ctes.append(
                exp.CTE(
                    this=cte_select,
                    alias=exp.TableAlias(this=exp.to_identifier(sq.bucket_alias)),
                )
            )
            for base_m in sq.base_metrics:
                bucket_by_base[base_m] = sq.bucket_alias

        outer = self._build_outer_ast(plan, bucket_by_base)
        outer.set("with_", exp.With(expressions=ctes))
        return outer

    def build(self, plan: CompiledQueryPlan) -> str:
        """Build AST and render SQL in catalog.dialect."""
        ast = self.build_ast(plan)
        return ast.sql(dialect=self.catalog.dialect, pretty=True)

    def _build_subquery_ast(
        self, sq: SubQueryPlan, plan: CompiledQueryPlan
    ) -> exp.Select:
        group_exprs: list[exp.Expression] = []
        select_exprs: list[exp.Expression] = []

        # Optional time_bucket projection & group key
        if plan.parsed_time_grain.kind != "total":
            tb_expr = self._time_bucket_expr(sq, plan.parsed_time_grain)
            select_exprs.append(exp.alias_(tb_expr, "time_bucket"))
            group_exprs.append(tb_expr.copy())

        # Dimension projections & group keys (resolved through Ossie field ASTs)
        for dim in sq.dimensions:
            col_expr = _qualify_field_ast(dim.field_ast, dim.table_alias)
            select_exprs.append(exp.alias_(col_expr, dim.cte_col))
            group_exprs.append(col_expr.copy())

        # Base metrics: resolve declared field expressions -> physical columns without mutating catalog AST
        for base_name in sq.base_metrics:
            metric = self.catalog.metrics[base_name]
            metric_ast = _resolve_base_metric_ast(metric.ast, sq.dataset.fields, "base")
            if metric.filters:
                cond_expr = _combine_and(
                    [
                        _build_metric_filter_expr(flt, sq.dataset.fields)
                        for flt in metric.filters
                    ]
                )
                metric_ast = _inject_condition_into_aggs(metric_ast, cond_expr)
            select_exprs.append(exp.alias_(metric_ast, base_name))

        # Presence marker for outer join diagnostics
        select_exprs.append(
            exp.alias_(exp.Boolean(this=True), f"__present_{sq.bucket_alias}")
        )

        base_table = _source_to_table(sq.dataset.source)
        query = exp.Select(expressions=select_exprs).from_(
            exp.alias_(base_table, "base", table=True)
        )

        # Deduplicated LEFT JOINs to dimension tables (supports 1..N snowflake hops)
        for join_step in sq.joins:
            from_ds = self.catalog.datasets[join_step.relationship.from_dataset]
            to_ds = self.catalog.datasets[join_step.relationship.to_dataset]
            on_conditions = [
                exp.EQ(
                    this=_qualify_field_ast(
                        from_ds.fields[f_col].ast,
                        join_step.from_alias,
                        parenthesize_complex=True,
                    ),
                    expression=_qualify_field_ast(
                        to_ds.fields[t_col].ast,
                        join_step.alias,
                        parenthesize_complex=True,
                    ),
                )
                for f_col, t_col in zip(
                    join_step.relationship.from_columns,
                    join_step.relationship.to_columns,
                )
            ]
            join_on = _combine_and(on_conditions)
            target_table = _source_to_table(join_step.target_source)
            query = query.join(
                exp.alias_(target_table, join_step.alias, table=True),
                on=join_on,
                join_type="LEFT",
            )

        # WHERE: time range (including local partition pruning) + user filters
        where_parts: list[exp.Expression] = list(
            self._partition_predicates(sq, plan.time_range)
        )
        for flt in sq.filters:
            where_parts.append(self._filter_expr(flt))

        if where_parts:
            query = query.where(_combine_and(where_parts))

        if group_exprs:
            query = query.group_by(*group_exprs)

        return query

    def _build_outer_ast(
        self, plan: CompiledQueryPlan, bucket_by_base: dict[str, str]
    ) -> exp.Select:
        group_keys: list[tuple[str, str]] = []  # (cte_col, output_alias)
        if plan.parsed_time_grain.kind != "total":
            group_keys.append(("time_bucket", "time_bucket"))
        for dim in plan.dimensions:
            group_keys.append((dim.cte_col, dim.qualified_name))

        cte_aliases = [sq.bucket_alias for sq in plan.subqueries]
        select_exprs: list[exp.Expression] = []

        for cte_col, out_alias in group_keys:
            if len(cte_aliases) == 1:
                key_expr: exp.Expression = exp.column(cte_col, table=cte_aliases[0])
            else:
                cols = [exp.column(cte_col, table=alias) for alias in cte_aliases]
                key_expr = exp.Coalesce(this=cols[0], expressions=cols[1:])
            out_id = _output_identifier(out_alias)
            select_exprs.append(exp.alias_(key_expr, out_id))

        expanded_metrics: dict[str, exp.Expression] = {}
        for m_name in plan.requested_metrics:
            metric_expr = self._expand_metric_ast(m_name, bucket_by_base)
            expanded_metrics[m_name] = metric_expr
            select_exprs.append(exp.alias_(metric_expr, exp.to_identifier(m_name)))

        outer = exp.Select(expressions=select_exprs).from_(
            exp.Table(this=exp.to_identifier(cte_aliases[0]))
        )

        for idx in range(1, len(cte_aliases)):
            cur_alias = cte_aliases[idx]
            prev_aliases = cte_aliases[:idx]
            if not group_keys:
                on_expr: exp.Expression = exp.Boolean(this=True)
            else:
                eqs: list[exp.Expression] = []
                for cte_col, _ in group_keys:
                    if len(prev_aliases) == 1:
                        left_expr: exp.Expression = exp.column(
                            cte_col, table=prev_aliases[0]
                        )
                    else:
                        prev_cols = [
                            exp.column(cte_col, table=pa) for pa in prev_aliases
                        ]
                        left_expr = exp.Coalesce(
                            this=prev_cols[0], expressions=prev_cols[1:]
                        )
                    right_expr = exp.column(cte_col, table=cur_alias)
                    eqs.append(exp.NullSafeEQ(this=left_expr, expression=right_expr))
                on_expr = _combine_and(eqs)

            outer = outer.join(
                exp.Table(this=exp.to_identifier(cur_alias)),
                on=on_expr,
                join_type="FULL OUTER",
            )

        if plan.having:
            having_conds: list[exp.Expression] = []
            for h in plan.having:
                target_expr = expanded_metrics[h.metric].copy()
                having_conds.append(_comparison_expr(target_expr, h.op, h.value, "number"))
            outer = outer.where(_combine_and(having_conds))

        if plan.order_by:
            order_exprs = [
                exp.Ordered(
                    this=_output_identifier(o.field),
                    desc=(o.direction == "desc"),
                    nulls_first=(o.nulls == "first"),
                )
                for o in plan.order_by
            ]
            outer = outer.order_by(*order_exprs)
        elif group_keys:
            order_exprs = [
                exp.Ordered(this=_output_identifier(out_alias), desc=False, nulls_first=False)
                for _, out_alias in group_keys
            ]
            outer = outer.order_by(*order_exprs)

        return outer.limit(plan.limit)

    def _expand_metric_ast(
        self, metric_name: str, bucket_by_base: dict[str, str]
    ) -> exp.Expression:
        metric = self.catalog.metrics[metric_name]
        if metric.metric_type == "base":
            bucket_alias = bucket_by_base[metric_name]
            col_ref = exp.column(metric_name, table=bucket_alias)
            if metric.additivity == "additive":
                return exp.Coalesce(this=col_ref, expressions=[exp.Literal.number(0)])
            return col_ref

        cloned = metric.ast.copy()
        if metric.zero_division == "null":
            cloned = _rewrite_safe_division(cloned)

        def _substitute(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Column) and not node.table:
                expanded = self._expand_metric_ast(node.name, bucket_by_base)
                if isinstance(expanded, (exp.Column, exp.Coalesce)):
                    return expanded
                return exp.Paren(this=expanded)
            return node

        return cloned.transform(_substitute)

    @staticmethod
    def _time_bucket_expr(
        sq: SubQueryPlan, grain: ParsedTimeGrain
    ) -> exp.Expression:
        base_col = _resolve_sq_time_expr(sq)
        fmt = sq.partition_format

        # Fast-path zero-parse string slicing for common fixed-width string partitions
        if fmt == "%Y%m%d" and grain.kind == "calendar" and grain.unit in ("day", "month"):
            year_part = exp.Substring(
                this=base_col.copy(),
                start=exp.Literal.number(1),
                length=exp.Literal.number(4),
            )
            month_part = exp.Substring(
                this=base_col.copy(),
                start=exp.Literal.number(5),
                length=exp.Literal.number(2),
            )
            if grain.unit == "month":
                return exp.Concat(
                    expressions=[year_part, exp.Literal.string("-"), month_part]
                )
            day_part = exp.Substring(
                this=base_col.copy(),
                start=exp.Literal.number(7),
                length=exp.Literal.number(2),
            )
            return exp.Concat(
                expressions=[
                    year_part,
                    exp.Literal.string("-"),
                    month_part,
                    exp.Literal.string("-"),
                    day_part,
                ]
            )

        if fmt == "%Y-%m" and grain.kind == "calendar" and grain.unit == "month":
            return base_col

        # Parse string partition or cast native date/timestamp to TIMESTAMP
        if fmt:
            ts_expr: exp.Expression = exp.StrToTime(
                this=base_col, format=exp.Literal.string(fmt)
            )
        else:
            ts_expr = exp.cast(base_col, "TIMESTAMP")

        if grain.kind == "interval":
            assert grain.unit is not None
            interval_expr = exp.Interval(
                this=exp.Literal.number(grain.amount),
                unit=exp.Var(this=grain.unit.upper()),
            )
            bucketed: exp.Expression = exp.Anonymous(
                this="TIME_BUCKET", expressions=[interval_expr, ts_expr]
            )
            return exp.TimeToStr(
                this=bucketed, format=exp.Literal.string("%Y-%m-%d %H:%M:%S")
            )

        assert grain.unit is not None
        truncated = exp.DateTrunc(
            unit=exp.Literal.string(grain.unit), this=ts_expr
        )
        out_fmt = _GRAIN_STRFTIME_FORMAT.get(grain.unit, "%Y-%m-%d")
        return exp.TimeToStr(this=truncated, format=exp.Literal.string(out_fmt))

    @staticmethod
    def _partition_predicates(
        sq: SubQueryPlan,
        time_range: tuple[date, date] | tuple[datetime, datetime] | None,
    ) -> tuple[exp.Expression, ...]:
        if time_range is None or (sq.time_column is None and sq.time_field_ast is None):
            return ()

        start, end = time_range
        col = _resolve_sq_time_expr(sq, parenthesize_complex=True)
        fmt = sq.partition_format

        if fmt:
            if fmt in ("%Y-%m", "%Y%m"):
                start_lit = exp.Literal.string(start.strftime(fmt))
                last_inclusive = end - timedelta(days=1)
                if last_inclusive.month == 12:
                    next_month = date(last_inclusive.year + 1, 1, 1)
                else:
                    next_month = date(last_inclusive.year, last_inclusive.month + 1, 1)
                end_lit = exp.Literal.string(next_month.strftime(fmt))
                return (
                    exp.GTE(this=col.copy(), expression=start_lit),
                    exp.LT(this=col.copy(), expression=end_lit),
                )

            start_lit = exp.Literal.string(start.strftime(fmt))
            end_lit = exp.Literal.string(end.strftime(fmt))
            return (
                exp.GTE(this=col.copy(), expression=start_lit),
                exp.LT(this=col.copy(), expression=end_lit),
            )

        use_ts = (
            sq.time_column_type == "timestamp"
            or isinstance(start, datetime)
            or isinstance(end, datetime)
        )
        if use_ts:
            start_str = start.isoformat() if isinstance(start, datetime) else f"{start.isoformat()} 00:00:00"
            end_str = end.isoformat() if isinstance(end, datetime) else f"{end.isoformat()} 00:00:00"
            cast_type = "TIMESTAMP"
        else:
            start_str = start.isoformat()
            end_str = end.isoformat()
            cast_type = "DATE"

        return (
            exp.GTE(
                this=col.copy(),
                expression=exp.cast(exp.Literal.string(start_str), cast_type),
            ),
            exp.LT(
                this=col.copy(),
                expression=exp.cast(exp.Literal.string(end_str), cast_type),
            ),
        )

    @staticmethod
    def _filter_expr(flt: ResolvedFilter) -> exp.Expression:
        col = _qualify_field_ast(
            flt.field_ast, flt.table_alias, parenthesize_complex=True
        )
        return _comparison_expr(col, flt.op, flt.value, flt.data_type)


def _resolve_sq_time_expr(
    sq: SubQueryPlan, *, parenthesize_complex: bool = False
) -> exp.Expression:
    if sq.time_field_ast is not None:
        return _qualify_field_ast(
            sq.time_field_ast, sq.time_table_alias, parenthesize_complex=parenthesize_complex
        )
    assert sq.time_column is not None
    return exp.column(sq.time_column, table=sq.time_table_alias)


def _source_to_table(source: str) -> exp.Table:
    lowered = source.lower()
    if (
        "/" in source
        or "\\" in source
        or "*" in source
        or lowered.endswith((".parquet", ".csv", ".json", ".ndjson"))
    ):
        return exp.Table(this=exp.Literal.string(source))
    return to_table(source)


def _comparison_expr(
    left: exp.Expression, op: str, value: Any, data_type: str
) -> exp.Expression:
    if op == "in":
        lits = [_to_sql_literal(v, data_type) for v in value]
        return exp.In(this=left, expressions=lits)

    if value is None:
        is_null = exp.Is(this=left, expression=exp.Null())
        return is_null if op == "=" else exp.Not(this=is_null)

    lit = _to_sql_literal(value, data_type)
    op_map = {
        "=": exp.EQ,
        "!=": exp.NEQ,
        ">": exp.GT,
        ">=": exp.GTE,
        "<": exp.LT,
        "<=": exp.LTE,
    }
    return op_map[op](this=left, expression=lit)


def _build_metric_filter_expr(
    flt: MetricFilterDef, fields_map: Mapping[str, CompiledField]
) -> exp.Expression:
    col_name = flt.field.split(".", 1)[1] if "." in flt.field else flt.field
    cf = fields_map[col_name]
    col = _qualify_field_ast(cf.ast, "base", parenthesize_complex=True)
    return _comparison_expr(col, flt.op, flt.value, cf.data_type)


def _inject_condition_into_aggs(
    node: exp.Expression, cond: exp.Expression
) -> exp.Expression:
    def _wrap_agg(cur: exp.Expression) -> exp.Expression:
        if not isinstance(cur, exp.AggFunc):
            return cur
        copied = cur.copy()
        if isinstance(copied, exp.Count):
            inner = copied.this
            if isinstance(inner, exp.Star):
                copied.set(
                    "this",
                    exp.Case(ifs=[exp.If(this=cond.copy(), true=exp.Literal.number(1))]),
                )
                return copied
            if isinstance(inner, exp.Distinct):
                distinct_exprs = [
                    exp.Case(ifs=[exp.If(this=cond.copy(), true=e.copy())])
                    for e in inner.expressions
                ]
                copied.set("this", exp.Distinct(expressions=distinct_exprs))
                return copied
        if copied.this is not None:
            copied.set(
                "this",
                exp.Case(ifs=[exp.If(this=cond.copy(), true=copied.this.copy())]),
            )
        return copied

    return node.transform(_wrap_agg)


def _output_identifier(alias: str) -> exp.Identifier:
    return exp.to_identifier(alias, quoted="." in alias)


def _qualify_columns_to_table(node: exp.Expression, table_alias: str) -> exp.Expression:
    def _qualify(cur: exp.Expression) -> exp.Expression:
        if isinstance(cur, exp.Column):
            return exp.column(cur.name, table=table_alias)
        return cur

    return node.transform(_qualify)


def _qualify_field_ast(
    field_ast: exp.Expression,
    table_alias: str,
    *,
    parenthesize_complex: bool = False,
) -> exp.Expression:
    qualified = _qualify_columns_to_table(field_ast.copy(), table_alias)
    if parenthesize_complex and not isinstance(
        qualified, (exp.Column, exp.Literal, exp.Paren)
    ):
        return exp.Paren(this=qualified)
    return qualified


def _resolve_base_metric_ast(
    node: exp.Expression,
    fields_map: Mapping[str, CompiledField],
    table_alias: str,
) -> exp.Expression:
    """Resolve logical dataset field references in a base metric AST without recursing into replacements."""
    if isinstance(node, exp.Column):
        cf = fields_map.get(node.name)
        if cf is not None:
            return _qualify_field_ast(
                cf.ast, table_alias, parenthesize_complex=True
            )
        return exp.column(node.name, table=table_alias)

    copied = node.copy()
    for arg_key, arg_val in list(copied.args.items()):
        if isinstance(arg_val, exp.Expression):
            copied.set(
                arg_key, _resolve_base_metric_ast(arg_val, fields_map, table_alias)
            )
        elif isinstance(arg_val, list):
            copied.set(
                arg_key,
                [
                    _resolve_base_metric_ast(item, fields_map, table_alias)
                    if isinstance(item, exp.Expression)
                    else item
                    for item in arg_val
                ],
            )
    return copied


def _rewrite_safe_division(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Div):
        left = _rewrite_safe_division(node.this)
        right = _rewrite_safe_division(node.expression)
        return exp.Div(
            this=exp.cast(left, "DOUBLE"),
            expression=exp.Nullif(
                this=exp.cast(right, "DOUBLE"),
                expression=exp.Literal.number(0),
            ),
        )

    copied = node.copy()
    for arg_key, arg_val in list(copied.args.items()):
        if isinstance(arg_val, exp.Expression):
            copied.set(arg_key, _rewrite_safe_division(arg_val))
        elif isinstance(arg_val, list):
            copied.set(
                arg_key,
                [
                    _rewrite_safe_division(item) if isinstance(item, exp.Expression) else item
                    for item in arg_val
                ],
            )
    return copied


def _combine_and(conditions: list[exp.Expression]) -> exp.Expression:
    expr = conditions[0]
    for cond in conditions[1:]:
        expr = exp.And(this=expr, expression=cond)
    return expr


def _to_sql_literal(value: Any, data_type: str) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value)
    if isinstance(value, datetime):
        return exp.cast(exp.Literal.string(value.isoformat()), "TIMESTAMP")
    if isinstance(value, date):
        return exp.cast(exp.Literal.string(value.isoformat()), "DATE")
    if data_type == "date":
        return exp.cast(exp.Literal.string(str(value)), "DATE")
    if data_type in ("timestamp", "datetime"):
        return exp.cast(exp.Literal.string(str(value)), "TIMESTAMP")
    return exp.Literal.string(str(value))
