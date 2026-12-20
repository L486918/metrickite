"""CLI regressions for choosing a calendar per fact and using it consistently."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from metrickite import cli, load_catalog


def build_orders(db: Path) -> None:
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_day(d_day_key INTEGER PRIMARY KEY, d_date DATE, d_year INTEGER);
            INSERT INTO dim_day VALUES
                (10, '2024-12-31', 2024), (11, '2025-01-01', 2025),
                (12, '2025-12-31', 2025), (13, '2026-01-01', 2026);
            CREATE TABLE dim_product(p_product_key INTEGER PRIMARY KEY, p_category VARCHAR);
            INSERT INTO dim_product VALUES (21, 'A'), (22, 'B');
            CREATE TABLE fact_orders(
                o_order_key INTEGER PRIMARY KEY, o_product_key INTEGER,
                o_sold_day_key INTEGER, o_ship_day_key INTEGER, o_amount DECIMAL(10,2)
            );
            INSERT INTO fact_orders VALUES
                (1, 21, 10, 11, 60.00), (2, 22, 11, 11, 70.00),
                (3, 21, 11, 12, 10.00), (4, 22, 12, 13, 25.00),
                (5, 22, 13, 13, 99.00);
        """)


@pytest.fixture
def run_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    def run(command: str, *args: str, error: str = "") -> dict:
        argv = [command, *args]
        if command in ("explain", "query"):
            argv.extend(["--model", str(tmp_path / "model.yaml")])
        if command == "query":
            argv.extend([
                "--db", str(tmp_path / "orders.duckdb"),
                "--sessions-dir", str(tmp_path / "sessions"),
            ])
        rc = cli.main(argv)
        payload = json.loads(capsys.readouterr().out)
        assert rc == (1 if error else 0), payload
        if error:
            assert payload["code"] == error, payload
            assert payload["repair_hint"]
        return payload

    return run


@pytest.mark.parametrize("pure", [False, True])
def test_generated_calendar_roles(tmp_path, run_cli, pure):
    db, model = tmp_path / "orders.duckdb", tmp_path / "model.yaml"
    build_orders(db)
    run_cli("profile", str(db))
    run_cli("scaffold", str(db), "--output", str(model), *(["--pure-ossie"] if pure else []))
    validated = run_cli("validate", str(model))
    assert validated["strict_ossie"]
    catalog = load_catalog(model, strict_ossie=True)
    paths = {
        rel.from_columns[0]: [rel.name] for rel in catalog.relationships.values()
        if rel.to_dataset == "dim_day"
    }
    assert set(paths) == {"o_sold_day_key", "o_ship_day_key"}

    metrics = ["--metrics", "total_o_amount"]
    calendar = ["--time-dimension", "dim_day.d_date"]
    year = ["--start", "2025-01-01", "--end", "2026-01-01"]
    for command in ("explain", "query"):
        ambiguous = run_cli(
            command, *metrics, *calendar, *year, "--time-grain", "year",
            error="AMBIGUOUS_JOIN_PATH",
        )
        assert sorted(ambiguous["expected"]) == sorted(paths.values())
        assert "fact_orders->dim_day" in ambiguous["repair_hint"]
        run_cli(
            command, *metrics, *calendar, *year, "--explicit-paths", '{"dim_day":["unknown"]}',
            error="INVALID_EXPLICIT_PATH",
        )
        run_cli(command, *metrics, *year, error="TIME_RANGE_NOT_SUPPORTED")
        run_cli(command, *metrics, "--time-dimension", "dim_day.d_year", *year,
                error="INVALID_TIME_DIMENSION")

    for key, role, amounts, buckets in [
        ("dim_day", "o_sold_day_key", [10, 95], [("2024", 60), ("2025", 105), ("2026", 99)]),
        ("fact_orders->dim_day", "o_ship_day_key", [70, 70], [("2025", 140), ("2026", 124)]),
    ]:
        selected = [*metrics, "--explicit-paths", json.dumps({key: paths[role]})]
        grouped = [*selected, "--dimensions", "dim_product.p_category"]
        by_year = run_cli(
            "query", *grouped, "--filters", '[{"field":"dim_day.d_year","op":"=","value":2025}]',
        )
        by_range = run_cli("query", *grouped, *calendar, *year)
        assert by_year["rows"] == by_range["rows"] == [
            {"dim_product.p_category": category, "total_o_amount": amount}
            for category, amount in zip(("A", "B"), amounts)
        ]

        # The calendar is only referenced by time_dimension, even without a range.
        args = [*selected, *calendar, "--time-grain", "year"]
        plan = run_cli("explain", *args)
        result = run_cli("query", *args)
        assert plan["catalog_version"] == result["catalog_version"] == validated["catalog_version"]
        assert plan["compiled_sql"] == result["compiled_sql"]
        assert [j["relationship"] for j in plan["subqueries"][0]["join_paths"]] == paths[role]
        assert result["rows"] == [
            {"time_bucket": bucket, "total_o_amount": amount} for bucket, amount in buckets
        ]
        coarse = run_cli(
            "explain", *selected, *calendar, "--time-grain", "hour", error="UNSUPPORTED_TIME_GRAIN",
        )
        assert "day" in coarse["expected"] and "hour" not in coarse["expected"]

    # An ordinary filter on the same table must follow the selected role too.
    combined = run_cli(
        "query", *metrics, *calendar, *year, "--time-grain", "month",
        "--explicit-paths", json.dumps({"dim_day": paths["o_ship_day_key"]}),
        "--filters", '[{"field":"dim_day.d_day_key","op":"=","value":11}]',
    )
    assert combined["rows"] == [{"time_bucket": "2025-01", "total_o_amount": 130}]


