"""Comprehensive tests for Apache Ossie v0.3.0 superset compliance, inference, gates, and exports."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
import yaml

import metrickite
from metrickite import (
    AnalysisEngine,
    DuckDBExecutor,
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
    SemanticEngineError,
    SemanticValidationError,
    SessionStore,
    load_catalog,
    load_catalog_from_yaml,
    validate_ossie_schema,
)
from metrickite.mcp_server.server import create_mcp_server as mk_create_mcp


ROOT_DIR = Path(__file__).resolve().parent.parent


def test_models_pass_strict_ossie_json_schema(
    model_yaml_path: Path, pure_ossie_yaml_path: Path
) -> None:
    for path in (model_yaml_path, pure_ossie_yaml_path):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        validate_ossie_schema(raw)

    commerce_cat = load_catalog(model_yaml_path, strict_ossie=True)
    assert commerce_cat.metrics["ads_monthly_fulfillment_rate"].enforce_pk_grain is True
    assert commerce_cat.metrics["ads_monthly_fulfillment_rate"].required_capabilities == ("additivity",)
    assert commerce_cat.metrics["fulfillment_rate"].required_capabilities == ("ratio_components",)

    pure_cat = load_catalog(pure_ossie_yaml_path, strict_ossie=True)
    assert pure_cat.model_name == "pure_ossie_retail"
    assert pure_cat.datasets["dim_customers"].kind == "dim"
    assert pure_cat.datasets["dim_products"].kind == "dim"
    assert pure_cat.datasets["dim_products"].unique_keys == (("product_id",),)
    assert pure_cat.datasets["fct_orders"].kind == "fact"
    assert pure_cat.datasets["fct_orders"].default_time == "order_date"
    assert pure_cat.datasets["fct_orders"].time_policy_mode == "optional"
    assert pure_cat.datasets["fct_orders"].min_grain == "day"
    assert pure_cat.fields["fct_orders.status"].is_dimension is True
    assert pure_cat.fields["fct_orders.order_date"].is_dimension is False
    assert pure_cat.relationships["orders_to_products"].cardinality == "many_to_one"
    assert pure_cat.metrics["total_revenue"].additivity == "additive"
    assert pure_cat.metrics["total_revenue"].root_dataset == "fct_orders"
    assert pure_cat.metrics["unique_customers"].additivity == "non_additive"
    assert pure_cat.metrics["unique_customers"].enforce_pk_grain is False


def test_pure_zero_extension_ossie_e2e_query(
    pure_ossie_yaml_path: Path, tmp_path: Path
) -> None:
    catalog = load_catalog(pure_ossie_yaml_path, strict_ossie=True)

    db_path = tmp_path / "retail_dw.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE SCHEMA retail")
        conn.execute(
            "CREATE TABLE retail.dim_customers (customer_id VARCHAR, segment VARCHAR, country VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO retail.dim_customers VALUES (?, ?, ?)",
            [
                ("C1", "VIP", "US"),
                ("C2", "SMB", "US"),
                ("C3", "VIP", "DE"),
            ],
        )
        conn.execute(
            "CREATE TABLE retail.dim_products (product_id VARCHAR, category VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO retail.dim_products VALUES (?, ?)",
            [("P1", "Electronics"), ("P2", "Home")],
        )
        # Note physical columns: total_price, gross_price, discount (mapped via Ossie field expressions!)
        conn.execute(
            """
            CREATE TABLE retail.fct_orders (
                order_id VARCHAR,
                customer_id VARCHAR,
                product_id VARCHAR,
                order_date DATE,
                status VARCHAR,
                total_price DOUBLE,
                gross_price DOUBLE,
                discount DOUBLE
            )
            """
        )
        conn.executemany(
            "INSERT INTO retail.fct_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("O1", "C1", "P1", date(2026, 3, 1), "PAID", 100.0, 110.0, 10.0),
                ("O2", "C1", "P2", date(2026, 3, 15), "PAID", 200.0, 220.0, 20.0),
                ("O3", "C2", "P1", date(2026, 4, 2), "PAID", 150.0, 160.0, 10.0),
                ("O4", "C3", "P2", date(2026, 4, 10), "PENDING", 300.0, 350.0, 50.0),
            ],
        )
    finally:
        conn.close()

    engine = AnalysisEngine(
        catalog, DuckDBExecutor(db_path), SessionStore(tmp_path / "sessions")
    )

    # Atomic COUNT(DISTINCT) + logical-to-physical field mapping + computed field net_amount
    # runs across multiple days with time_grain='total' and optional omitted time_range
    res_all = engine.query_metrics(
        metrics=["total_revenue", "net_revenue", "unique_customers", "avg_revenue_per_customer"],
        dimensions=["dim_customers.country", "fct_orders.status"],
        order_by=[{"field": "total_revenue", "direction": "desc"}],
    )
    assert res_all["ok"] is True
    assert "base.total_price" in res_all["compiled_sql"]
    assert "base.gross_price - base.discount" in res_all["compiled_sql"]

    by_key = {
        (r["dim_customers.country"], r["fct_orders.status"]): r for r in res_all["rows"]
    }
    us_paid = by_key[("US", "PAID")]
    assert us_paid["total_revenue"] == pytest.approx(450.0)
    assert us_paid["net_revenue"] == pytest.approx(450.0)
    assert us_paid["unique_customers"] == 2  # C1 + C2 deduplicated across 3 orders
    assert us_paid["avg_revenue_per_customer"] == pytest.approx(225.0)

    # Also check monthly grain & unique_keys join to dim_products
    res_month = engine.query_metrics(
        metrics=["total_revenue", "unique_customers"],
        dimensions=["dim_products.category"],
        start_date="2026-03-01",
        end_date="2026-05-01",
        time_grain="month",
    )
    assert res_month["ok"] is True
    assert len(res_month["rows"]) == 4

    # Atomic COUNT(DISTINCT) can be queried across grains, while breakdown_contribution excludes non-additive without ratio_components
    bd_distinct = engine.breakdown_contribution(
        metric="unique_customers",
        current_start="2026-04-01",
        current_end="2026-05-01",
        baseline_start="2026-03-01",
        baseline_end="2026-04-01",
        by_dimension="dim_customers.country",
    )
    assert bd_distinct["ok"] is False
    assert bd_distinct["code"] == "BREAKDOWN_NOT_SUPPORTED"


def test_multi_dialect_expression_and_sql_precedence() -> None:
    # 1. Portable `sql` takes precedence over `nonportable_dialects` (Ossie PR #817)
    precedence_yaml = """
