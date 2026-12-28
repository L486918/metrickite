"""CLI acceptance for a declared total and its independently aggregated channels."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path

import duckdb
import pytest
import yaml

from metrickite import cli


CHANNELS = {"fact_store": "s", "fact_mail": "m", "fact_web": "w"}
PARTS = [f"total_{p}_amount" for p in CHANNELS.values()]
METRICS = ["combined_amount", *PARTS, "web_products"]
BRAND = "dim_product.p_brand"
CATEGORY = "dim_product.p_category"
DATE = "dim_day.d_date"
YEAR_RANGE = ["--time-dimension", DATE, "--start", "2025-01-01", "--end", "2026-01-01"]


def build_channels(db: Path) -> None:
    # Each channel has multiple lines for the same product and sale date.
    # A detail join would multiply all three amounts, even on both keys.
    lines = {
        "fact_store": """
            (1, 21, 11, 11, 11.10), (2, 21, 11, 12, 12.20), (3, 22, 11, 11, 8.05),
            (4, 25, 12, 13, 5.40), (5, 26, 10, 11, 50.00)""",
        "fact_mail": """
            (1, 21, 11, 11, 4.30), (2, 21, 11, 11, 2.40), (3, 23, 12, 12, 8.05),
            (4, 25, 11, 12, 6.01), (5, 26, 12, 12, 9.00), (6, 27, 10, 11, 3.00)""",
        "fact_web": """
            (1, 21, 11, 11, 1.50), (2, 21, 11, 11, 7.60), (3, 24, 12, 12, 8.05),
            (4, 25, 11, 11, 8.02), (5, 26, 12, 12, 1.00), (6, 27, 13, 13, 99.99),
            (7, 24, 10, 11, 2.75)""",
    }
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_day(d_day_key INTEGER PRIMARY KEY, d_date DATE, d_year INTEGER);
            INSERT INTO dim_day VALUES
                (10, '2024-12-31', 2024), (11, '2025-01-01', 2025),
                (12, '2025-12-31', 2025), (13, '2026-01-01', 2026);
            CREATE TABLE dim_product(p_product_key INTEGER PRIMARY KEY, p_brand VARCHAR, p_category VARCHAR);
            INSERT INTO dim_product VALUES
                (21, 'A', 'Shared'), (22, 'B', 'Store'), (23, 'C', 'Mail'), (24, 'D', 'Web'),
                (25, 'A', NULL), (26, 'E', 'Remote'), (27, 'F', 'Edge');
        """)
        for root, p in CHANNELS.items():
            conn.execute(f"""
                CREATE TABLE {root}(
                    {p}_line_key INTEGER PRIMARY KEY, {p}_product_key INTEGER,
                    {p}_sold_day_key INTEGER, {p}_ship_day_key INTEGER, {p}_amount DECIMAL(10,2)
                );
                INSERT INTO {root} VALUES {lines[root]};
            """)


def confirmed_model(draft: Path) -> dict:
    """The fixture owner supplies the business definition after scaffolding."""
    model = yaml.safe_load(draft.read_text(encoding="utf-8"))
    model["metrics"].extend([
        {"name": "remote_amount", "expression": {"sql": "total_m_amount + total_w_amount"},
         "datatype": "Decimal"},
        {"name": "combined_amount", "expression": {"sql": "total_s_amount + remote_amount"},
         "datatype": "Decimal"},
        {"name": "web_products", "expression": {"sql": "COUNT(DISTINCT w_product_key)"},
         "datatype": "Integer"},
    ])
    return model


def calendar_paths(model: dict, role: str) -> dict:
    return {
        f"{rel['from']}->dim_day": [rel["name"]]
        for rel in model["relationships"]
        if rel["to"] == "dim_day"
        and rel["from_columns"] == [f"{CHANNELS[rel['from']]}_{role}_day_key"]
    }


@pytest.fixture(scope="module")
def draft(tmp_path_factory):
    work = tmp_path_factory.mktemp("channels")
    db, model = work / "channels.duckdb", work / "draft.yaml"
    build_channels(db)
    assert cli.main(["profile", str(db), "--output", str(work / "profile.json")]) == 0
    assert cli.main(["scaffold", str(db), "--output", str(model)]) == 0
    return model


@pytest.fixture
def run_cli(draft, tmp_path, capsys):
    def run(command, model, *args, error=""):
        argv = [command, str(model)] if command == "validate" else [command, "--model", str(model), *args]
        if command == "query":
            argv.extend([
                "--db", str(draft.with_name("channels.duckdb")),
                "--sessions-dir", str(tmp_path / "sessions"),
            ])
        rc = cli.main(argv)
        payload = json.loads(capsys.readouterr().out, parse_float=Decimal)
        assert rc == (1 if error else 0), payload
        if error:
            assert payload["code"] == error and payload["repair_hint"], payload
            if command == "query":
                assert payload["blocked"] and "frame_id" not in payload
        return payload

    return run


