"""Metric proposals, safe scaffolds and reconciliation on isolated sources."""

import json

import duckdb
import pytest
import yaml

from metrickite import (
    AnalysisEngine,
    DuckDBExecutor,
    SessionStore,
    cli,
    load_catalog_from_yaml,
    profile_datasource,
    scaffold_ossie_model,
    scaffold_ossie_yaml,
)
from metrickite.modeling.fields import annotate_fields


def _profile(tmp_path, sql):
    db = tmp_path / "source.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute(sql)
    return profile_datasource(db)


def test_roles_evidence_and_repeated_profiling(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE fact_repairs (
            job_no INTEGER PRIMARY KEY, x_part_sk INTEGER, service_year INTEGER,
            bill_date DATE, class_code INTEGER, memo VARCHAR, score DOUBLE,
            itemQty INTEGER, billed_amount DECIMAL(10,2), list_price DECIMAL(10,2),
            labor_cost DOUBLE, hourly_rate DOUBLE, discount_pct DOUBLE,
            qty_on_hand INTEGER, opening_balance DOUBLE, running_sales DOUBLE,
            avg_amount DOUBLE, active_customer_cnt INTEGER, discount DOUBLE
        );
        INSERT INTO fact_repairs VALUES
            (5, 20, 2024, '2024-02-01', 1, 'ok', 9.9, 2, 10, 5, 4, 2, 0.3, 4, 20, 10, 5, 2, 0.3);
    """)
    columns = {c["name"]: c for c in report["tables"][0]["columns"]}
    assert {name: c["semantic_role"] for name, c in columns.items()} == {
        "job_no": "identifier", "x_part_sk": "identifier", "service_year": "date",
        "bill_date": "date", "class_code": "attribute", "memo": "attribute", "score": "attribute",
        "itemQty": "quantity", "billed_amount": "amount", "list_price": "unit_price",
        "labor_cost": "unit_price", "hourly_rate": "ratio", "discount_pct": "ratio",
        "qty_on_hand": "snapshot", "opening_balance": "snapshot", "running_sales": "pre_aggregated",
        "avg_amount": "pre_aggregated", "active_customer_cnt": "pre_aggregated", "discount": "amount",
    }
    assert all(c["semantic_evidence"] for c in columns.values())
    assert {m["column"] for m in report["metric_candidates"]} == {"itemQty", "billed_amount"}
    assert all(m["aggregation"] == "SUM" and m["metric_type"] == "base"
               for m in report["metric_candidates"])
    pending = report["pending_metrics"]
    assert {m["column"] for m in pending} == {
        "list_price", "labor_cost", "hourly_rate", "discount_pct", "qty_on_hand", "opening_balance",
        "running_sales", "avg_amount", "active_customer_cnt", "discount",
    }
    assert all(m["aggregation"] is None and m["next_step"] and m["evidence"] for m in pending)
    assert all(columns[m["column"]]["default_aggregation"] is None for m in pending)
    original = json.dumps(report)
    repeated = annotate_fields(report["tables"], report["candidate_relationships"])
    assert repeated == {k: report[k] for k in ("metric_candidates", "pending_metrics")}
    assert json.dumps(report) == original


def test_amounts_follow_transaction_meaning_and_honor_counterevidence(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE fact_postings AS SELECT
            9 AS entry_id, 13.0 AS net_paid_including_freight, 14.0 AS refund_amt_inc_tax,
            1.5 AS ext_tax, 2.1 AS extended_discount, 16 AS tax_year, 2 AS tax_code,
            8.0 AS handling_fee, 9.0 AS net_loss, 7.0 AS shipping_cost, 8.0 AS returned_cash,
            3.0 AS disputed_charge, 5.0 AS account_credit, 3.5 AS tax_rate,
            7.0 AS unit_shipping_cost, 1 AS is_paid, NULL::DOUBLE AS missing_amount;
    """)
    assert {m["column"] for m in report["metric_candidates"]} == {
        "net_paid_including_freight", "refund_amt_inc_tax", "ext_tax", "extended_discount",
        "handling_fee", "net_loss", "shipping_cost", "returned_cash", "disputed_charge", "account_credit",
    }
    assert {m["column"] for m in report["pending_metrics"]} == {
        "tax_rate", "unit_shipping_cost", "missing_amount",
    }