version: "0.3.0"
name: dialect_precedence
datasets:
  - name: fct_sales
    source: main.fct_sales
    fields:
      - name: amt
        expression:
          sql: amt_col
          nonportable_dialects:
            - dialect: DUCKDB
              expression: wrong_duckdb_col
        datatype: Decimal
metrics:
  - name: rev
    expression:
      sql: SUM(amt)
      nonportable_dialects:
        - dialect: DUCKDB
          expression: COUNT(*)
    datatype: Decimal
"""
    cat = load_catalog_from_yaml(precedence_yaml, strict_ossie=True)
    assert cat.fields["fct_sales.amt"].expression == "amt_col"
    assert cat.metrics["rev"].expression_raw == "SUM(amt)"

    # 2. Fallback order: DUCKDB -> OSSIE_SQL_2026 -> ANSI_SQL
    fallback_yaml = """
version: "0.3.0"
name: dialect_fallback
datasets:
  - name: fct_sales
    source: main.fct_sales
    fields:
      - name: amt
        expression:
          nonportable_dialects:
            - dialect: SNOWFLAKE
              expression: sf_amt
            - dialect: ANSI_SQL
              expression: ansi_amt
            - dialect: DUCKDB
              expression: duck_amt
        datatype: Decimal
      - name: qty
        expression:
          nonportable_dialects:
            - dialect: SNOWFLAKE
              expression: sf_qty
            - dialect: ANSI_SQL
              expression: ansi_qty
        datatype: Integer
metrics:
  - name: rev
    expression:
      nonportable_dialects:
        - dialect: OSSIE_SQL_2026
          expression: SUM(fct_sales.amt)
    datatype: Decimal
