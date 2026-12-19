"""Phase 3 acceptance tests: QueryPlanner guardrails & SQLGlot AST compiler."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import math
import pytest
import sqlglot
from sqlglot import exp
import yaml

from metrickite.compiler.planner import QueryPlanner
from metrickite.compiler.query import FilterClause, MetricQuery
from metrickite.compiler.sql_builder import SqlBuilder
from metrickite.errors import StructuredQueryError
from metrickite.semantic.loader import load_catalog, load_catalog_from_yaml


def _compile_sql(model_yaml_path: Path, query: MetricQuery) -> str:
    catalog = load_catalog(model_yaml_path)
    plan = QueryPlanner(catalog).plan(query)
    return SqlBuilder(catalog).build(plan)


def test_partition_pruning_no_strptime_in_where(model_yaml_path: Path) -> None:
    for grain in ("total", "month", "day"):
        sql = _compile_sql(
            model_yaml_path,
            MetricQuery(
                metrics=["gross_sales", "fulfillment_rate"],
                dimensions=["dim_store.region"],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
                time_grain=grain,  # type: ignore[arg-type]
            ),
        )
        parsed = sqlglot.parse_one(sql, read="duckdb")
        wheres = list(parsed.find_all(exp.Where))
        assert wheres, "Compiled SQL must contain WHERE partition pruning."
        for where_node in wheres:
            where_sql = where_node.sql(dialect="duckdb").upper()
            assert "STRPTIME" not in where_sql
            assert "STR_TO_TIME" not in where_sql
            assert not list(where_node.find_all(exp.StrToTime))
            assert "20260701" in where_sql
            assert "20260801" in where_sql


def test_cross_dws_anti_fanout_full_outer_join(
    model_yaml_path: Path, warehouse_db: Path
) -> None:
    sql = _compile_sql(
        model_yaml_path,
        MetricQuery(
            metrics=[
                "gross_sales",
                "fulfillment_rate",
                "ontime_dispatch_rate",
                "incident_per_100_orders",
            ],
            dimensions=["dim_store.region"],
            time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            time_grain="total",
        ),
    )

    parsed = sqlglot.parse_one(sql, read="duckdb")
    with_node = parsed.args.get("with_")
    assert with_node is not None and len(with_node.expressions) == 2

    joins = list(parsed.find_all(exp.Join))
    outer_joins = [
        j for j in joins if (j.args.get("kind") or "").upper() == "OUTER" or (j.args.get("side") or "").upper() == "FULL"
    ]
    assert len(outer_joins) >= 1
    assert "IS NOT DISTINCT FROM" in sql.upper()

    conn = duckdb.connect(str(warehouse_db), read_only=True)
    try:
        compiled_df = conn.execute(sql).df()
        baseline_df = conn.execute(
            """
            WITH o_agg AS (
                SELECT
                    d.region AS region,
                    SUM(o.gross_sales) AS gross_sales,
                    SUM(o.fulfilled_cnt) AS fulfilled_orders,
                    SUM(o.order_cnt) AS total_orders
                FROM dws.dws_order_store_1d o
                LEFT JOIN dim.dim_store d ON o.store_id = d.store_id
                WHERE o.dt >= '20260701' AND o.dt < '20260801'
                GROUP BY 1
            ),
            s_agg AS (
                SELECT
                    d.region AS region,
                    SUM(s.ontime_dispatch_cnt) AS ontime_dispatch_cnt,
                    SUM(s.dispatch_cnt) AS dispatch_cnt,
                    SUM(s.delay_incident_cnt) AS delay_incident_cnt
                FROM dws.dws_shipment_store_1d s
                LEFT JOIN dim.dim_store d ON s.store_id = d.store_id
                WHERE s.dt >= '20260701' AND s.dt < '20260801'
                GROUP BY 1
            )
            SELECT
                COALESCE(o_agg.region, s_agg.region) AS region,
                COALESCE(o_agg.gross_sales, 0) AS gross_sales,
                CAST(COALESCE(o_agg.fulfilled_orders, 0) AS DOUBLE)
                    / NULLIF(CAST(COALESCE(o_agg.total_orders, 0) AS DOUBLE), 0) AS fulfillment_rate,
                CAST(COALESCE(s_agg.ontime_dispatch_cnt, 0) AS DOUBLE)
                    / NULLIF(CAST(COALESCE(s_agg.dispatch_cnt, 0) AS DOUBLE), 0) AS ontime_dispatch_rate,
                CAST(COALESCE(s_agg.delay_incident_cnt, 0) * 100 AS DOUBLE)
                    / NULLIF(CAST(COALESCE(o_agg.total_orders, 0) AS DOUBLE), 0) AS incident_per_100_orders
            FROM o_agg
            FULL OUTER JOIN s_agg ON o_agg.region IS NOT DISTINCT FROM s_agg.region
            ORDER BY region ASC NULLS LAST
            """
        ).df()
    finally:
        conn.close()

    assert len(compiled_df) == len(baseline_df) == 4  # AMER, APAC, EMEA, NULL(orphan)
    for col_left, col_right in [
        ("dim_store.region", "region"),
        ("gross_sales", "gross_sales"),
        ("fulfillment_rate", "fulfillment_rate"),
        ("ontime_dispatch_rate", "ontime_dispatch_rate"),
        ("incident_per_100_orders", "incident_per_100_orders"),
    ]:
        for a, b in zip(compiled_df[col_left], baseline_df[col_right]):
            if a is None or (isinstance(a, float) and math.isnan(a)):
                assert b is None or (isinstance(b, float) and math.isnan(b))
            elif isinstance(a, str):
                assert a == b
            else:
                assert a == pytest.approx(b, rel=1e-9, abs=1e-9)


def test_zero_division_returns_null(model_yaml_path: Path, warehouse_db: Path) -> None:
    sql = _compile_sql(
        model_yaml_path,
        MetricQuery(
            metrics=["dispatch_cnt", "ontime_dispatch_rate", "delay_incident_cnt"],
            dimensions=["dim_store.city"],
            time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            filters=[FilterClause(field="dim_store.city", op="=", value="Berlin")],
        ),
    )

    conn = duckdb.connect(str(warehouse_db), read_only=True)
    try:
        df = conn.execute(sql).df()
    finally:
        conn.close()

    assert len(df) == 1
    assert df.loc[0, "dim_store.city"] == "Berlin"
    assert df.loc[0, "dispatch_cnt"] == 0
    assert df.loc[0, "delay_incident_cnt"] == 3
    val = df.loc[0, "ontime_dispatch_rate"]
    assert val is None or (isinstance(val, float) and math.isnan(val))


def test_orphan_row_preserved_via_left_join(
    model_yaml_path: Path, warehouse_db: Path
) -> None:
    catalog = load_catalog(model_yaml_path)
    planner = QueryPlanner(catalog)
    builder = SqlBuilder(catalog)

    total_sql = builder.build(
        planner.plan(
            MetricQuery(
                metrics=["gross_sales"],
                dimensions=[],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            )
        )
    )
    by_region_sql = builder.build(
        planner.plan(
            MetricQuery(
                metrics=["gross_sales"],
                dimensions=["dim_store.region"],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            )
        )
    )

    conn = duckdb.connect(str(warehouse_db), read_only=True)
    try:
        raw_sum = conn.execute(
            "SELECT SUM(gross_sales) FROM dws.dws_order_store_1d WHERE dt >= '20260701' AND dt < '20260801'"
        ).fetchone()[0]
        compiled_total = conn.execute(total_sql).fetchone()[0]
        region_df = conn.execute(by_region_sql).df()
    finally:
        conn.close()

    assert compiled_total == pytest.approx(raw_sum, rel=1e-9)
    assert region_df["gross_sales"].sum() == pytest.approx(raw_sum, rel=1e-9)
    orphan_rows = region_df[region_df["dim_store.region"].isna()]
    assert len(orphan_rows) == 1
    assert orphan_rows.iloc[0]["gross_sales"] == pytest.approx(420.5)


def test_non_additive_ads_guardrails(
    model_yaml_path: Path, warehouse_db: Path
) -> None:
    catalog = load_catalog(model_yaml_path)
    planner = QueryPlanner(catalog)
    builder = SqlBuilder(catalog)

    # 1. Disallowed day grain on ADS monthly table
    with pytest.raises(StructuredQueryError) as exc_day:
        planner.plan(
            MetricQuery(
                metrics=["ads_monthly_fulfillment_rate"],
                dimensions=["ads_region_sales_1m.region"],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
                time_grain="day",
            )
        )
    assert exc_day.value.code == "UNSUPPORTED_TIME_GRAIN"
    assert exc_day.value.repair_hint

    # 2. Disallowed multi-month total rollup on ADS non-additive metric
    with pytest.raises(StructuredQueryError) as exc_total:
        planner.plan(
            MetricQuery(
                metrics=["ads_monthly_fulfillment_rate"],
                dimensions=["ads_region_sales_1m.region"],
                time_range=(date(2026, 6, 1), date(2026, 8, 1)),
                time_grain="total",
            )
        )
    assert exc_total.value.code == "NON_ADDITIVE_ROLLUP_FORBIDDEN"
    assert exc_total.value.repair_hint

    # 3. Disallowed cross-region rollup when region PK is omitted
    with pytest.raises(StructuredQueryError) as exc_region:
        planner.plan(
            MetricQuery(
                metrics=["ads_monthly_fulfillment_rate"],
                dimensions=[],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
                time_grain="month",
            )
        )
    assert exc_region.value.code == "NON_ADDITIVE_ROLLUP_FORBIDDEN"
    assert "fulfillment_rate" in exc_region.value.candidates

    # 4. Valid ADS query at native (month, region) grain succeeds and matches table
    valid_plan = planner.plan(
        MetricQuery(
            metrics=["ads_monthly_fulfillment_rate", "monthly_active_stores"],
            dimensions=["ads_region_sales_1m.region"],
            time_range=(date(2026, 6, 1), date(2026, 8, 1)),
            time_grain="month",
        )
    )
    sql = builder.build(valid_plan)
    conn = duckdb.connect(str(warehouse_db), read_only=True)
    try:
        df = conn.execute(sql).df()
    finally:
        conn.close()
    assert len(df) == 6
    assert set(df["time_bucket"]) == {"2026-06", "2026-07"}


def test_ambiguous_join_path_detection_and_explicit_resolution(
    model_yaml_path: Path,
) -> None:
    data = yaml.safe_load(model_yaml_path.read_text(encoding="utf-8"))
    data["relationships"].append(
        {
            "name": "dws_orders_to_dim_store_alt",
            "from": "dws_orders",
            "to": "dim_store",
            "from_columns": ["store_id"],
            "to_columns": ["store_id"],
            "cardinality": "ManyToOne",
        }
    )
    catalog = load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)
    planner = QueryPlanner(catalog)
    builder = SqlBuilder(catalog)

    with pytest.raises(StructuredQueryError) as exc_info:
        planner.plan(
            MetricQuery(
                metrics=["gross_sales"],
                dimensions=["dim_store.region"],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            )
        )
    assert exc_info.value.code == "AMBIGUOUS_JOIN_PATH"
    assert "dws_orders_to_dim_store" in exc_info.value.candidates
    assert "dws_orders_to_dim_store_alt" in exc_info.value.candidates

    # Passing explicit_paths resolves the ambiguity cleanly
    resolved_plan = planner.plan(
        MetricQuery(
            metrics=["gross_sales"],
            dimensions=["dim_store.region"],
            time_range=(date(2026, 7, 1), date(2026, 8, 1)),
            explicit_paths={"dim_store": ["dws_orders_to_dim_store_alt"]},
        )
    )
    sql = builder.build(resolved_plan)
    assert "dim.dim_store" in sql


def test_catalog_metric_asts_never_mutated(model_yaml_path: Path) -> None:
    catalog = load_catalog(model_yaml_path)
    before_rate = catalog.metrics["fulfillment_rate"].ast.sql(dialect="duckdb")
    before_sales = catalog.metrics["gross_sales"].ast.sql(dialect="duckdb")

    planner = QueryPlanner(catalog)
    builder = SqlBuilder(catalog)
    builder.build(
        planner.plan(
            MetricQuery(
                metrics=["fulfillment_rate", "gross_sales", "incident_per_100_orders"],
                dimensions=["dim_store.region"],
                time_range=(date(2026, 7, 1), date(2026, 8, 1)),
                time_grain="month",
            )
        )
    )

    assert catalog.metrics["fulfillment_rate"].ast.sql(dialect="duckdb") == before_rate
    assert catalog.metrics["gross_sales"].ast.sql(dialect="duckdb") == before_sales