def test_constraints_override_amount_words_even_without_a_discovered_join(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_bucket (token DECIMAL(8,2) PRIMARY KEY);
        INSERT INTO dim_bucket VALUES (20);
        CREATE TABLE fact_entries (
            batch INTEGER, quantity INTEGER, fee DECIMAL(8,2) REFERENCES dim_bucket(token),
            tax INTEGER UNIQUE, gross_amount DOUBLE, PRIMARY KEY (batch, quantity)
        );
        INSERT INTO fact_entries VALUES (7, 1, 20, 51, 10.1), (7, 2, 20, 52, 9.4);
    """)
    assert not report["candidate_relationships"]
    assert [m["column"] for m in report["metric_candidates"]] == ["gross_amount"]
    table = next(t for t in report["tables"] if t["name"] == "fact_entries")
    assert {c["name"] for c in table["columns"] if c["semantic_role"] == "identifier"} == {
        "batch", "quantity", "fee", "tax",
    }
    for pure in (True, False):
        text = scaffold_ossie_yaml(report, pure_ossie=pure)
        catalog = load_catalog_from_yaml(text, strict_ossie=True)
        assert set(catalog.metrics) == {"total_gross_amount", "fact_entries_row_cnt"}


def test_snapshot_and_summary_context_overrides_an_amount_name(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE fact_contracts AS SELECT 1 AS subscription_id, current_date AS bill_date, 9 AS mrr_amount;
        CREATE TABLE fact_positions AS SELECT current_date AS as_of_date, 9 AS mrr_amount;
        CREATE TABLE fact_inventory AS SELECT current_date AS recorded_at, 2 AS units;
        CREATE TABLE fact_summary AS SELECT 7.8 AS amount;
    """)
    assert [(m["table"], m["column"]) for m in report["metric_candidates"]] == [
        ("fact_contracts", "mrr_amount")
    ]
    assert {m["table"]: m["semantic_role"] for m in report["pending_metrics"]} == {
        "fact_positions": "snapshot", "fact_inventory": "snapshot", "fact_summary": "pre_aggregated",
    }
    model = scaffold_ossie_model(report)
    fact = next(d for d in model["datasets"] if d["name"] == "fact_contracts")
    assert "mrr_amount" not in fact.get("primary_key", [])
    assert ["mrr_amount"] not in fact.get("unique_keys", [])
    assert {m["name"] for m in model["metrics"]} == {
        "total_mrr_amount", "fact_contracts_row_cnt", "fact_positions_row_cnt",
        "fact_inventory_row_cnt", "fact_summary_row_cnt",
    }