@pytest.fixture
def policies(tmp_path, run_cli):
    # The local partition and calendar field deliberately share a logical name.
    (tmp_path / "model.yaml").write_text("""
version: "0.3.0"
name: deliveries
datasets:
  - name: dates
    source: dates
    primary_key: [id]
    nonportable_extensions:
      - vendor_name: METRICKITE
        data: {v: "1.0", allowed_grains: [day, year, PT15M]}
    fields:
      - {name: id, expression: {sql: id}, datatype: Integer}
      - {name: stamp, expression: {sql: CAST(event_at AS DATE)}, datatype: Date}
      - {name: instant, expression: {sql: event_at}, datatype: DateTime}
      - {name: hidden, expression: {sql: event_at}, datatype: DateTime, dimension: {is_time: false}}
  - name: parcel
    source: parcel
    primary_key: [id]
    fields:
      - {name: id, expression: {sql: id}, datatype: Integer}
      - {name: date_id, expression: {sql: date_id}, datatype: Integer}
  - name: orders
    source: orders
    nonportable_extensions:
      - vendor_name: METRICKITE
        data:
          v: "1.0"
          kind: fact
          default_time: stamp
          partition_key: stamp
          partition_format: "%Y%m%d"
          allowed_grains: [day, month]
          time_policy: {mode: required, max_range_days: 3}
    fields:
      - {name: stamp, expression: {sql: sold_on}, datatype: String}
      - {name: parcel_id, expression: {sql: parcel_id}, datatype: Integer}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - {name: sales, expression: {sql: SUM(amount)}, datatype: Decimal}
  - name: fees
    source: fees
    fields:
      - {name: date_id, expression: {sql: date_id}, datatype: Integer}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - {name: costs, expression: {sql: SUM(amount)}, datatype: Decimal}
  - name: other
    source: other
    fields:
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - {name: extras, expression: {sql: SUM(amount)}, datatype: Decimal}
relationships:
  - {name: shipment, from: orders, to: parcel, from_columns: [parcel_id], to_columns: [id]}
  - {name: dispatched, from: parcel, to: dates, from_columns: [date_id], to_columns: [id]}
  - {name: incurred, from: fees, to: dates, from_columns: [date_id], to_columns: [id]}
""", encoding="utf-8")
    with duckdb.connect(str(tmp_path / "orders.duckdb")) as conn:
        conn.execute("""
            CREATE TABLE dates(id INTEGER PRIMARY KEY, event_at TIMESTAMP);
            INSERT INTO dates VALUES (1, '2025-01-01 13:00'), (2, '2025-01-02 00:00');
            CREATE TABLE parcel(id INTEGER PRIMARY KEY, date_id INTEGER);
            INSERT INTO parcel VALUES (100, 1), (101, 2);
            CREATE TABLE orders(sold_on VARCHAR, parcel_id INTEGER, amount DECIMAL(10,2));
            INSERT INTO orders VALUES ('20241231', 100, 40), ('20250101', 101, 80);
            CREATE TABLE fees(date_id INTEGER, amount DECIMAL(10,2));
            INSERT INTO fees VALUES (1, 2), (2, 8);
        """)
    return run_cli