"""
    cat_fb = load_catalog_from_yaml(fallback_yaml, strict_ossie=True)
    assert cat_fb.fields["fct_sales.amt"].expression == "duck_amt"
    assert cat_fb.fields["fct_sales.qty"].expression == "ansi_qty"
    assert cat_fb.metrics["rev"].expression_raw == "SUM(fct_sales.amt)"

    # 3. Unsupported dialect only -> EXPRESSION_DIALECT_UNSUPPORTED
    bad_dialect_yaml = """
version: "0.3.0"
name: bad_dialect
datasets:
  - name: fct_sales
    source: main.fct_sales
    fields:
      - name: amt
        datatype: Decimal
metrics:
  - name: rev
    expression:
      nonportable_dialects:
        - dialect: SNOWFLAKE
          expression: SUM(amt)
    datatype: Decimal
"""
    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(bad_dialect_yaml, strict_ossie=True)
    assert exc_info.value.code == "EXPRESSION_DIALECT_UNSUPPORTED"


def _minimal_ossie_dict() -> dict:
    return {
        "version": "0.3.0",
        "name": "ext_gate_test",
        "datasets": [
            {
                "name": "fct_orders",
                "source": "main.fct_orders",
                "fields": [{"name": "amt", "datatype": "Decimal"}],
            }
        ],
        "metrics": [
            {
                "name": "total_amt",
                "expression": {"sql": "SUM(amt)"},
                "datatype": "Decimal",
            }
        ],
    }


def test_extension_version_gate_and_requires_contract() -> None:
    # 1. Valid v: "1.0"
    ok_doc = _minimal_ossie_dict()
    ok_doc["metrics"][0]["nonportable_extensions"] = [
        {"vendor_name": "METRICKITE", "data": {"v": "1.0", "requires": ["additivity"], "additivity": "additive"}}
    ]
    cat = load_catalog_from_yaml(yaml.safe_dump(ok_doc), strict_ossie=True)
    assert cat.metrics["total_amt"].declared_ext_version == "1.0"

    # 2. Unsupported future version -> UNSUPPORTED_EXTENSION_VERSION
    for bad_ver in ("1.99", "2.0"):
        doc = _minimal_ossie_dict()
        doc["metrics"][0]["nonportable_extensions"] = [
            {"vendor_name": "METRICKITE", "data": {"v": bad_ver}}
        ]
        with pytest.raises(SemanticValidationError) as exc_ver:
            load_catalog_from_yaml(yaml.safe_dump(doc), strict_ossie=True)
        assert exc_ver.value.code == "UNSUPPORTED_EXTENSION_VERSION"

    # 3. Malformed or non-string v -> INVALID_EXTENSION_VERSION
    for invalid_ver in ("bad", 1.0):
        doc = _minimal_ossie_dict()
        doc["metrics"][0]["nonportable_extensions"] = [
            {"vendor_name": "METRICKITE", "data": {"v": invalid_ver}}
        ]
        with pytest.raises(SemanticValidationError) as exc_inv:
            load_catalog_from_yaml(yaml.safe_dump(doc), strict_ossie=True)
        assert exc_inv.value.code == "INVALID_EXTENSION_VERSION"

    # 4. Unsupported required capability -> REQUIRED_EXTENSION_UNSUPPORTED
    req_doc = _minimal_ossie_dict()
    req_doc["metrics"][0]["nonportable_extensions"] = [
        {"vendor_name": "METRICKITE", "data": {"v": "1.0", "requires": ["window_metrics"]}}
    ]
    with pytest.raises(SemanticValidationError) as exc_req:
        load_catalog_from_yaml(yaml.safe_dump(req_doc), strict_ossie=True)
    assert exc_req.value.code == "REQUIRED_EXTENSION_UNSUPPORTED"

    # 5. Duplicate METRICKITE entries on same object -> DUPLICATE_VENDOR_EXTENSION
    dup_doc = _minimal_ossie_dict()
    dup_doc["metrics"][0]["nonportable_extensions"] = [
        {"vendor_name": "METRICKITE", "data": {"v": "1.0"}},
        {"vendor_name": "metrickite", "data": {"v": "1.0"}},
    ]
    with pytest.raises(SemanticValidationError) as exc_dup:
        load_catalog_from_yaml(yaml.safe_dump(dup_doc), strict_ossie=True)
    assert exc_dup.value.code == "DUPLICATE_VENDOR_EXTENSION"

    # 6. Unquoted YAML date or NaN inside data -> OSSIE_SCHEMA_VALIDATION_FAILED
    bad_yaml_date = """