def _save(tmp_path, model):
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model), encoding="utf-8")
    return path


def _baseline(db, dimension, role, *, monthly=False):
    """Read physical keys independently of the catalog, union groups in Python."""
    groups = {}
    bucket = "strftime(d_date, '%Y-%m')" if monthly else "NULL"
    with duckdb.connect(str(db), read_only=True) as conn:
        for root, p in CHANNELS.items():
            rows = conn.execute(f"""
                SELECT {dimension}, {bucket}, SUM({p}_amount), COUNT(DISTINCT {p}_product_key)
                FROM {root}
                JOIN dim_product ON {p}_product_key = p_product_key
                JOIN dim_day ON {p}_{role}_day_key = d_day_key
                WHERE d_date >= DATE '2025-01-01' AND d_date < DATE '2026-01-01'
                GROUP BY 1, 2
            """).fetchall()
            for label, month, amount, products in rows:
                row = groups.setdefault((label, month), {
                    dimension: label, **dict.fromkeys(PARTS, 0), "web_products": None,
                    "combined_amount": 0,
                })
                if monthly:
                    row["time_bucket"] = month
                row[f"total_{p}_amount"] = amount
                row["combined_amount"] += amount
                if root == "fact_web":
                    row["web_products"] = products
    return sorted(groups.values(), key=lambda r: (
        -r["combined_amount"], r[dimension] is None, r[dimension], r.get("time_bucket"),
    ))


@pytest.mark.parametrize("role", ["sold", "ship"])
@pytest.mark.parametrize("dimension", [BRAND, CATEGORY])
def test_rank_total_and_parts_against_each_channel(draft, tmp_path, run_cli, role, dimension):
    model = confirmed_model(draft)
    path = _save(tmp_path, model)
    version = run_cli("validate", path)["catalog_version"]
    paths = calendar_paths(model, role)
    rank = [{"field": "combined_amount", "direction": "desc"}, {"field": dimension}]
    selection = [
        "--metrics", ",".join(METRICS), "--dimensions", dimension,
        "--explicit-paths", json.dumps(paths),
    ]
    args = [*selection, "--order-by", json.dumps(rank)]
    plan = run_cli("explain", path, *args, *YEAR_RANGE)
    result = run_cli("query", path, *args, *YEAR_RANGE)
    assert version == plan["catalog_version"] == result["catalog_version"]
    assert plan["compiled_sql"] == result["compiled_sql"]
    assert len(plan["subqueries"]) == len(CHANNELS)
    assert {sq["root_dataset"] for sq in plan["subqueries"]} == set(CHANNELS)
    for sq in plan["subqueries"]:
        root = sq["root_dataset"]
        assert {j["to_dataset"] for j in sq["join_paths"]} == {"dim_day", "dim_product"}
        calendar = [j["relationship"] for j in sq["join_paths"] if j["to_dataset"] == "dim_day"]
        assert calendar == paths[f"{root}->dim_day"]
    by_year = run_cli(
        "query", path, *args, "--filters", '[{"field":"dim_day.d_year","op":"=","value":2025}]',
    )
    db = draft.with_name("channels.duckdb")
    assert result["result_complete"] and by_year["result_complete"]
    assert result["rows"] == by_year["rows"] == _baseline(db, dimension, role)

    if dimension == CATEGORY:
        # Null keys must align across roots within a month, never across months.
        monthly = run_cli(
            "query", path, *selection, *YEAR_RANGE, "--time-grain", "month",
            "--order-by", json.dumps([*rank, {"field": "time_bucket"}]),
        )
        assert monthly["result_complete"]
        assert monthly["rows"] == _baseline(db, dimension, role, monthly=True)


def test_untouched_draft_and_per_root_ambiguity(draft, run_cli):
    model = yaml.safe_load(draft.read_text(encoding="utf-8"))
    sold, ship = (calendar_paths(model, role) for role in ("sold", "ship"))
    args = ["--metrics", ",".join(PARTS), "--dimensions", CATEGORY, *YEAR_RANGE, "--explicit-paths"]
    for root in CHANNELS:
        key = f"{root}->dim_day"
        partial = {k: v for k, v in sold.items() if k != key}
        failure = run_cli("query", draft, *args, json.dumps(partial), error="AMBIGUOUS_JOIN_PATH")
        assert key in failure["repair_hint"]
        assert sorted(failure["expected"]) == sorted([sold[key], ship[key]])
    result = run_cli("query", draft, *args, json.dumps(sold))
    baseline = _baseline(draft.with_name("channels.duckdb"), CATEGORY, "sold")
    assert result["result_complete"] and len(result["rows"]) == len(baseline)
    assert {r[CATEGORY]: [r[m] for m in PARTS] for r in result["rows"]} == {
        r[CATEGORY]: [r[m] for m in PARTS] for r in baseline
    }