JAN_1 = ["--start", "2025-01-01", "--end", "2025-01-02"]


def test_local_partition_and_joined_expression(policies):
    args = ["--metrics", "sales", *JAN_1, "--time-grain", "day"]
    for local in ([], ["--time-dimension", "stamp"], ["--time-dimension", "orders.stamp"]):
        result = policies("query", *args, *local)
        assert result["rows"] == [{"time_bucket": "2025-01-01", "sales": 80}]
        assert "20250101" in result["compiled_sql"] and "20250102" in result["compiled_sql"]

    joined = policies("query", *args, "--time-dimension", "dates.stamp")
    assert joined["rows"] == [{"time_bucket": "2025-01-01", "sales": 40}]
    assert "sold_on" not in joined["compiled_sql"]


def test_per_root_paths_and_missing_path(policies):
    args = ["--time-dimension", "dates.stamp", *JAN_1, "--time-grain", "day"]
    selected = [
        *args, "--metrics", "sales,costs", "--explicit-paths",
        '{"orders->dates":["shipment","dispatched"],"fees->dates":["incurred"]}',
    ]
    plan = policies("explain", *selected)
    result = policies("query", *selected)
    assert plan["compiled_sql"] == result["compiled_sql"]
    assert result["rows"] == [{"time_bucket": "2025-01-01", "sales": 40, "costs": 2}]
    for command in ("explain", "query"):
        failure = policies(command, *args, "--metrics", "sales,extras", error="DIMENSION_UNREACHABLE")
        assert "other" in failure["message"] and failure["received"] == "dates"


def test_joined_time_policy_and_precision(policies):
    args = ["--metrics", "sales", "--time-dimension", "dates.stamp"]
    policies("explain", *args, error="TIME_RANGE_REQUIRED")
    policies("query", *args, "--start", "2025-01-01", "--end", "2025-01-05",
             error="TIME_RANGE_TOO_WIDE")
    # The root permits day/month and the calendar permits day/year/PT15M.
    for grain in ("year", "month"):
        failure = policies(
            "query", *args, *JAN_1, "--time-grain", grain, error="UNSUPPORTED_TIME_GRAIN",
        )
        assert failure["expected"] == ["day"]
    for field in ("dates.hidden", "dates.missing", "missing.stamp"):
        policies("explain", "--metrics", "sales", "--time-dimension", field, *JAN_1,
                 error="INVALID_TIME_DIMENSION")

    result = policies(
        "query", "--metrics", "costs", "--time-dimension", "dates.instant",
        "--start", "2025-01-01T13:00:00", "--end", "2025-01-02T00:00:00", "--time-grain", "PT15M",
    )
    assert result["rows"] == [{"time_bucket": "2025-01-01 13:00:00", "costs": 2}]
