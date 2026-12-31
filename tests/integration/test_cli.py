"""Tests for unified `metrickite` CLI commands and unified `METRICKITE_*` MCP server config."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
import shutil
from typing import Any

import duckdb
import pytest

from metrickite import cli, load_catalog
from metrickite.mcp_server.server import create_mcp_server


from tests.conftest import ROOT_DIR


def test_cli_info(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["info"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["engine"] == "metrickite"
    assert payload["cn_name"] == "溯鸢"
    assert payload["version"] == "0.3.0"
    assert payload["ossie_spec_version"] == "0.3.0"
    assert "additivity" in payload["supported_extension_keys"]


def test_cli_validate_valid_and_invalid(
    model_yaml_path: Path,
    pure_ossie_yaml_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for path in (model_yaml_path, pure_ossie_yaml_path):
        rc = cli.main(["validate", str(path)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["strict_ossie"] is True
        assert payload["ossie_spec_version"] == "0.3.0"

    bad_yaml = tmp_path / "bad_model.yaml"
    bad_yaml.write_text("version: '0.3.0'\nname: bad\ndatasets: []\n", encoding="utf-8")
    rc_bad = cli.main(["validate", str(bad_yaml)])
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert bad_payload["code"] == "OSSIE_SCHEMA_VALIDATION_FAILED"


def test_cli_mcp_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(
        ["mcp-config", "--directory", str(tmp_path), "--db", ":memory:"]
    )
    assert rc == 0
    cfg = json.loads(capsys.readouterr().out)
    server_cfg: dict[str, Any] = cfg["mcpServers"]["metrickite"]
    assert server_cfg["command"] == "uv"
    assert server_cfg["args"] == ["run", "--directory", str(tmp_path.resolve()), "metrickite-mcp"]
    assert server_cfg["env"]["METRICKITE_MODEL_PATH"].endswith("metrickite/model.yaml")
    assert server_cfg["env"]["METRICKITE_DB_PATH"] == ":memory:"
    assert server_cfg["env"]["METRICKITE_SERVER_NAME"] == "metrickite"


def test_create_mcp_server_ignores_legacy_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    model_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("METRICKITE_MODEL_PATH", str(model_yaml_path))
    monkeypatch.setenv("METRICKITE_DB_PATH", str(warehouse_db))
    monkeypatch.setenv("METRICKITE_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("METRICKITE_SERVER_NAME", "unified-metrickite")

    # Legacy env vars must not override or be read when unified METRICKITE_* are absent
    monkeypatch.setenv("SEMANTIC_SERVER_NAME", "legacy-semantic")
    monkeypatch.setenv("LEGACY_MODEL_PATH", "/nonexistent/legacy.yaml")

    mcp = create_mcp_server()
    assert mcp.name == "unified-metrickite"

    monkeypatch.delenv("METRICKITE_SERVER_NAME")
    monkeypatch.delenv("METRICKITE_MODEL_PATH")
    mcp_default = create_mcp_server(
        db_path=warehouse_db,
        sessions_dir=tmp_path / "sessions",
    )
    assert mcp_default.name == "metrickite"


def test_cli_profile_scaffold_explain_and_query(
    warehouse_db: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. metrickite profile
    rc_prof = cli.main(["profile", str(warehouse_db)])
    assert rc_prof == 0
    prof_payload = json.loads(capsys.readouterr().out)
    assert prof_payload["profiling_stats"]["tables_profiled"] == 4
    assert prof_payload["profiling_stats"]["recommended_relationships"] == 2

    # The original warehouse deliberately lacks one store. Repair a private
    # copy before profiling again, leaving the shared orphan fixture intact.
    repaired = tmp_path / "repaired.duckdb"
    shutil.copyfile(warehouse_db, repaired)
    with duckdb.connect(str(repaired)) as conn:
        conn.execute("""
            INSERT INTO dim.dim_store
            VALUES ('ST_ORPHAN_999', 'TEST', 'Restored', DATE '2026-01-01', 'ONLINE', 'STANDARD', 10)
        """)

    # 2. metrickite scaffold (superset & --pure-ossie) + validate
    draft_superset = tmp_path / "draft_superset.yaml"
    rc_scaf1 = cli.main(["scaffold", str(repaired), "--output", str(draft_superset)])
    assert rc_scaf1 == 0
    scaf1_summary = json.loads(capsys.readouterr().out)
    assert scaf1_summary["ok"] is True
    assert scaf1_summary["strict_ossie"] is True
    assert cli.main(["validate", str(draft_superset)]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["ok"] is True and validated["strict_ossie"] is True
    digest = hashlib.sha256(draft_superset.read_bytes()).digest()

    draft_pure = tmp_path / "draft_pure.yaml"
    rc_scaf2 = cli.main(
        ["scaffold", str(repaired), "--pure-ossie", "--output", str(draft_pure)]
    )
    assert rc_scaf2 == 0
    scaf2_summary = json.loads(capsys.readouterr().out)
    assert scaf2_summary["ok"] is True
    assert scaf2_summary["pure_ossie"] is True
    assert cli.main(["validate", str(draft_pure)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 3. metrickite explain
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    rc_exp = cli.main(
        [
            "explain",
            "--model",
            str(draft_superset),
            "--metrics",
            "total_gross_sales",
            "--dimensions",
            "dim_store.region",
            "--start",
            "2026-07-01",
            "--end",
            "2026-08-01",
        ]
    )
    assert rc_exp == 0
    exp_payload = json.loads(capsys.readouterr().out)
    assert exp_payload["ok"] is True
    assert exp_payload["catalog_version"] == validated["catalog_version"]
    assert "dws.dws_order_store_1d" in exp_payload["compiled_sql"]

    # 4. metrickite query
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    rc_qry = cli.main(
        [
            "query",
            "--model",
            str(draft_superset),
            "--db",
            str(repaired),
            "--sessions-dir",
            str(tmp_path / "cli_sessions"),
            "--metrics",
            "total_gross_sales",
            "--dimensions",
            "dim_store.region",
            "--start",
            "2026-07-01",
            "--end",
            "2026-08-01",
        ]
    )
    assert rc_qry == 0
    qry_payload = json.loads(capsys.readouterr().out)
    assert qry_payload["ok"] is True
    assert qry_payload["catalog_version"] == validated["catalog_version"]
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    assert qry_payload["row_count"] >= 3
    assert any(r["dim_store.region"] == "APAC" for r in qry_payload["rows"])
    actual = {row["dim_store.region"]: row["total_gross_sales"] for row in qry_payload["rows"]}
    with duckdb.connect(str(repaired), read_only=True) as conn:
        expected = dict(conn.execute("""
            SELECT region, sum(gross_sales)
            FROM dws.dws_order_store_1d JOIN dim.dim_store USING (store_id)
            WHERE dt >= '20260701' AND dt < '20260801' GROUP BY region
        """).fetchall())
    assert actual == pytest.approx(expected, abs=0.001)
    assert actual["TEST"] == pytest.approx(420.50)


def test_generated_date_roles_change_the_year_filtered_ranking(tmp_path, capsys):
    """The same frozen model must answer both questions, with no path guessing."""
    db = tmp_path / "orders.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_day(d_day_key INTEGER PRIMARY KEY, d_year INTEGER);
            INSERT INTO dim_day VALUES (10, 1997), (11, 1998), (12, 1999);
            CREATE TABLE dim_product(p_product_key INTEGER PRIMARY KEY, p_brand VARCHAR);
            INSERT INTO dim_product VALUES (21, 'A'), (22, 'B');
            CREATE TABLE fact_orders(
                o_order_key INTEGER PRIMARY KEY, o_product_key INTEGER,
                o_sold_day_key INTEGER, o_ship_day_key INTEGER, o_amount DECIMAL(10,2)
            );
            INSERT INTO fact_orders VALUES
                (1, 21, 11, 12, 60.00), (2, 22, 10, 11, 70.00),
                (3, 21, 11, 11, 10.00), (4, 22, 11, 11, 25.00);
        """)
    draft = tmp_path / "draft.yaml"
    assert cli.main(["scaffold", str(db), "--output", str(draft)]) == 0
    capsys.readouterr()
    catalog = load_catalog(draft, strict_ossie=True)
    dates = {
        link.from_columns[0]: link.name for link in catalog.relationships.values()
        if link.from_dataset == "fact_orders" and link.to_dataset == "dim_day"
    }
    assert set(dates) == {"o_sold_day_key", "o_ship_day_key"}
    args = [
        "--model", str(draft), "--metrics", "total_o_amount",
        "--dimensions", "dim_product.p_brand",
        "--filters", '[{"field":"dim_day.d_year","op":"=","value":1998}]',
        "--order-by", '[{"field":"total_o_amount","direction":"desc"}]',
    ]
    assert cli.main(["explain", *args]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "AMBIGUOUS_JOIN_PATH"
    for column, expected in [
        ("o_sold_day_key", [("A", 70), ("B", 25)]),
        ("o_ship_day_key", [("B", 95), ("A", 10)]),
    ]:
        selected = [*args, "--explicit-paths", json.dumps({"dim_day": [dates[column]]})]
        assert cli.main(["explain", *selected]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert cli.main([
            "query", *selected, "--db", str(db), "--sessions-dir", str(tmp_path / "sessions")
        ]) == 0
        result = json.loads(capsys.readouterr().out)
        assert plan["catalog_version"] == result["catalog_version"] == catalog.version_hash
        assert plan["compiled_sql"] == result["compiled_sql"]
        assert [(row["dim_product.p_brand"], row["total_o_amount"]) for row in result["rows"]] == expected


@pytest.mark.parametrize("pure", [False, True])
def test_generated_model_calendar_and_saved_monthly_amounts(tmp_path, capsys, pure):
    """Use the same generated model for planning, grouping and cold frame retrieval."""
    db = tmp_path / "receipts.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute((ROOT_DIR / "tests" / "fixtures" / "receipts.sql").read_text(encoding="utf-8"))
        conn.execute("ALTER TABLE receipts ADD COLUMN unit_price DECIMAL(10,2) DEFAULT 3.10")
        expected = conn.execute("""
            SELECT strftime(c.cl_day, '%Y-%m'), p.pr_brand, SUM(r.amount)
            FROM receipts r
            JOIN calendar c ON c.cl_calendar_key = r.rc_sold_calendar_key
            JOIN product p ON p.pr_product_key = r.rc_product_key
            WHERE c.cl_year = 1998
            GROUP BY 1, 2 ORDER BY 1, 2 NULLS LAST
        """).fetchall()

    def run(*args):
        rc = cli.main(list(map(str, args)))
        data = json.loads(capsys.readouterr().out)
        assert rc == 0 and data["ok"], data
        return data

    model = tmp_path / "draft.yaml"
    sessions = tmp_path / "sessions"
    run("scaffold", db, "--output", model, *(["--pure-ossie"] if pure else []))
    catalog = load_catalog(model, strict_ossie=True)
    assert "total_amount" in catalog.metrics and "total_unit_price" not in catalog.metrics
    args = [
        "--model", model, "--metrics", "total_amount", "--dimensions", "product.pr_brand",
        "--time-dimension", "calendar.cl_day", "--time-grain", "month",
        "--start", "1998-01-01", "--end", "1999-01-01",
        "--order-by", '[{"field":"time_bucket"},{"field":"product.pr_brand","nulls":"last"}]',
    ]
    plan = run("explain", *args)
    page = run("query", *args, "--db", db, "--sessions-dir", sessions)
    assert len(page["rows"]) == 50 < len(expected)
    assert page["preview_truncated"] and not page["limit_truncated"]
    # Only persisted data may be used for the final table.
    model.unlink()
    db.unlink()
    frame = run(
        "frame", "--sessions-dir", sessions, "--session-id", page["session_id"],
        "--frame-id", page["frame_id"], "--amount-columns", "total_amount",
    )
    assert frame["result_complete"] and frame["execution_source"] == "semantic"
    assert frame["catalog_version"] == catalog.version_hash == plan["catalog_version"]
    assert frame["compiled_sql"] == page["compiled_sql"] == plan["compiled_sql"]
    assert frame["business_scope"]["time_dimension"] == "calendar.cl_day"
    rows = [
        (row["time_bucket"][:7], row["product.pr_brand"], Decimal(row["total_amount"].replace(",", "")))
        for row in frame["rows"]
    ]
    assert rows == expected