@pytest.mark.parametrize("pure", [False, True])
def test_frozen_cli_draft_groups_renamed_lines_twice(tmp_path, capsys, pure):
    db = tmp_path / "dispatch.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE depots (dp_depot_pin INTEGER PRIMARY KEY, dp_zone VARCHAR);
            INSERT INTO depots VALUES (50, 'east'), (60, 'east'), (70, 'west');
            CREATE TABLE consignments (
                lg_doc_no INTEGER PRIMARY KEY, lg_depot_pin INTEGER, lg_route VARCHAR,
                lg_qty INTEGER, lg_ext_sales_price DECIMAL(10,2), lg_sales_price DECIMAL(10,2),
                lg_wholesale_cost DECIMAL(10,2), lg_discount_ratio DOUBLE, lg_qty_on_hand INTEGER
            );
            INSERT INTO consignments VALUES
                (101, 50, 'one',  2,  6.20, 3.10, 2, 0.05, 12),
                (102, 50, 'two',  4, 14.00, 3.50, 2, 0.25,  8),
                (103, 60, 'two', -1, -3.90, 3.90, 2, 0.10,  6),
                (104, 70, 'one',  3, 12.00, 4.00, 3, 0.20,  9);
        """)

    def run(*args):
        status = cli.main(list(args))
        payload = json.loads(capsys.readouterr().out)
        assert status == 0, payload
        return payload

    draft = tmp_path / "generated.yaml"
    run("scaffold", str(db), "--output", str(draft), *(["--pure-ossie"] if pure else []))
    original = draft.read_text()
    assert ("nonportable_extensions" not in original) == pure
    assert "semantic_evidence" not in original and "pending_metrics" not in original
    assert run("validate", str(draft))["strict_ossie"]
    catalog = load_catalog_from_yaml(original, strict_ossie=True)
    assert set(catalog.metrics) == {"total_lg_qty", "total_lg_ext_sales_price", "consignments_row_cnt"}
    assert all(m.metric_type == "base" and m.additivity == "additive" for m in catalog.metrics.values())
    for group in ("depots.dp_zone", "consignments.lg_route"):
        args = ["--model", str(draft), "--metrics", "total_lg_qty,total_lg_ext_sales_price",
                "--dimensions", group]
        plan = run("explain", *args)
        result = run("query", *args, "--db", str(db), "--sessions-dir", str(tmp_path / "sessions"))
        assert plan["catalog_version"] == result["catalog_version"] == catalog.version_hash
        with duckdb.connect(str(db), read_only=True) as conn:
            expected = conn.execute(f"""
                SELECT {group}, SUM(lg_qty), SUM(lg_ext_sales_price)
                FROM consignments JOIN depots ON lg_depot_pin = dp_depot_pin GROUP BY 1
            """).fetchall()
        assert result["row_count"] == len(result["rows"]) == len(expected)
        assert {row[group]: (row["total_lg_qty"], row["total_lg_ext_sales_price"])
                for row in result["rows"]} == {k: (qty, float(amount)) for k, qty, amount in expected}
    assert draft.read_text() == original


def test_existing_warehouse_groups_match_source_and_hold_back_rollups(warehouse_db, tmp_path):
    report = profile_datasource(warehouse_db)
    pending = {m["column"] for m in report["pending_metrics"]}
    assert {"monthly_active_stores", "ads_monthly_fulfillment_rate"} <= pending
    with duckdb.connect(str(warehouse_db), read_only=True) as conn:
        expected = dict(conn.execute("""
            SELECT store_id, SUM(gross_sales) FROM dws.dws_order_store_1d GROUP BY store_id
        """).fetchall())
    for pure in (False, True):
        catalog = load_catalog_from_yaml(scaffold_ossie_yaml(report, pure_ossie=pure), strict_ossie=True)
        assert not set(catalog.metrics).intersection(pending | {f"total_{c}" for c in pending})
        store = SessionStore(tmp_path / str(pure))
        engine = AnalysisEngine(catalog, DuckDBExecutor(warehouse_db), store)
        group = "dws_order_store_1d.store_id"
        result = engine.query_metrics(metrics=["total_gross_sales"], dimensions=[group])
        assert result["ok"], result
        frame, meta = store.load_frame(result["session_id"], result["frame_id"])
        assert meta["catalog_version"] == catalog.version_hash
        assert len(frame) == len(expected) == result["row_count"]
        assert dict(zip(frame[group], frame["total_gross_sales"])) == pytest.approx(expected, abs=1e-6)


def test_old_reports_cannot_promote_pending_fields_and_derived_rules_stay_explicit(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE fact_lines AS SELECT 2 AS units, 10 AS amount, 5.0 AS unit_price, 0.2 AS rate;
    """)
    report.pop("pending_metrics")
    report["metric_candidates"] = [{"table": "fact_lines", "column": "rate", "aggregation": "SUM"}]
    for c in report["tables"][0]["columns"]:
        c.pop("semantic_role")
        c.pop("semantic_evidence")
        c["default_aggregation"] = "SUM"
    original = json.dumps(report)
    model = scaffold_ossie_model(report)
    assert json.dumps(report) == original
    assert {m["name"] for m in model["metrics"]} == {"total_amount", "total_units", "fact_lines_row_cnt"}

    # A separate, explicitly supplied business definition can reuse the bases.
    model["metrics"].append({
        "name": "weighted_price", "expression": {"sql": "total_amount / total_units"}, "datatype": "Float",
    })
    catalog = load_catalog_from_yaml(yaml.safe_dump(model), strict_ossie=True)
    price = catalog.metrics["weighted_price"]
    assert price.metric_type == "derived" and price.additivity == "non_additive"
    assert set(price.direct_dependencies) == {"total_amount", "total_units"}