version: "0.3.0"
name: bad_json_safe
datasets:
  - name: fct_orders
    source: main.fct_orders
    fields:
      - name: amt
        datatype: Decimal
metrics:
  - name: total_amt
    expression:
      sql: SUM(amt)
    nonportable_extensions:
      - vendor_name: DATUS
        data:
          effective_date: 2026-01-01
"""
    with pytest.raises(SemanticValidationError) as exc_date:
        load_catalog_from_yaml(bad_yaml_date, strict_ossie=True)
    assert exc_date.value.code == "OSSIE_SCHEMA_VALIDATION_FAILED"

    bad_yaml_nan = bad_yaml_date.replace("effective_date: 2026-01-01", "threshold: .nan")
    with pytest.raises(SemanticValidationError) as exc_nan:
        load_catalog_from_yaml(bad_yaml_nan, strict_ossie=True)
    assert exc_nan.value.code == "OSSIE_SCHEMA_VALIDATION_FAILED"


def test_foreign_vendor_extensions_preserved_opaquely() -> None:
    doc = {
        "version": "0.3.0",
        "name": "multi_vendor_model",
        "nonportable_extensions": [
            {"vendor_name": "SNOWFLAKE", "data": {"warehouse": "ANALYTICS_WH"}},
            {"vendor_name": "METRICKITE", "data": {"v": "1.0", "dialect": "duckdb"}},
        ],
        "datasets": [
            {
                "name": "dim_users",
                "source": "main.dim_users",
                "primary_key": ["user_id"],
                "nonportable_extensions": [{"vendor_name": "DBT", "data": {"materialized": "table"}}],
                "fields": [
                    {
                        "name": "user_id",
                        "datatype": "String",
                        "nonportable_extensions": [{"vendor_name": "DATUS", "data": {"v": "1.10"}}],
                    }
                ],
            },
            {
                "name": "fct_orders",
                "source": "main.fct_orders",
                "fields": [
                    {"name": "user_id", "datatype": "String"},
                    {"name": "amount", "datatype": "Decimal"},
                ],
            },
        ],
        "relationships": [
            {
                "name": "orders_to_users",
                "from": "fct_orders",
                "to": "dim_users",
                "from_columns": ["user_id"],
                "to_columns": ["user_id"],
                "nonportable_extensions": [{"vendor_name": "DBT", "data": {"join_hint": "hash"}}],
            }
        ],
        "metrics": [
            {
                "name": "total_amount",
                "expression": {"sql": "SUM(amount)"},
                "nonportable_extensions": [
                    {"vendor_name": "DATUS", "data": {"v": "1.11", "lod": {"expr": "fixed(amount, user_id)"}}},
                ],
            }
        ],
    }

    catalog = load_catalog_from_yaml(yaml.safe_dump(doc), strict_ossie=True)
    assert len(catalog.foreign_extensions) == 1
    assert catalog.foreign_extensions[0].vendor_name == "SNOWFLAKE"
    assert catalog.datasets["dim_users"].foreign_extensions[0].vendor_name == "DBT"
    assert catalog.fields["dim_users.user_id"].foreign_extensions[0].vendor_name == "DATUS"
    assert catalog.relationships["orders_to_users"].foreign_extensions[0].vendor_name == "DBT"
    assert catalog.metrics["total_amount"].foreign_extensions[0].vendor_name == "DATUS"


def test_ossie_v02_wrapper_and_legacy_compact_compat() -> None:
    v02_yaml = """
version: "0.2.0"
semantic_model:
  - name: legacy_v02
    datasets:
      - name: fct_orders
        source: main.fct_orders
        fields:
          - name: amount
            expression:
              dialects:
                - dialect: ANSI_SQL
                  expression: total_price
            datatype: Decimal
        metrics:
          - name: total_revenue
            expression:
              dialects:
                - dialect: ANSI_SQL
                  expression: SUM(amount)
            datatype: Decimal
    custom_extensions:
      - vendor_name: DBT
        data:
          project: demo
