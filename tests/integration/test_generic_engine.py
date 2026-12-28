"""Comprehensive domain-agnostic tests on an E-Commerce + Parquet dataset."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Sequence

import duckdb
import pandas as pd
import pytest
import yaml

from metrickite import (
    AnalysisEngine,
    DuckDBExecutor,
    FilterClause,
    HavingClause,
    MetricQuery,
    OrderClause,
    QueryExecutor,
    QueryPlanner,
    SemanticValidationError,
    SessionStore,
    SqlBuilder,
    StructuredQueryError,
    load_catalog,
)


def _mk_ext(payload: dict) -> list[dict]:
    return [{"vendor_name": "METRICKITE", "data": {"v": "1.0", **payload}}]


def _write_ecommerce_model_dir(model_dir: Path, parquet_path: Path) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "00_meta.yaml").write_text(
        yaml.safe_dump(
            {
                "version": "0.3.0",
                "name": "ecommerce_analytics",
                "description": "Domain-agnostic e-commerce & inventory analytics model.",
                "nonportable_extensions": _mk_ext(
                    {
                        "dialect": "duckdb",
                        "playbook": [
                            "1. Compare period GMV and return_rate across dim_regions.country.",
                            "2. Drill down using dim_categories.department and explicit_paths when multi-hop paths exist.",
                        ],
                    }
                ),
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    (model_dir / "10_dims.yaml").write_text(
        yaml.safe_dump(
            {
                "datasets": [
                    {
                        "name": "dim_regions",
                        "source": "ecom.dim_regions",
                        "primary_key": ["region_id"],
                        "nonportable_extensions": _mk_ext({"kind": "dim", "tags": ["geo"]}),
                        "fields": [
                            {"name": "region_id", "datatype": "String"},
                            {"name": "country", "datatype": "String"},
                            {"name": "tier", "datatype": "String"},
                        ],
                    },
                    {
                        "name": "dim_customers",
                        "source": "ecom.dim_customers",
                        "primary_key": ["customer_id"],
                        "nonportable_extensions": _mk_ext({"kind": "dim"}),
                        "fields": [
                            {"name": "customer_id", "datatype": "String"},
                            {"name": "region_id", "datatype": "String"},
                            {"name": "segment", "datatype": "String"},
                        ],
                    },
                    {
                        "name": "dim_categories",
                        "source": "ecom.dim_categories",
                        "primary_key": ["category_id"],
                        "nonportable_extensions": _mk_ext({"kind": "dim"}),
                        "fields": [
                            {"name": "category_id", "datatype": "String"},
                            {"name": "department", "datatype": "String"},
                        ],
                    },
                    {
                        "name": "dim_products",
                        "source": "ecom.dim_products",
                        "primary_key": ["product_id"],
                        "nonportable_extensions": _mk_ext({"kind": "dim"}),
                        "fields": [
                            {"name": "product_id", "datatype": "String"},
                            {"name": "category_id", "datatype": "String"},
                            {"name": "sku_name", "datatype": "String"},
                        ],
                    },
                ],
                "relationships": [
                    {
                        "name": "customers_to_regions",
                        "from": "dim_customers",
                        "to": "dim_regions",
                        "from_columns": ["region_id"],
                        "to_columns": ["region_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "products_to_categories",
                        "from": "dim_products",
                        "to": "dim_categories",
                        "from_columns": ["category_id"],
                        "to_columns": ["category_id"],
                        "cardinality": "ManyToOne",
                    },
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    (model_dir / "20_facts.yaml").write_text(
        yaml.safe_dump(
            {
                "datasets": [
                    {
                        "name": "fct_orders",
                        "source": "ecom.fct_orders",
                        "primary_key": ["order_id"],
                        "nonportable_extensions": _mk_ext(
                            {
                                "kind": "fact",
                                "layer": "fct",
                                "domain": "commerce",
                                "tags": ["sales", "core"],
                                "default_time": "order_date",
                                "time_column_type": "date",
                                "min_grain": "day",
                                "time_policy": {"mode": "required", "max_range_days": 365},
                            }
                        ),
                        "fields": [
                            {"name": "order_id", "datatype": "String"},
                            {"name": "customer_id", "datatype": "String"},
                            {"name": "product_id", "datatype": "String"},
                            {"name": "ship_region_id", "datatype": "String"},
                            {"name": "order_date", "datatype": "Date", "dimension": {"is_time": True}},
                            {"name": "paid_at", "datatype": "Date"},
                            {"name": "status", "datatype": "String", "dimension": {"is_time": False}},
                            {"name": "gmv", "datatype": "Decimal"},
                            {"name": "returned_flag", "datatype": "Integer"},
                        ],
                    },
                    {
                        "name": "fct_returns",
                        "source": "ecom.fct_returns",
                        "primary_key": ["return_id"],
                        "nonportable_extensions": _mk_ext(
                            {
                                "kind": "fact",
                                "layer": "fct",
                                "domain": "commerce",
                                "default_time": "return_date",
                                "time_column_type": "date",
                                "min_grain": "day",
                                "time_policy": {"mode": "optional", "max_range_days": 730},
                            }
                        ),
                        "fields": [
                            {"name": "return_id", "datatype": "String"},
                            {"name": "customer_id", "datatype": "String"},
                            {"name": "product_id", "datatype": "String"},
                            {"name": "return_date", "datatype": "Date", "dimension": {"is_time": True}},
                            {"name": "refund_amount", "datatype": "Decimal"},
                        ],
                    },
                    {
                        "name": "fct_telemetry_events",
                        "source": "ecom.fct_telemetry_events",
                        "primary_key": ["event_id"],
                        "nonportable_extensions": _mk_ext(
                            {
                                "kind": "fact",
                                "layer": "stream",
                                "default_time": "event_ts",
                                "time_column_type": "timestamp",
                                "min_grain": "PT15M",
                                "time_policy": {"mode": "required", "max_range_days": 30},
                            }
                        ),
                        "fields": [
                            {"name": "event_id", "datatype": "String"},
                            {"name": "customer_id", "datatype": "String"},
                            {"name": "event_ts", "datatype": "DateTime", "dimension": {"is_time": True}},
                            {"name": "latency_ms", "datatype": "Decimal"},
                        ],
                    },
                    {
                        "name": "mart_monthly_arpu",
                        "source": "ecom.mart_monthly_arpu",
                        "primary_key": ["month_str", "country"],
                        "nonportable_extensions": _mk_ext(
                            {
                                "kind": "fact",
                                "layer": "mart",
                                "default_time": "month_str",
                                "partition_key": "month_str",
                                "partition_format": "%Y-%m",
                                "min_grain": "month",
                                "time_policy": {"mode": "required"},
                            }
                        ),
                        "fields": [
                            {"name": "month_str", "datatype": "String", "dimension": {"is_time": True}},
                            {"name": "country", "datatype": "String", "dimension": {"is_time": False}},
                            {"name": "arpu_usd", "datatype": "Decimal"},
                        ],
                    },
                    {
                        "name": "snap_inventory",
                        "source": str(parquet_path),
                        "primary_key": ["product_id"],
                        "nonportable_extensions": _mk_ext(
                            {
                                "kind": "fact",
                                "layer": "snapshot",
                                "tags": ["inventory"],
                                "time_policy": {"mode": "none"},
                            }
                        ),
                        "fields": [
                            {"name": "product_id", "datatype": "String"},
                            {"name": "warehouse_code", "datatype": "String", "dimension": {"is_time": False}},
                            {"name": "stock_units", "datatype": "Integer"},
                        ],
                    },
                ],
                "relationships": [
                    {
                        "name": "orders_to_customers",
                        "from": "fct_orders",
                        "to": "dim_customers",
                        "from_columns": ["customer_id"],
                        "to_columns": ["customer_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "orders_to_ship_region",
                        "from": "fct_orders",
                        "to": "dim_regions",
                        "from_columns": ["ship_region_id"],
                        "to_columns": ["region_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "orders_to_products",
                        "from": "fct_orders",
                        "to": "dim_products",
                        "from_columns": ["product_id"],
                        "to_columns": ["product_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "returns_to_customers",
                        "from": "fct_returns",
                        "to": "dim_customers",
                        "from_columns": ["customer_id"],
                        "to_columns": ["customer_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "returns_to_products",
                        "from": "fct_returns",
                        "to": "dim_products",
                        "from_columns": ["product_id"],
                        "to_columns": ["product_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "telemetry_to_customers",
                        "from": "fct_telemetry_events",
                        "to": "dim_customers",
                        "from_columns": ["customer_id"],
                        "to_columns": ["customer_id"],
                        "cardinality": "ManyToOne",
                    },
                    {
                        "name": "inventory_to_products",
                        "from": "snap_inventory",
                        "to": "dim_products",
                        "from_columns": ["product_id"],
                        "to_columns": ["product_id"],
                        "cardinality": "OneToOne",
                    },
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    (model_dir / "30_metrics.yaml").write_text(
        yaml.safe_dump(
            {
                "metrics": [
                    {
                        "name": "gross_gmv",
                        "description": "Total order GMV across all order statuses.",
                        "expression": {"sql": "SUM(gmv)"},
                        "datatype": "Decimal",
                        "ai_context": {"synonyms": ["GMV", "成交额"]},
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_orders",
                                "additivity": "additive",
                                "unit": "USD",
                                "tags": ["revenue"],
                            }
                        ),
                    },
                    {
                        "name": "paid_gmv",
                        "description": "GMV restricted to PAID orders via metric-level filter.",
                        "expression": {"sql": "SUM(gmv)"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_orders",
                                "additivity": "additive",
                                "unit": "USD",
                                "filters": [{"field": "status", "op": "=", "value": "PAID"}],
                                "tags": ["revenue"],
                            }
                        ),
                    },
                    {
                        "name": "order_cnt",
                        "description": "Total order count.",
                        "expression": {"sql": "COUNT(*)"},
                        "datatype": "Integer",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_orders",
                                "additivity": "additive",
                                "unit": "count",
                            }
                        ),
                    },
                    {
                        "name": "paid_order_cnt",
                        "description": "Count of PAID orders using COUNT(*) with metric-level filter.",
                        "expression": {"sql": "COUNT(*)"},
                        "datatype": "Integer",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_orders",
                                "additivity": "additive",
                                "unit": "count",
                                "filters": [
                                    {"field": "fct_orders.status", "op": "=", "value": "PAID"}
                                ],
                            }
                        ),
                    },
                    {
                        "name": "refund_amount",
                        "description": "Total refunded amount from returns fact.",
                        "expression": {"sql": "SUM(refund_amount)"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_returns",
                                "additivity": "additive",
                                "unit": "USD",
                                "tags": ["revenue"],
                            }
                        ),
                    },
                    {
                        "name": "refund_rate",
                        "description": "Cross-fact refund ratio against paid GMV.",
                        "expression": {"sql": "refund_amount / paid_gmv"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "requires": ["ratio_components"],
                                "metric_type": "derived",
                                "additivity": "non_additive",
                                "unit": "ratio",
                                "ratio_components": {
                                    "numerator": "refund_amount",
                                    "denominator": "paid_gmv",
                                },
                            }
                        ),
                    },
                    {
                        "name": "avg_order_value",
                        "description": "Average paid GMV per paid order.",
                        "expression": {"sql": "paid_gmv / paid_order_cnt"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "requires": ["ratio_components"],
                                "metric_type": "derived",
                                "additivity": "non_additive",
                                "unit": "USD",
                                "ratio_components": {
                                    "numerator": "paid_gmv",
                                    "denominator": "paid_order_cnt",
                                },
                            }
                        ),
                    },
                    {
                        "name": "telemetry_events",
                        "description": "Number of telemetry events.",
                        "expression": {"sql": "COUNT(*)"},
                        "datatype": "Integer",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_telemetry_events",
                                "additivity": "additive",
                                "unit": "count",
                            }
                        ),
                    },
                    {
                        "name": "max_latency_ms",
                        "description": "Peak telemetry latency in ms.",
                        "expression": {"sql": "MAX(latency_ms)"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "fct_telemetry_events",
                                "additivity": "non_additive",
                                "unit": "ms",
                            }
                        ),
                    },
                    {
                        "name": "monthly_arpu",
                        "description": "Pre-computed non-additive monthly ARPU by country.",
                        "expression": {"sql": "MAX(arpu_usd)"},
                        "datatype": "Decimal",
                        "nonportable_extensions": _mk_ext(
                            {
                                "requires": ["additivity"],
                                "metric_type": "base",
                                "root_dataset": "mart_monthly_arpu",
                                "additivity": "non_additive",
                                "unit": "USD",
                            }
                        ),
                    },
                    {
                        "name": "on_hand_units",
                        "description": "Current inventory units on hand (timeless Parquet snapshot).",
                        "expression": {"sql": "SUM(stock_units)"},
                        "datatype": "Integer",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": "snap_inventory",
                                "additivity": "additive",
                                "unit": "units",
                            }
                        ),
                    },
                ]
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


@pytest.fixture(scope="module")
def ecommerce_env(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("ecom")
    db_path = base / "commerce_dw.duckdb"
    parquet_path = base / "snap_inventory.parquet"
    model_dir = base / "ecom_model"

    inv_df = pd.DataFrame(
        [
            {"product_id": "P1", "warehouse_code": "WH_US", "stock_units": 50},
            {"product_id": "P2", "warehouse_code": "WH_US", "stock_units": 30},
            {"product_id": "P3", "warehouse_code": "WH_EU", "stock_units": 20},
        ]
    )
    inv_df.to_parquet(parquet_path, index=False)

    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE SCHEMA ecom")
        conn.execute(
            "CREATE TABLE ecom.dim_regions (region_id VARCHAR PRIMARY KEY, country VARCHAR, tier VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO ecom.dim_regions VALUES (?, ?, ?)",
            [
                ("R_US", "US", "T1"),
                ("R_DE", "DE", "T1"),
                ("R_JP", "JP", "T2"),
            ],
        )
        conn.execute(
            "CREATE TABLE ecom.dim_customers (customer_id VARCHAR PRIMARY KEY, region_id VARCHAR, segment VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO ecom.dim_customers VALUES (?, ?, ?)",
            [
                ("C1", "R_US", "Enterprise"),
                ("C2", "R_DE", "SMB"),
                ("C3", "R_JP", "Consumer"),
            ],
        )
        conn.execute(
            "CREATE TABLE ecom.dim_categories (category_id VARCHAR PRIMARY KEY, department VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO ecom.dim_categories VALUES (?, ?)",
            [("CAT_ELEC", "Electronics"), ("CAT_HOME", "Home")],
        )
        conn.execute(
            "CREATE TABLE ecom.dim_products (product_id VARCHAR PRIMARY KEY, category_id VARCHAR, sku_name VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO ecom.dim_products VALUES (?, ?, ?)",
            [
                ("P1", "CAT_ELEC", "Router"),
                ("P2", "CAT_ELEC", "Switch"),
                ("P3", "CAT_HOME", "Lamp"),
            ],
        )
        conn.execute(
            """
            CREATE TABLE ecom.fct_orders (
                order_id VARCHAR PRIMARY KEY,
                customer_id VARCHAR,
                product_id VARCHAR,
                ship_region_id VARCHAR,
                order_date DATE,
                paid_at DATE,
                status VARCHAR,
                gmv DOUBLE,
                returned_flag INTEGER
            )
            """
        )
        conn.executemany(
            "INSERT INTO ecom.fct_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # Note: C1 customer region is R_US, but shipped to R_DE to test explicit_paths!
                ("O1", "C1", "P1", "R_DE", date(2026, 1, 10), date(2026, 2, 2), "PAID", 200.0, 0),
                ("O2", "C1", "P2", "R_US", date(2026, 1, 20), date(2026, 1, 20), "PAID", 100.0, 0),
                ("O3", "C2", "P1", "R_DE", date(2026, 2, 15), date(2026, 2, 15), "PAID", 300.0, 1),
                ("O4", "C2", "P3", "R_DE", date(2026, 2, 20), date(2026, 2, 20), "CANCELLED", 500.0, 0),
                ("O5", "C3", "P3", "R_JP", date(2026, 4, 5), date(2026, 4, 5), "PAID", 50.0, 0),
            ],
        )
        conn.execute(
            """
            CREATE TABLE ecom.fct_returns (
                return_id VARCHAR PRIMARY KEY,
                customer_id VARCHAR,
                product_id VARCHAR,
                return_date DATE,
                refund_amount DOUBLE
            )
            """
        )
        conn.executemany(
            "INSERT INTO ecom.fct_returns VALUES (?, ?, ?, ?, ?)",
            [
                ("RET1", "C2", "P1", date(2026, 2, 25), 90.0),
                ("RET2", "C1", "P2", date(2026, 2, 26), 10.0),
            ],
        )
        conn.execute(
            """
            CREATE TABLE ecom.fct_telemetry_events (
                event_id VARCHAR PRIMARY KEY,
                customer_id VARCHAR,
                event_ts TIMESTAMP,
                latency_ms DOUBLE
            )
            """
        )
        conn.executemany(
            "INSERT INTO ecom.fct_telemetry_events VALUES (?, ?, ?, ?)",
            [
                ("E1", "C1", datetime(2026, 7, 1, 10, 5, 0), 120.0),
                ("E2", "C1", datetime(2026, 7, 1, 10, 14, 0), 180.0),
                ("E3", "C2", datetime(2026, 7, 1, 10, 22, 0), 240.0),
                ("E4", "C2", datetime(2026, 7, 1, 10, 35, 0), 300.0),
            ],
        )
        conn.execute(
            "CREATE TABLE ecom.mart_monthly_arpu (month_str VARCHAR, country VARCHAR, arpu_usd DOUBLE)"
        )
        conn.executemany(
            "INSERT INTO ecom.mart_monthly_arpu VALUES (?, ?, ?)",
            [("2026-01", "US", 150.0), ("2026-02", "DE", 220.0)],
        )
    finally:
        conn.close()

    _write_ecommerce_model_dir(model_dir, parquet_path)
    return model_dir, db_path, parquet_path


def test_multi_file_directory_loading_and_conflict_rejection(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, _, _ = ecommerce_env
    catalog = load_catalog(model_dir, strict_ossie=True)
    assert catalog.model_name == "ecommerce_analytics"
    assert catalog.version_hash.startswith("sha256:")
    assert len(catalog.playbook) == 2
    assert "dim_categories.department" in catalog.metric_reachable_dimensions["gross_gmv"]
    assert "dim_regions.country" in catalog.metric_reachable_dimensions["refund_rate"]

    # Mutating a file updates the deterministic version hash
    copied = tmp_path / "copied_model"
    copied.mkdir()
    for f in model_dir.glob("*.yaml"):
        (copied / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    hash_before = load_catalog(copied).version_hash
    (copied / "30_metrics.yaml").write_text(
        (copied / "30_metrics.yaml").read_text(encoding="utf-8") + "\n# comment\n",
        encoding="utf-8",
    )
    assert load_catalog(copied).version_hash != hash_before

    # Conflicting model name across split YAML files is rejected
    (copied / "99_bad.yaml").write_text("name: other_model\n", encoding="utf-8")
    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog(copied)
    assert exc_info.value.code == "CONFLICTING_MODEL_METADATA"


def test_snowflake_multi_hop_cycle_rejection_and_explicit_paths(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, db_path, _ = ecommerce_env
    catalog = load_catalog(model_dir)
    engine = AnalysisEngine(
        catalog, DuckDBExecutor(db_path), SessionStore(tmp_path / "sessions")
    )

    # 2-hop join: fct_orders -> dim_products -> dim_categories
    cat_res = engine.query_metrics(
        metrics=["paid_gmv", "paid_order_cnt"],
        dimensions=["dim_categories.department"],
        start_date="2026-01-01",
        end_date="2026-05-01",
    )
    assert cat_res["ok"] is True
    by_dept = {r["dim_categories.department"]: r for r in cat_res["rows"]}
    assert by_dept["Electronics"]["paid_gmv"] == pytest.approx(600.0)
    assert by_dept["Electronics"]["paid_order_cnt"] == 3
    assert by_dept["Home"]["paid_gmv"] == pytest.approx(50.0)  # CANCELLED O4 excluded

    # Ambiguous path to dim_regions from fct_orders:
    # 1) orders_to_customers -> customers_to_regions (2-hop)
    # 2) orders_to_ship_region (1-hop)
    amb_res = engine.query_metrics(
        metrics=["paid_gmv"],
        dimensions=["dim_regions.country"],
        start_date="2026-01-01",
        end_date="2026-05-01",
    )
    assert amb_res["ok"] is False
    assert amb_res["code"] == "AMBIGUOUS_JOIN_PATH"
    assert "orders_to_customers -> customers_to_regions" in amb_res["candidates"]
    assert "orders_to_ship_region" in amb_res["candidates"]

    # Explicit path via customer home region vs ship region yields different country totals
    cust_geo = engine.query_metrics(
        metrics=["paid_gmv"],
        dimensions=["dim_regions.country"],
        start_date="2026-01-01",
        end_date="2026-02-01",
        explicit_paths={"dim_regions": ["orders_to_customers", "customers_to_regions"]},
    )
    assert cust_geo["ok"] is True
    assert {r["dim_regions.country"]: r["paid_gmv"] for r in cust_geo["rows"]} == {"US": 300.0}

    ship_geo = engine.query_metrics(
        metrics=["paid_gmv"],
        dimensions=["dim_regions.country"],
        start_date="2026-01-01",
        end_date="2026-02-01",
        explicit_paths={"dim_regions": ["orders_to_ship_region"]},
    )
    assert ship_geo["ok"] is True
    assert {r["dim_regions.country"]: r["paid_gmv"] for r in ship_geo["rows"]} == {
        "DE": 200.0,
        "US": 100.0,
    }

    # explicit_paths passed through to compare_periods and breakdown_contribution
    cmp_res = engine.compare_periods(
        metrics=["paid_gmv"],
        dimensions=["dim_regions.country"],
        current_start="2026-02-01",
        current_end="2026-03-01",
        baseline_start="2026-01-01",
        baseline_end="2026-02-01",
        explicit_paths={"dim_regions": ["orders_to_ship_region"]},
    )
    assert cmp_res["ok"] is True

    bd_res = engine.breakdown_contribution(
        metric="paid_gmv",
        current_start="2026-02-01",
        current_end="2026-03-01",
        baseline_start="2026-01-01",
        baseline_end="2026-02-01",
        by_dimension="dim_regions.country",
        explicit_paths={"dim_regions": ["orders_to_ship_region"]},
    )
    assert bd_res["ok"] is True
    assert bd_res["reconciliation_error"] < 1e-9

    # Cycle in dim -> dim must be statically rejected
    bad_dir = tmp_path / "cyclic_dims"
    bad_dir.mkdir()
    for f in model_dir.glob("*.yaml"):
        (bad_dir / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    dims_data = yaml.safe_load((bad_dir / "10_dims.yaml").read_text(encoding="utf-8"))
    dims_data["relationships"].append(
        {
            "name": "regions_to_customers_cycle",
            "from": "dim_regions",
            "to": "dim_customers",
            "from_columns": ["region_id"],
            "to_columns": ["customer_id"],
            "cardinality": "ManyToOne",
        }
    )
    (bad_dir / "10_dims.yaml").write_text(
        yaml.safe_dump(dims_data, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(SemanticValidationError) as exc_cycle:
        load_catalog(bad_dir, strict_ossie=True)
    assert exc_cycle.value.code == "DIMENSION_RELATIONSHIP_CYCLE"


def test_generic_time_grains_intervals_and_time_policies(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, db_path, _ = ecommerce_env
    catalog = load_catalog(model_dir)
    engine = AnalysisEngine(
        catalog, DuckDBExecutor(db_path), SessionStore(tmp_path / "sessions")
    )

    # min_grain='day' automatically allows week, quarter, year (and rejects hour)
    q_quarter = engine.query_metrics(
        metrics=["paid_gmv"],
        start_date="2026-01-01",
        end_date="2026-05-01",
        time_grain="quarter",
    )
    assert q_quarter["ok"] is True
    assert [(r["time_bucket"], r["paid_gmv"]) for r in q_quarter["rows"]] == [
        ("2026-01-01", 600.0),
        ("2026-04-01", 50.0),
    ]

    q_week = engine.query_metrics(
        metrics=["paid_gmv"],
        start_date="2026-01-01",
        end_date="2026-02-01",
        time_grain="week",
    )
    assert q_week["ok"] is True
    assert len(q_week["rows"]) == 2

    q_bad_hour = engine.query_metrics(
        metrics=["paid_gmv"],
        start_date="2026-01-01",
        end_date="2026-02-01",
        time_grain="hour",
    )
    assert q_bad_hour["ok"] is False
    assert q_bad_hour["code"] == "UNSUPPORTED_TIME_GRAIN"
    assert "telemetry_events" in q_bad_hour["candidates"]

    # Generic ISO-8601 PT15M & PT30M on timestamp table without engine hardcoding
    q_pt15m = engine.query_metrics(
        metrics=["telemetry_events"],
        start_date="2026-07-01T10:00:00",
        end_date="2026-07-01T11:00:00",
        time_grain="PT15M",
    )
    assert q_pt15m["ok"] is True
    assert [(r["time_bucket"], r["telemetry_events"]) for r in q_pt15m["rows"]] == [
        ("2026-07-01 10:00:00", 2),
        ("2026-07-01 10:15:00", 1),
        ("2026-07-01 10:30:00", 1),
    ]

    q_pt30m = engine.query_metrics(
        metrics=["telemetry_events"],
        start_date="2026-07-01T10:00:00",
        end_date="2026-07-01T11:00:00",
        time_grain="PT30M",
    )
    assert q_pt30m["ok"] is True
    assert [(r["time_bucket"], r["telemetry_events"]) for r in q_pt30m["rows"]] == [
        ("2026-07-01 10:00:00", 3),
        ("2026-07-01 10:30:00", 1),
    ]

    # Non-multiple PT10M rejected on PT15M dataset
    q_pt10m = engine.query_metrics(
        metrics=["telemetry_events"],
        start_date="2026-07-01T10:00:00",
        end_date="2026-07-01T11:00:00",
        time_grain="PT10M",
    )
    assert q_pt10m["ok"] is False
    assert q_pt10m["code"] == "UNSUPPORTED_TIME_GRAIN"

    # Role-playing time_dimension override: paid_at vs order_date shifts O1 ($200) from Jan to Feb!
    by_paid_at = engine.query_metrics(
        metrics=["paid_gmv"],
        start_date="2026-02-01",
        end_date="2026-03-01",
        time_dimension="fct_orders.paid_at",
    )
    assert by_paid_at["ok"] is True
    assert by_paid_at["rows"][0]["paid_gmv"] == pytest.approx(500.0)

    # time_policy: required vs optional vs none
    missing_req = engine.query_metrics(metrics=["paid_gmv"])
    assert missing_req["ok"] is False
    assert missing_req["code"] == "TIME_RANGE_REQUIRED"

    opt_ok = engine.query_metrics(metrics=["refund_amount"])
    assert opt_ok["ok"] is True
    assert opt_ok["rows"][0]["refund_amount"] == pytest.approx(100.0)

    timeless_bad_range = engine.query_metrics(
        metrics=["on_hand_units"],
        start_date="2026-01-01",
        end_date="2026-02-01",
    )
    assert timeless_bad_range["ok"] is False
    assert timeless_bad_range["code"] == "TIME_RANGE_NOT_SUPPORTED"


def test_order_by_having_and_metric_filters(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, db_path, _ = ecommerce_env
    catalog = load_catalog(model_dir)
    engine = AnalysisEngine(
        catalog, DuckDBExecutor(db_path), SessionStore(tmp_path / "sessions")
    )

    # Top-N order_by desc + limit + having on cross-fact derived metric
    top_res = engine.query_metrics(
        metrics=["paid_gmv", "refund_amount", "refund_rate"],
        dimensions=["dim_products.sku_name"],
        start_date="2026-01-01",
        end_date="2026-05-01",
        having=[{"metric": "paid_gmv", "op": ">=", "value": 100}],
        order_by=[{"field": "refund_rate", "direction": "desc"}],
        limit=1,
    )
    assert top_res["ok"] is True
    assert top_res["row_count"] == 1
    assert top_res["rows"][0]["dim_products.sku_name"] == "Router"
    assert top_res["rows"][0]["refund_rate"] == pytest.approx(90.0 / 500.0)

    # Invalid HAVING metric not in requested metrics
    bad_having = engine.query_metrics(
        metrics=["paid_gmv"],
        dimensions=["dim_products.sku_name"],
        start_date="2026-01-01",
        end_date="2026-05-01",
        having=[{"metric": "refund_amount", "op": ">", "value": 0}],
    )
    assert bad_having["ok"] is False
    assert bad_having["code"] == "HAVING_METRIC_NOT_REQUESTED"

    # Invalid order_by field
    bad_order = engine.query_metrics(
        metrics=["paid_gmv"],
        dimensions=["dim_products.sku_name"],
        start_date="2026-01-01",
        end_date="2026-05-01",
        order_by=[{"field": "nonexistent_col", "direction": "desc"}],
    )
    assert bad_order["ok"] is False
    assert bad_order["code"] == "INVALID_ORDER_BY_FIELD"


def test_direct_parquet_query_in_memory_and_domain_agnostic_hints(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, _, _ = ecommerce_env
    catalog = load_catalog(model_dir)

    # In-memory DuckDB executor reading directly from Parquet without any .duckdb file!
    parquet_engine = AnalysisEngine(
        catalog, DuckDBExecutor(None), SessionStore(tmp_path / "pq_sessions")
    )
    inv_res = parquet_engine.query_metrics(
        metrics=["on_hand_units"],
        dimensions=["snap_inventory.warehouse_code"],
        order_by=[{"field": "on_hand_units", "direction": "desc"}],
    )
    assert inv_res["ok"] is True
    assert [(r["snap_inventory.warehouse_code"], r["on_hand_units"]) for r in inv_res["rows"]] == [
        ("WH_US", 80),
        ("WH_EU", 20),
    ]

    # Trigger dynamic error hints and verify suggestions come only from the loaded catalog
    rollup_err = parquet_engine.query_metrics(
        metrics=["monthly_arpu"],
        start_date="2026-01-01",
        end_date="2026-03-01",
        time_grain="month",
    )
    assert rollup_err["ok"] is False
    assert rollup_err["code"] == "NON_ADDITIVE_ROLLUP_FORBIDDEN"
    assert "paid_gmv" in rollup_err["candidates"] or "gross_gmv" in rollup_err["candidates"]
    assert set(rollup_err["candidates"]).issubset(set(catalog.metrics.keys()))

    bd_err = parquet_engine.breakdown_contribution(
        metric="monthly_arpu",
        current_start="2026-02-01",
        current_end="2026-03-01",
        baseline_start="2026-01-01",
        baseline_end="2026-02-01",
        by_dimension="mart_monthly_arpu.country",
    )
    assert bd_err["ok"] is False
    assert bd_err["code"] == "BREAKDOWN_NOT_SUPPORTED"
    assert "paid_gmv" in bd_err["candidates"]
    assert set(bd_err["candidates"]).issubset(set(catalog.metrics.keys()))


def test_custom_query_executor_protocol_and_explain_query(
    ecommerce_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    model_dir, _, _ = ecommerce_env
    catalog = load_catalog(model_dir)

    class MockExecutor:
        def __init__(self) -> None:
            self.seen_sql: list[str] = []

        @property
        def dialect(self) -> str:
            return "duckdb"

        def execute(
            self, sql: str, expected_columns: Sequence[str] | None = None
        ) -> pd.DataFrame:
            self.seen_sql.append(sql)
            return pd.DataFrame(
                [
                    {
                        "snap_inventory.warehouse_code": "WH_MOCK",
                        "on_hand_units": 999,
                    }
                ]
            )

    mock_exec = MockExecutor()
    assert isinstance(mock_exec, QueryExecutor)
    engine = AnalysisEngine(catalog, mock_exec, SessionStore(tmp_path / "mock_sessions"))

    explain = engine.explain_query(
        metrics=["paid_gmv"],
        dimensions=["dim_categories.department"],
        start_date="2026-01-01",
        end_date="2026-03-01",
    )
    assert explain["ok"] is True
    assert not mock_exec.seen_sql  # dry-run did not call executor
    assert len(explain["subqueries"][0]["join_paths"]) == 2

    res = engine.query_metrics(
        metrics=["on_hand_units"],
        dimensions=["snap_inventory.warehouse_code"],
    )
    assert res["ok"] is True
    assert len(mock_exec.seen_sql) == 1
    assert res["rows"][0]["on_hand_units"] == 999