def test_store_and_derived_only_brand_rankings_on_same_model(draft, tmp_path, run_cli):
    model = confirmed_model(draft)
    path = _save(tmp_path, model)
    sold = calendar_paths(model, "sold")
    db = draft.with_name("channels.duckdb")

    def ranking(metric, paths):
        result = run_cli(
            "query", path, "--metrics", metric, "--dimensions", BRAND, *YEAR_RANGE,
            "--explicit-paths", json.dumps(paths),
            "--order-by", json.dumps([{"field": metric, "direction": "desc"}, {"field": BRAND}]),
        )
        assert result["result_complete"]
        return [(row[BRAND], row[metric]) for row in result["rows"]]

    with duckdb.connect(str(db), read_only=True) as conn:
        store = conn.execute("""
            SELECT p_brand, SUM(s_amount) FROM fact_store
            JOIN dim_product ON s_product_key = p_product_key
            JOIN dim_day ON s_sold_day_key = d_day_key
            WHERE d_year = 2025 GROUP BY p_brand ORDER BY 2 DESC, 1
        """).fetchall()
    assert ranking("total_s_amount", {"dim_day": sold["fact_store->dim_day"]}) == store
    assert ranking("combined_amount", sold) == [
        (row[BRAND], row["combined_amount"]) for row in _baseline(db, BRAND, "sold")
    ]


@pytest.mark.parametrize("root, field", [("fact_mail", BRAND), ("fact_web", DATE)])
def test_missing_path_blocks_even_a_derived_only_query(draft, tmp_path, run_cli, root, field):
    model = confirmed_model(draft)
    target = field.split(".")[0]
    model["relationships"] = [
        rel for rel in model["relationships"] if (rel["from"], rel["to"]) != (root, target)
    ]
    path = _save(tmp_path, model)
    assert run_cli("validate", path)["strict_ossie"]
    args = [
        "--metrics", "combined_amount", "--dimensions", BRAND, *YEAR_RANGE,
        "--explicit-paths", json.dumps(calendar_paths(model, "sold")),
    ]
    for command in ("explain", "query"):
        failure = run_cli(command, path, *args, error="DIMENSION_UNREACHABLE")
        assert failure["received"] == target
        assert root in failure["message"] and field in failure["message"]


def test_removed_role_never_falls_back_to_remaining_calendar_path(draft, tmp_path, run_cli):
    model = confirmed_model(draft)
    key = "fact_web->dim_day"
    sold = calendar_paths(model, "sold")
    model["relationships"] = [r for r in model["relationships"] if r["name"] != sold[key][0]]
    failure = run_cli(
        "query", _save(tmp_path, model), "--metrics", "combined_amount", "--dimensions", BRAND,
        *YEAR_RANGE, "--explicit-paths", json.dumps(sold), error="INVALID_EXPLICIT_PATH",
    )
    assert key in failure["message"] and failure["received"] == sold[key]
    assert failure["expected"] == [calendar_paths(model, "ship")[key]]


def test_direct_fact_join_is_rejected(draft, tmp_path, run_cli):
    model = confirmed_model(draft)
    model["relationships"].append({
        "name": "detail_join", "from": "fact_store", "to": "fact_web",
        "from_columns": ["s_product_key"], "to_columns": ["w_product_key"],
    })
    run_cli("validate", _save(tmp_path, model), error="FACT_TO_FACT_JOIN_FORBIDDEN")


@pytest.mark.parametrize("additivity, grain", [("non_additive", "day"), ("semi_additive", "total")])
def test_nested_total_cannot_bypass_native_grain(draft, tmp_path, run_cli, additivity, grain):
    model = confirmed_model(draft)
    web = next(m for m in model["metrics"] if m["name"] == "total_w_amount")
    web["nonportable_extensions"][0]["data"]["additivity"] = additivity
    path = _save(tmp_path, model)
    args = [
        "--dimensions", BRAND, *YEAR_RANGE, "--time-grain", grain,
        "--explicit-paths", json.dumps(calendar_paths(model, "sold")),
    ]
    for metrics in (",".join(METRICS), "combined_amount"):
        failure = run_cli(
            "query", path, *args, "--metrics", metrics, error="NON_ADDITIVE_ROLLUP_FORBIDDEN",
        )
        assert "total_w_amount" in failure["message"] and "fact_web" in failure["message"]
