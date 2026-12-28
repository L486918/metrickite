"""Check CLI planning, execution and lineage for purchases vs promoted brands."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import duckdb
from fastmcp import Client
import pytest

from metrickite import cli
from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.session import SessionStore


MODEL = """
version: "0.3.0"
name: brand_roles
datasets:
  - name: brand
    source: brand
    primary_key: [id]
    fields:
      - {name: id, expression: {sql: id}, datatype: Integer}
      - {name: name, expression: {sql: name}, datatype: String}
  - name: item
    source: item
    primary_key: [id]
    fields:
      - {name: id, expression: {sql: id}, datatype: Integer}
      - {name: brand_id, expression: {sql: brand_id}, datatype: Integer}
  - name: store
    source: store
    fields:
      - {name: item_id, expression: {sql: item_id}, datatype: Integer}
      - {name: promo_id, expression: {sql: promo_id}, datatype: Integer}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - {name: store_amount, expression: {sql: SUM(amount)}, datatype: Decimal}
  - name: web
    source: web
    fields:
      - {name: item_id, expression: {sql: item_id}, datatype: Integer}
      - {name: promo_id, expression: {sql: promo_id}, datatype: Integer}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - {name: web_amount, expression: {sql: SUM(amount)}, datatype: Decimal}
relationships:
  - {name: store_item, from: store, to: item, from_columns: [item_id], to_columns: [id]}
  - {name: web_item, from: web, to: item, from_columns: [item_id], to_columns: [id]}
  - {name: item_brand, from: item, to: brand, from_columns: [brand_id], to_columns: [id]}
  - {name: store_promo, from: store, to: brand, from_columns: [promo_id], to_columns: [id]}
  - {name: web_promo, from: web, to: brand, from_columns: [promo_id], to_columns: [id]}