"""
    cat_v02 = load_catalog_from_yaml(v02_yaml, strict_ossie=False)
    assert cat_v02.model_name == "legacy_v02"
    assert cat_v02.fields["fct_orders.amount"].expression == "total_price"
    assert cat_v02.foreign_extensions[0].vendor_name == "DBT"

    with pytest.raises(SemanticValidationError) as exc_v02:
        load_catalog_from_yaml(v02_yaml, strict_ossie=True)
    assert exc_v02.value.code == "OSSIE_SCHEMA_VALIDATION_FAILED"

    legacy_compact_yaml = """
version: "1.0"
name: legacy_compact
custom_extensions:
  dialect: duckdb
datasets:
  - name: fct_orders
    source: main.fct_orders
    custom_extensions:
      kind: fact
      time_policy:
        mode: none
    fields:
      - name: amount
        expression: total_price
        data_type: number
metrics:
  - name: total_revenue
    expression: SUM(amount)
    custom_extensions:
      metric_type: base
      root_dataset: fct_orders
      additivity: additive
"""
    cat_compact = load_catalog_from_yaml(legacy_compact_yaml, strict_ossie=False)
    assert cat_compact.metrics["total_revenue"].additivity == "additive"

    with pytest.raises(SemanticValidationError) as exc_compact:
        load_catalog_from_yaml(legacy_compact_yaml, strict_ossie=True)
    assert exc_compact.value.code == "OSSIE_SCHEMA_VALIDATION_FAILED"


def test_ai_context_and_capabilities_and_validate_model(
    pure_ossie_yaml_path: Path, tmp_path: Path
) -> None:
    catalog = load_catalog(pure_ossie_yaml_path, strict_ossie=True)
    engine = AnalysisEngine(
        catalog, DuckDBExecutor(None), SessionStore(tmp_path / "sessions")
    )

    caps = engine.get_capabilities()
    assert caps["ok"] is True
    assert caps["engine"] == "metrickite"
    assert caps["cn_name"] == "溯鸢"
    assert caps["vision"] == "让 AI Agent 理解业务指标，探索数据变化，追溯分析结论"
    assert caps["ossie_spec_version"] == OSSIE_SPEC_VERSION
    assert caps["vendor_name"] == METRICKITE_VENDOR_NAME
    assert caps["extension_version"] == METRICKITE_EXT_VERSION
    assert "additivity" in caps["supported_extension_keys"]

    # Search hits words inside ai_context.examples ("active buyers" / "country")
    search_res = engine.search_metrics("country")
    assert search_res["ok"] is True
    assert search_res["ai_context"]["instructions"]
    assert any(m["name"] == "total_revenue" for m in search_res["metrics"])

    desc = engine.describe_metric("total_revenue")
    assert desc["ok"] is True
    assert desc["datatype"] == "Decimal"
    assert desc["ai_context"]["examples"] == ["Show total revenue by country"]

    # validate_model checks
    raw_pure = pure_ossie_yaml_path.read_text(encoding="utf-8")
    v_ok = engine.validate_model(raw_pure, strict_ossie=True)
    assert v_ok["ok"] is True
    assert v_ok["ossie_valid"] is True
    assert v_ok["metric_count"] == 4

    v_bad = engine.validate_model("version: '0.3.0'\nname: x\ndatasets: []\n", strict_ossie=True)
    assert v_bad["ok"] is False
    assert v_bad["code"] == "OSSIE_SCHEMA_VALIDATION_FAILED"


def test_metrickite_public_exports(
    model_yaml_path: Path, warehouse_db: Path, tmp_path: Path
) -> None:
    assert metrickite.__version__ == "0.3.0"
    assert metrickite.AnalysisEngine is AnalysisEngine
    assert metrickite.load_catalog is load_catalog
    assert metrickite.load_catalog_from_yaml is load_catalog_from_yaml
    assert metrickite.validate_ossie_schema is validate_ossie_schema
    assert metrickite.SemanticEngineError is SemanticEngineError

    mcp = mk_create_mcp(
        model_path=model_yaml_path,
        db_path=warehouse_db,
        sessions_dir=tmp_path / "sessions",
    )
    assert mcp is not None
