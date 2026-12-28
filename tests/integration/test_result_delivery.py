"""End-to-end frame delivery from local DuckDB, including cold recovery."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from metrickite import AnalysisEngine, DuckDBExecutor, ExecutionError, SessionStore, cli, load_catalog


MODEL = """
version: "0.3.0"
name: settlements
datasets:
  - name: ledger
    source: ledger
    fields:
      - {name: account, expression: {sql: account}, datatype: Integer, dimension: {is_time: false}}
      - {name: booked_on, expression: {sql: booked_on}, datatype: Date}
      - {name: credit, expression: {sql: credit}, datatype: Decimal}
    metrics:
      - name: receipts
        description: 按入账日统计的到账金额
        expression: {sql: SUM(credit)}
        datatype: Decimal
  - name: offices
    source: offices
    primary_key: [id]
    fields:
      - {name: id, expression: {sql: id}, datatype: Integer}
      - {name: city, expression: {sql: city}, datatype: String, dimension: {is_time: false}}
"""

RANK = [{"field": "receipts", "direction": "desc"}, {"field": "ledger.account"}]


def build_delivery_fixture(folder: Path) -> None:
    (folder / "model.yaml").write_text(MODEL, encoding="utf-8")
    with duckdb.connect(str(folder / "ledger.duckdb")) as conn:
        conn.execute("""
            CREATE TABLE ledger (account INTEGER, booked_on DATE, credit DECIMAL(30, 3));
            INSERT INTO ledger
            SELECT i, DATE '2023-01-01', CASE
                WHEN i = 1 THEN 9007199254740992.011
                WHEN i = 2 THEN 9007199254740992.012
                WHEN i <= 18 THEN 3000000 + i
                WHEN i = 19 THEN 2634278.903
                WHEN i = 20 THEN 2634278.904
                ELSE 123.456
            END FROM range(1, 61) AS t(i);
            INSERT INTO ledger VALUES (61, '2024-01-01', 42), (NULL, '2024-01-01', 42);
        """)


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    build_delivery_fixture(tmp_path)
    return tmp_path


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], tmp_path: Path):
    def invoke(command: str, *args: str, error: str = "") -> dict[str, Any]:
        argv = [command, *args]
        if command in ("query", "explain"):
            argv.extend(["--model", str(tmp_path / "model.yaml"), "--metrics", "receipts"])
        if command == "query":
            argv.extend(["--db", str(tmp_path / "ledger.duckdb")])
        if command in ("query", "frame"):
            argv.extend(["--sessions-dir", str(tmp_path / "sessions")])
        rc = cli.main(argv)
        result = json.loads(capsys.readouterr().out)
        assert rc == (1 if error else 0), result
        assert result["ok"] is (not error)
        if error:
            assert result["code"] == error, result
        return result

    return invoke


def frame_args(result: dict[str, Any]) -> list[str]:
    return ["--session-id", result["session_id"], "--frame-id", result["frame_id"]]


GROUP = ["--dimensions", "ledger.account"]
YEAR = ["--time-dimension", "ledger.booked_on", "--start", "2023-01-01", "--end", "2024-01-01"]


@pytest.mark.parametrize(("limit", "count", "limited"), [
    (10, 10, True), (50, 50, True), (55, 55, True), (60, 60, False), (61, 60, False),
])
def test_preview_vs_query_limit(ledger, run, limit, count, limited):
    args = [*GROUP, *YEAR, "--order-by", json.dumps(RANK), "--limit", str(limit)]
    plan = run("explain", *args)
    result = run("query", *args)
    assert result["execution_source"] == "semantic" and result["semantic_success"]
    assert result["query_limit"] == result["query"]["limit"] == limit
    assert result["row_count"] == count
    assert len(result["rows"]) == result["returned_row_count"] == min(count, 50)
    assert result["truncated"] is result["preview_truncated"] is (count > 50)
    assert result["limit_truncated"] is limited
    assert result["frame_complete"] is (not limited)
    assert result["result_complete"] is (not limited and count <= 50)

    stored = run("frame", *frame_args(result))
    assert stored["compiled_sql"] == result["compiled_sql"] == plan["compiled_sql"]
    assert stored["catalog_version"] == result["catalog_version"] == plan["catalog_version"]
    assert stored["limit_probe_sql"] == result["limit_probe_sql"]
    assert bool(stored["limit_probe_sql"]) is (limit == count)
    assert stored["preview_limit"] is None
    assert stored["truncated"] is stored["preview_truncated"] is False
    assert stored["limit_truncated"] is limited
    assert stored["result_complete"] is stored["frame_complete"] is (not limited)
    assert len(stored["rows"]) == stored["returned_row_count"] == count
    assert stored["rows"][:50] == result["rows"]
    with duckdb.connect(str(ledger / "ledger.duckdb"), read_only=True) as conn:
        groups = conn.execute(plan["compiled_sql"]).fetchall()
        assert [row["ledger.account"] for row in stored["rows"]] == [g[0] for g in groups]
        if stored["limit_probe_sql"]:
            assert bool(conn.execute(stored["limit_probe_sql"]).fetchall()) is limited


def test_cold_frame_ranks_exact_values_before_formatting(ledger, run):
    result = run("query", *GROUP, *YEAR, "--limit", "60")
    args = frame_args(result)
    (ledger / "model.yaml").unlink()
    (ledger / "ledger.duckdb").unlink()

    table = run("frame", *args, "--order-by", json.dumps(RANK), "--amount-columns", "receipts")
    for key in ("session_id", "frame_id", "catalog_version", "compiled_sql", "query",
                "business_scope", "execution_source", "limit_probe_sql", "executed_at"):
        assert table[key] == result[key]
    assert table["query"]["time_range"] == ["2023-01-01", "2024-01-01"]
    scope = table["business_scope"]
    assert scope["model_name"] == "settlements" and scope["model_version"]
    assert scope["root_datasets"] == ["ledger"]
    assert scope["time_dimension"] == "ledger.booked_on"
    assert scope["metrics"]["receipts"]["description"] == "按入账日统计的到账金额"
    assert scope["metrics"]["receipts"]["expression"] == "SUM(credit)"
    assert table["query"]["order_by"] == []
    assert table["presentation"]["order_by"][0]["direction"] == "desc"
    assert table["result_complete"] and len(table["rows"]) == 60
    # Both pairs would tie if first converted to float or rounded to cents.
    assert [r["ledger.account"] for r in table["rows"][:2]] == [2, 1]
    assert table["rows"][0]["receipts"] == "9,007,199,254,740,992.01"
    assert table["rows"][18:20] == [
        {"ledger.account": 20, "receipts": "2,634,278.90"},
        {"ledger.account": 19, "receipts": "2,634,278.90"},
    ]
    assert table["rows"][-1] == {"ledger.account": 60, "receipts": "123.46"}
    raw = run("frame", *args)
    assert raw["rows"][0]["receipts"] == "9007199254740992.011"
    assert raw["rows"][19]["receipts"] == 2634278.904
    df, meta = SessionStore(ledger / "sessions").load_frame(result["session_id"], result["frame_id"])
    assert df["receipts"].iloc[0] == Decimal("9007199254740992.011")
    assert meta["business_scope"] == scope
    assert meta["query"] == table["query"]


def test_nulls_ties_and_presentation_validation(ledger, run):
    result = run("query", *GROUP)
    args = frame_args(result)
    order = [{"field": "receipts"}, {"field": "ledger.account", "direction": "desc", "nulls": "first"}]
    rows = run("frame", *args, "--order-by", json.dumps(order))["rows"]
    assert [r["ledger.account"] for r in rows[:4]] == [None, 61, 60, 59]
    run("frame", *args, "--order-by", '[{"field":"absent"}]', error="INVALID_FRAME_COLUMN")
    run("frame", *args, "--amount-columns", "absent", error="INVALID_FRAME_COLUMN")
    run("frame", *args, "--order-by", '[{"field":"receipts","direction":"up"}]',
        error="INVALID_ORDER_BY_CLAUSE")
    by_date = run("query", "--time-grain", "month")
    run("frame", *frame_args(by_date), "--amount-columns", "time_bucket",
        error="INVALID_AMOUNT_COLUMN")


def test_scalar_empty_having_and_max_limit(ledger, run):
    total = run("query", "--limit", "1")
    assert total["result_complete"] and total["limit_probe_sql"] is None
    empty = run("query", *GROUP, "--filters", '[{"field":"ledger.account","op":"=","value":-1}]')
    assert not empty["rows"] and empty["result_complete"]
    assert run("frame", *frame_args(empty))["rows"] == []
    engine = AnalysisEngine(load_catalog(ledger / "model.yaml"), DuckDBExecutor(ledger / "ledger.duckdb"),
                            SessionStore(ledger / "sessions"))
    filtered = engine.query_metrics(
        metrics=["receipts"], dimensions=["ledger.account"],
        having=[{"metric": "receipts", "op": ">", "value": 2000000}], limit=20,
    )
    assert filtered["row_count"] == 20 and filtered["limit_truncated"] is False
    with duckdb.connect(str(ledger / "ledger.duckdb")) as conn:
        conn.execute("INSERT INTO ledger SELECT i, DATE '2023-01-01', 1 FROM range(100, 10100) AS t(i)")
    limited = run("query", *GROUP, "--limit", "10000")
    assert limited["row_count"] == 10000 and limited["limit_truncated"] is True
    assert not run("frame", *frame_args(limited))["result_complete"]


def test_failure_does_not_turn_independent_sql_into_semantic_success(ledger, run):
    failure = run("query", "--dimensions", "offices.city", error="DIMENSION_UNREACHABLE")
    assert failure["repair_hint"] and failure["blocked"] and not failure["semantic_success"]
    assert failure["execution_source"] == "semantic" and "frame_id" not in failure
    assert not list((ledger / "sessions").glob("*/*.meta.json"))
    sql = "SELECT 12.345 AS receipts"
    store = SessionStore(ledger / "sessions")
    independent = store.save_frame(
        "review", DuckDBExecutor().execute(sql), operation="independent_sql",
        catalog_version="external", compiled_sql=sql,
    )
    frame = run("frame", *frame_args(independent))
    assert frame["execution_source"] == "independent_sql" and not frame["semantic_success"]
    assert frame["compiled_sql"] == sql and frame["result_complete"] is None
    (ledger / "ledger.duckdb").unlink()
    missing = run("query", *GROUP, error="DATABASE_NOT_FOUND")
    assert missing["blocked"] and not missing["semantic_success"]
    assert len(list((ledger / "sessions").glob("*/*.meta.json"))) == 1


def test_execution_record_and_failed_probe(ledger):
    class RecordingExecutor:
        dialect = "duckdb"

        def __init__(self):
            self.statements = []
            self.fail_on = None

        def execute(self, sql, expected_columns=None):
            self.statements.append(sql)
            if sql == self.fail_on:
                raise ExecutionError(code="TEST_INTERRUPTED", message="Probe interrupted.")
            return DuckDBExecutor(ledger / "ledger.duckdb").execute(sql, expected_columns)

    executor = RecordingExecutor()
    store = SessionStore(ledger / "sessions")
    engine = AnalysisEngine(load_catalog(ledger / "model.yaml"), executor, store)
    params = {"metrics": ["receipts"], "dimensions": ["ledger.account"]}
    full = engine.query_metrics(**params)
    assert executor.statements == [full["compiled_sql"]]
    plan = engine.explain_query(**params, limit=3)
    partial = engine.query_metrics(**params, limit=3)
    assert executor.statements[1:] == [plan["compiled_sql"], partial["limit_probe_sql"]]
    executor.fail_on = partial["limit_probe_sql"]
    failure = engine.query_metrics(**params, limit=3, session_id=partial["session_id"])
    assert failure["code"] == "LIMIT_PROBE_FAILED" and failure["blocked"]
    assert failure["details"]["compiled_sql"] == plan["compiled_sql"]
    assert failure["details"]["limit_probe_sql"] == executor.fail_on
    assert failure["details"]["cause"]["code"] == "TEST_INTERRUPTED"
    assert len(store.list_frames(partial["session_id"])) == 1


def test_cold_frame_id_checks_and_legacy_coverage(ledger, run):
    result = run("query", *GROUP, "--limit", "2")
    for field in ("session", "frame"):
        for value in ("../outside", "x" * 65, "bad\n"):
            invalid = {**result, f"{field}_id": value}
            run("frame", *frame_args(invalid), error=f"INVALID_{field.upper()}_ID")
    run("frame", *frame_args({**result, "frame_id": "missing"}), error="FRAME_NOT_FOUND")
    path = ledger / "sessions" / result["session_id"] / f"{result['frame_id']}.meta.json"
    meta = json.loads(path.read_text())
    for key in ("execution_source", "frame_complete", "limit_truncated", "limit_probe_sql", "query_limit"):
        meta.pop(key)
    path.write_text(json.dumps(meta))
    legacy = run("frame", *frame_args(result))
    assert legacy["query_limit"] == 2
    assert legacy["execution_source"] == "unknown" and not legacy["semantic_success"]
    assert legacy["limit_truncated"] is legacy["result_complete"] is None
    path.write_text(json.dumps({**meta, "row_count": 200}))
    run("frame", *frame_args(result), error="FRAME_METADATA_MISMATCH")
