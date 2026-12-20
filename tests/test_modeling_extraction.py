"""Tests for deterministic data profiling, FK discovery, and Apache Ossie scaffolding."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest

from tests.fixtures.builders import (
    build_ecommerce_trap_duckdb,
    build_saas_parquet_dir,
)
from metrickite import (
    AnalysisEngine,
    DuckDBExecutor,
    SessionStore,
    load_catalog_from_yaml,
    profile_datasource,
    scaffold_ossie_yaml,
)


def test_profile_and_scaffold_commerce_warehouse(
    warehouse_db: Path, tmp_path: Path
) -> None:
    profile = profile_datasource(warehouse_db)
    assert profile["source_type"] == "duckdb"
    assert profile["profiling_stats"]["tables_profiled"] == 4

    by_table = {t["name"]: t for t in profile["tables"]}
    assert by_table["dim_store"]["role_hint"] == "dim"
    assert by_table["dws_order_store_1d"]["role_hint"] == "fact"
    assert by_table["dws_shipment_store_1d"]["role_hint"] == "fact"
    assert by_table["ads_region_sales_1m"]["role_hint"] == "fact"

    # Composite PKs detected
    assert by_table["dws_order_store_1d"]["candidate_primary_keys"][0]["columns"] == [
        "dt",
        "store_id",
    ]
    assert by_table["ads_region_sales_1m"]["candidate_primary_keys"][0]["columns"] == [
        "month_str",
        "region",
    ]

    # Partition format detection
    dt_col = next(c for c in by_table["dws_order_store_1d"]["columns"] if c["name"] == "dt")
    assert dt_col["partition_format"] == "%Y%m%d"
    month_col = next(c for c in by_table["ads_region_sales_1m"]["columns"] if c["name"] == "month_str")
    assert month_col["partition_format"] == "%Y-%m"

    # Orphan store detected on dws_order_store_1d -> dim_store
    rec_rels = [
        r for r in profile["candidate_relationships"] if r["status"] == "recommended"
    ]
    rec_edges = {
        (r["from_table"], r["from_column"], r["to_table"], r["to_column"])
        for r in rec_rels
    }
    assert rec_edges == {
        ("dws_order_store_1d", "store_id", "dim_store", "store_id"),
        ("dws_shipment_store_1d", "store_id", "dim_store", "store_id"),
    }
    order_rel = next(r for r in rec_rels if r["from_table"] == "dws_order_store_1d")
    assert order_rel["orphan_distinct_sampled"] == 1
    assert 0.95 < order_rel["containment"] < 1.0
    # A strong name match is worth showing, but an unmatched non-null key
    # must not silently promote the link into the generated catalog.
    assert order_rel["verification"]["orphan_rows"] == 1
    assert order_rel["adoption"] == "proposed"

    # Clarification question emitted for pre-aggregated ADS table
    assert any(
        q["category"] == "non_additive_rollup" and q["table"] == "ads_region_sales_1m"
        for q in profile["clarification_questions"]
    )

    # Both superset & zero-extension pure Ossie scaffolds pass strict schema validation
    yaml_superset = scaffold_ossie_yaml(profile, pure_ossie=False)
    yaml_pure = scaffold_ossie_yaml(profile, pure_ossie=True)
    cat_superset = load_catalog_from_yaml(yaml_superset, strict_ossie=True)
    cat_pure = load_catalog_from_yaml(yaml_pure, strict_ossie=True)
    assert "nonportable_extensions" not in yaml_pure
    assert "total_gross_sales" in cat_superset.metrics
    assert "total_gross_sales" in cat_pure.metrics
    for catalog in (cat_superset, cat_pure):
        assert {(r.from_dataset, r.to_dataset) for r in catalog.relationships.values()} == {
            ("dws_shipment_store_1d", "dim_store")
        }

    # The missing reference blocks only the cross-table query. All order
    # amounts, including the orphan's, remain in the ungrouped total.
    engine = AnalysisEngine(cat_superset, DuckDBExecutor(warehouse_db), SessionStore(tmp_path / "sess"))
    blocked = engine.query_metrics(
        metrics=["total_gross_sales"],
        dimensions=["dim_store.region"],
        start_date="2026-07-01",
        end_date="2026-08-01",
    )
    assert not blocked["ok"] and blocked["code"] == "DIMENSION_UNREACHABLE"
    res = engine.query_metrics(
        metrics=["total_gross_sales"],
        start_date="2026-07-01",
        end_date="2026-08-01",
    )
    assert res["ok"] is True
    semantic_sum = sum(r["total_gross_sales"] for r in res["rows"])

    conn = duckdb.connect(str(warehouse_db), read_only=True)
    try:
        raw_sum = float(
            conn.execute(
                "SELECT SUM(gross_sales) FROM dws.dws_order_store_1d WHERE dt >= '20260701' AND dt < '20260801'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    assert semantic_sum == pytest.approx(raw_sum, rel=1e-12)


def test_profile_and_scaffold_ecommerce_traps(tmp_path: Path) -> None:
    db_path = build_ecommerce_trap_duckdb(tmp_path / "ecom_traps.duckdb")
    profile = profile_datasource(db_path)

    rec_rels = [r for r in profile["candidate_relationships"] if r["status"] == "recommended"]
    pred_edges = {
        (r["from_table"], r["from_column"], r["to_table"], r["to_column"])
        for r in rec_rels
    }
    expected_edges = {
        ("fct_orders", "buyer_uid", "dim_users", "user_id"),
        ("fct_orders", "product_id", "dim_products", "id"),
        ("fct_orders", "billing_city_id", "dim_cities", "city_id"),
        ("fct_orders", "shipping_city_id", "dim_cities", "city_id"),
        ("dim_products", "category_id", "dim_categories", "category_id"),
    }
    assert pred_edges == expected_edges

    # Verify surrogate-key integer collision trap (product_id 1..30 vs dim_users.legacy_seq_id 1..2000) was suppressed
    trap_candidates = [
        r
        for r in profile["candidate_relationships"]
        if (r["from_table"], r["from_column"], r["to_table"], r["to_column"])
        == ("fct_orders", "product_id", "dim_users", "legacy_seq_id")
    ]
    assert trap_candidates
    assert trap_candidates[0]["status"] == "low_confidence"
    assert "surrogate_key_collision_penalty" in trap_candidates[0]["signals"]

    # Clarification questions detect order_status, dual role-playing city FKs, and multiple time columns
    q_cats = {q["category"] for q in profile["clarification_questions"]}
    assert {"status_filter", "ambiguous_relationship", "time_dimension"}.issubset(q_cats)

    yaml_text = scaffold_ossie_yaml(profile, pure_ossie=False)
    catalog = load_catalog_from_yaml(yaml_text, strict_ossie=True)
    engine = AnalysisEngine(catalog, DuckDBExecutor(db_path), SessionStore(tmp_path / "sess"))

    # Query 2-hop snowflake dim_categories.category_name + dim_users.country + role-playing city via explicit_paths
    res = engine.query_metrics(
        metrics=["total_gross_amount"],
        dimensions=["dim_categories.category_name"],
    )
    assert res["ok"] is True
    semantic_total = sum(r["total_gross_amount"] for r in res["rows"])

    res_city = engine.query_metrics(
        metrics=["total_gross_amount"],
        dimensions=["dim_cities.region"],
        explicit_paths={"dim_cities": ["fct_orders_shipping_city_id_to_dim_cities"]},
    )
    assert res_city["ok"] is True

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        raw_total = float(conn.execute("SELECT SUM(gross_amount) FROM fct_orders").fetchone()[0])
    finally:
        conn.close()
    assert semantic_total == pytest.approx(raw_total, abs=1e-9)


def test_profile_and_scaffold_parquet_and_csv_in_memory(tmp_path: Path) -> None:
    data_dir = build_saas_parquet_dir(tmp_path / "saas_files")
    # Also include a CSV lookup file to verify mixed Parquet+CSV profiling
    (data_dir / "dim_regions.csv").write_text(
        "country,region\nUS,AMER\nUK,EMEA\nDE,EMEA\nSG,APAC\n",
        encoding="utf-8",
    )

    profile = profile_datasource(data_dir)
    assert profile["source_type"] == "files"
    assert profile["profiling_stats"]["tables_profiled"] == 4

    yaml_text = scaffold_ossie_yaml(profile, pure_ossie=False)
    catalog = load_catalog_from_yaml(yaml_text, strict_ossie=True)
    engine = AnalysisEngine(catalog, DuckDBExecutor(":memory:"), SessionStore(tmp_path / "sess"))

    res = engine.query_metrics(
        metrics=["total_mrr_amount"],
        dimensions=["dim_regions.region", "dim_plans.plan_tier"],
    )
    assert res["ok"] is True
    semantic_mrr = sum(r["total_mrr_amount"] for r in res["rows"])

    conn = duckdb.connect(":memory:")
    try:
        raw_mrr = float(
            conn.execute(
                f"SELECT SUM(mrr_amount) FROM '{(data_dir / 'fct_subscriptions.parquet').as_posix()}'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    assert semantic_mrr == pytest.approx(raw_mrr, abs=1e-9)


def test_profile_sql_lineage_hints_from_dbt_style_sql(tmp_path: Path) -> None:
    db_path = tmp_path / "opaque_names.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE dim_users (id INTEGER, tier VARCHAR)")
        conn.executemany(
            "INSERT INTO dim_users VALUES (?, ?)",
            [(i, "VIP" if i % 2 == 0 else "FREE") for i in range(1, 501)],
        )
        conn.execute("CREATE TABLE fct_events (ev_id VARCHAR, u INTEGER, ev_date DATE, val DOUBLE)")
        conn.executemany(
            "INSERT INTO fct_events VALUES (?, ?, ?, ?)",
            [(f"E_{i}", (i % 10) + 1, date(2026, 7, 1), 10.0) for i in range(1, 101)],
        )
    finally:
        conn.close()

    # Without SQL hints, opaque col `u` (1..10) vs `dim_users.id` (1..500) suffers surrogate collision penalty
    prof_no_sql = profile_datasource(db_path)
    no_sql_rec = [
        r for r in prof_no_sql["candidate_relationships"] if r["status"] == "recommended"
    ]
    assert not any(r["from_column"] == "u" for r in no_sql_rec)

    # With dbt-style SQL hint (`JOIN {{ ref('dim_users') }} d ON e.u = d.id`), link is recovered!
    sql_dir = tmp_path / "sql"
    sql_dir.mkdir()
    (sql_dir / "mart_events.sql").write_text(
        """
        SELECT e.ev_id, d.tier, e.val
        FROM {{ ref('fct_events') }} e
        LEFT JOIN {{ ref('dim_users') }} d
          ON e.u = d.id
        """,
        encoding="utf-8",
    )
    prof_with_sql = profile_datasource(db_path, sql_dir=sql_dir)
    rec_with_sql = [
        r for r in prof_with_sql["candidate_relationships"] if r["status"] == "recommended"
    ]
    u_rel = next(r for r in rec_with_sql if r["from_column"] == "u")
    assert u_rel["to_table"] == "dim_users"
    assert u_rel["to_column"] == "id"
    assert "sql_lineage_join" in u_rel["signals"]


def test_profile_handles_empty_table_and_reserved_identifiers(tmp_path: Path) -> None:
    db_path = tmp_path / "edge_cases.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute('CREATE TABLE "order" ("user" VARCHAR, "group" VARCHAR, amount DOUBLE)')
        conn.executemany(
            'INSERT INTO "order" VALUES (?, ?, ?)',
            [("u1", "g1", 10.0), ("u2", "g1", 20.0)],
        )
        conn.execute("CREATE TABLE empty_fact (id VARCHAR, dt DATE, metric_val DOUBLE)")
    finally:
        conn.close()

    profile = profile_datasource(db_path)
    assert profile["profiling_stats"]["tables_profiled"] == 2
    by_name = {t["name"]: t for t in profile["tables"]}
    assert by_name["empty_fact"]["row_count"] == 0
    assert by_name["order"]["row_count"] == 2

    # Ensure scaffold passes strict Ossie schema even with SQL reserved keyword identifiers
    yaml_text = scaffold_ossie_yaml(profile, pure_ossie=False)
    catalog = load_catalog_from_yaml(yaml_text, strict_ossie=True)
    assert "order" in catalog.datasets
    assert "empty_fact" in catalog.datasets