"""


def build_sales_fixture(folder: Path) -> None:
    (folder / "model.yaml").write_text(MODEL, encoding="utf-8")
    with duckdb.connect(str(folder / "sales.duckdb")) as conn:
        conn.execute("""
            CREATE TABLE brand (id INTEGER PRIMARY KEY, name VARCHAR);
            INSERT INTO brand VALUES
                (1, 'Alpha'), (2, 'Bravo'), (3, 'Cedar'), (4, 'Delta'),
                (5, 'Zulu'), (6, NULL);
            CREATE TABLE item (id INTEGER PRIMARY KEY, brand_id INTEGER);
            INSERT INTO item VALUES (11, 1), (12, 2), (13, 3), (14, 4), (15, 5), (16, 6);
            CREATE TABLE store (item_id INTEGER, promo_id INTEGER, amount DECIMAL(10, 2));
            INSERT INTO store VALUES
                (14, 1, 30.10), (13, 1, 30.10), (12, 1, 30.10), (11, 1, 10.00),
                (15, 1, 20.05), (15, 1, 30.00), (16, 1, 30.10);
            CREATE TABLE web (item_id INTEGER, promo_id INTEGER, amount DECIMAL(10, 2));
            INSERT INTO web VALUES (12, 1, 200.00), (12, 2, 12.00), (13, 3, 8.00), (15, 5, 2.00);
        """)


@pytest.fixture(scope="module")
def sales(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("cli_sales")
    build_sales_fixture(folder)
    return folder


PURCHASE = ["store_item", "item_brand"]
RANK = [{"field": "store_amount", "direction": "desc"}, {"field": "brand.name"}]


@pytest.fixture
def run_cli(sales: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    def run(
        command: str, *args: str, metrics: str = "store_amount",
        dimension: str = "brand.name", error: str = "",
    ) -> dict[str, Any]:
        argv = [
            command, "--model", str(sales / "model.yaml"), "--metrics", metrics,
            "--dimensions", dimension, *args,
        ]
        if command == "query":
            argv.extend(["--db", str(sales / "sales.duckdb"), "--sessions-dir", str(tmp_path)])
        rc = cli.main(argv)
        payload = json.loads(capsys.readouterr().out)
        assert rc == (1 if error else 0), payload
        assert payload["ok"] is (not error)
        if error:
            assert payload["code"] == error, payload
            assert payload["message"]
            assert not list(tmp_path.glob("*/*.meta.json"))
        return payload

    return run


def test_rank_and_session(run_cli, tmp_path: Path) -> None:
    paths = {"brand": PURCHASE}
    args = [
        "--explicit-paths", json.dumps(paths),
        "--order-by", json.dumps(RANK), "--limit", "3",
    ]
    plan = run_cli("explain", *args)
    assert not list(tmp_path.iterdir())
    result = run_cli("query", *args)
    assert result["compiled_sql"] == plan["compiled_sql"]
    assert result["columns"] == plan["expected_columns"]
    assert result["catalog_version"] == plan["catalog_version"]
    assert result["row_count"] == 3
    assert result["rows"] == [
        {"brand.name": "Zulu", "store_amount": 50.05},
        {"brand.name": "Bravo", "store_amount": 30.10},
        {"brand.name": "Cedar", "store_amount": 30.10},
    ]
    frame, meta = SessionStore(tmp_path).load_frame(result["session_id"], result["frame_id"])
    assert frame.to_dict("records") == result["rows"]
    assert meta["catalog_version"] == plan["catalog_version"]
    assert meta["compiled_sql"] == plan["compiled_sql"]
    assert meta["query"]["explicit_paths"] == paths
    assert meta["query"]["order_by"] == [
        {"field": "store_amount", "direction": "desc", "nulls": "last"},
        {"field": "brand.name", "direction": "asc", "nulls": "last"},
    ]
    assert meta["query"]["limit"] == 3


def test_reverse_tie_break_and_null_placement(run_cli) -> None:
    order = [RANK[0], {"field": "brand.name", "direction": "desc", "nulls": "first"}]
    result = run_cli(
        "query", "--explicit-paths", json.dumps({"brand": PURCHASE}),
        "--order-by", json.dumps(order), "--limit", "3",
    )
    assert [r["brand.name"] for r in result["rows"]] == ["Zulu", None, "Delta"]


@pytest.mark.parametrize("store_key", ["store->brand", "brand"])
def test_paths_per_fact(run_cli, tmp_path: Path, store_key: str) -> None:
    paths = {store_key: PURCHASE, "web->brand": ["web_promo"]}
    args = [
        "--explicit-paths", json.dumps(paths),
        "--order-by", json.dumps(RANK), "--limit", "3",
    ]
    plan = run_cli("explain", *args, metrics="store_amount,web_amount")
    assert {
        sq["root_dataset"]: [step["relationship"] for step in sq["join_paths"]]
        for sq in plan["subqueries"]
    } == {"store": PURCHASE, "web": ["web_promo"]}
    result = run_cli("query", *args, metrics="store_amount,web_amount")
    assert result["compiled_sql"] == plan["compiled_sql"]
    # Bravo sold 212 online but was promoted for only 12.
    assert result["rows"] == [
        {"brand.name": "Zulu", "store_amount": 50.05, "web_amount": 2},
        {"brand.name": "Bravo", "store_amount": 30.10, "web_amount": 12},
        {"brand.name": "Cedar", "store_amount": 30.10, "web_amount": 8},
    ]
    _, meta = SessionStore(tmp_path).load_frame(result["session_id"], result["frame_id"])
    assert meta["query"]["explicit_paths"] == paths


def test_default_order_and_filter_only_target(run_cli) -> None:
    plan = run_cli("explain", dimension="item.id")
    result = run_cli("query", dimension="item.id")
    assert result["compiled_sql"] == plan["compiled_sql"]
    assert [r["item.id"] for r in result["rows"]] == [11, 12, 13, 14, 15, 16]
    empty = run_cli("explain", "--order-by", "[]", "--explicit-paths", "{}", dimension="item.id")
    assert empty["compiled_sql"] == plan["compiled_sql"]

    filters = [{"field": "brand.name", "op": "=", "value": "Alpha"}]
    filtered = run_cli(
        "query", "--filters", json.dumps(filters),
        "--explicit-paths", json.dumps({"brand": PURCHASE}), dimension="item.id",
    )
    assert filtered["rows"] == [{"item.id": 11, "store_amount": 10}]


@pytest.mark.parametrize("command", ["explain", "query"])
def test_missing_and_invalid_path_candidates(run_cli, command: str) -> None:
    missing = run_cli(command, error="AMBIGUOUS_JOIN_PATH")
    assert set(missing["candidates"]) == {"store_promo", "store_item -> item_brand"}
    assert PURCHASE in missing["expected"]
    assert "store->brand" in missing["repair_hint"]

    for path in ([], [""], ["unknown"], ["web_promo"], PURCHASE[::-1]):
        invalid = run_cli(
            command, "--explicit-paths", json.dumps({"store->brand": path}),
            error="INVALID_EXPLICIT_PATH",
        )
        assert invalid["received"] == path
        assert invalid["candidates"] == missing["candidates"]
        assert invalid["repair_hint"]

    partial = run_cli(
        command, "--explicit-paths", json.dumps({"store->brand": PURCHASE}),
        metrics="store_amount,web_amount", error="AMBIGUOUS_JOIN_PATH",
    )
    assert "web->brand" in partial["repair_hint"]
    assert "web_promo" in partial["candidates"]


@pytest.mark.parametrize("paths", [
    {"item": []},
    {"store->item": []},
    {"item": ["unknown"]},
    {"": ["store_item"]},
    {"items": ["store_item"]},
    {"web->item": ["web_item"]},
    {"brand": ["store_promo"]},
    {"item": ["store_item"], "store->item": []},
    {"item": ["unknown"], "store->item": ["store_item"]},
])
def test_no_silent_fallback_on_unique_join(run_cli, paths) -> None:
    failure = run_cli(
        "query", "--explicit-paths", json.dumps(paths),
        dimension="item.id", error="INVALID_EXPLICIT_PATH",
    )
    assert failure["repair_hint"]
    assert failure["candidates"]


@pytest.mark.parametrize(("option", "raw"), [
    ("--explicit-paths", ""),
    ("--explicit-paths", "{"),
    ("--explicit-paths", "null"),
    ("--explicit-paths", "[]"),
    ("--explicit-paths", '{"item":"store_item"}'),
    ("--explicit-paths", '{"item":[1]}'),
    ("--explicit-paths", r'{"item":["\ud800"]}'),
    ("--explicit-paths", '{"item":["bad"],"item":["store_item"]}'),
    ("--order-by", "["),
    ("--order-by", "null"),
    ("--order-by", "{}"),
    ("--order-by", '["store_amount"]'),
    ("--order-by", '[{"field":NaN}]'),
    ("--order-by", '[{"field":1e999}]'),
    ("--order-by", '[{"field":"item.id","field":"store_amount"}]'),
    ("--limit", "0"),
    ("--limit", "10001"),
    ("--limit", "two"),
])
def test_cli_argument_errors(run_cli, option: str, raw: str) -> None:
    for command in ("explain", "query"):
        failure = run_cli(command, option, raw, dimension="item.id", error="CLI_ARGUMENT_ERROR")
        assert option in failure["message"]


@pytest.mark.parametrize(("option", "raw"), [
    ("--explicit-paths", '{"item":["store_item"]}'),
    ("--order-by", '[{"field":"store_amount"}]'),
])
def test_repeated_option_does_not_overwrite_invalid_input(run_cli, option: str, raw: str) -> None:
    failure = run_cli(
        "query", option, "invalid", option, raw, dimension="item.id", error="CLI_ARGUMENT_ERROR",
    )
    assert option in failure["message"]
    assert failure["repair_hint"]


@pytest.mark.parametrize("clause", [
    {},
    {"field": "item.id", "direction": "down"},
    {"field": "item.id", "nulls": "auto"},
    {"field": "item.id", "extra": True},
])
def test_invalid_order_clause(run_cli, clause) -> None:
    failure = run_cli(
        "explain", "--order-by", json.dumps([clause]),
        dimension="item.id", error="INVALID_ORDER_BY_CLAUSE",
    )
    assert failure["repair_hint"]


@pytest.mark.parametrize("command", ["explain", "query"])
def test_order_requires_an_output_field(run_cli, command: str) -> None:
    failure = run_cli(
        command, "--order-by", '[{"field":"item.brand_id"}]',
        dimension="item.id", error="INVALID_ORDER_BY_FIELD",
    )
    assert failure["expected"] == ["item.id", "store_amount"]
    assert failure["repair_hint"]


def test_mcp_query_parameter_contract(sales: Path, tmp_path: Path) -> None:
    server = create_mcp_server(
        model_path=sales / "model.yaml", db_path=sales / "sales.duckdb", sessions_dir=tmp_path,
    )
    params = {
        "metrics": ["store_amount", "web_amount"],
        "dimensions": ["brand.name"],
        "explicit_paths": {"store->brand": PURCHASE, "web->brand": ["web_promo"]},
        "order_by": RANK,
        "limit": 3,
    }

    async def check_tools() -> None:
        async with Client(server) as client:
            tools = {t.name: t for t in await client.list_tools()}
            for name in ("explain_query", "query_metrics"):
                tool = tools[name]
                # Only access the deprecated spelling on MCP SDK v1.
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                assert {"explicit_paths", "order_by"} <= schema["properties"].keys()
                assert not {"explicit_paths", "order_by"}.intersection(schema.get("required", []))
                assert (await client.call_tool(name, params)).data["ok"]
                invalid = {**params, "order_by": [{"field": "unknown"}]}
                assert (await client.call_tool(name, invalid)).data["code"] == "INVALID_ORDER_BY_FIELD"
                invalid = {**params, "explicit_paths": {"store->brand": []}}
                assert (await client.call_tool(name, invalid)).data["code"] == "INVALID_EXPLICIT_PATH"

    asyncio.run(check_tools())
