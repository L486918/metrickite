"""Data source inspection through a real, in-process FastMCP client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import duckdb
from fastmcp import Client
import pytest

from metrickite.mcp_server.server import create_mcp_server


@pytest.fixture
def standby(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    monkeypatch.chdir(tmp_path)
    for key in ("METRICKITE_MODEL_PATH", "METRICKITE_DB_PATH", "METRICKITE_SESSIONS_DIR"):
        monkeypatch.delenv(key, raising=False)
    return Client(create_mcp_server())


async def _caps(client: Client) -> dict:
    return json.loads((await client.read_resource("metrickite://capabilities"))[0].text)


def test_standby_tools_and_single_table_evidence(standby: Client, tmp_path: Path) -> None:
    db = tmp_path / "events.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE SCHEMA archive;
            CREATE TABLE archive.events AS SELECT 'hidden-history' AS unrelated_column;
            CREATE TABLE events (
                tenant INT, seq INT, state VARCHAR, token VARCHAR UNIQUE, PRIMARY KEY(tenant, SEQ)
            );
            INSERT INTO events VALUES (1,1,'private-state',NULL),
                (1,2,'private-state','secret-a'), (2,1,'private-state','secret-b');
            CREATE TABLE obsolete(n INT);
            CREATE VIEW broken AS SELECT * FROM obsolete;
            DROP TABLE obsolete;
        """)
    original = db.read_bytes()
    args = {"data_path": str(db)}

    async def run() -> None:
        async with standby as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            caps = await _caps(client)
            assert not caps["loaded"]
            for name, required in (
                ("inspect_datasource", {"data_path"}),
                ("describe_table", {"data_path", "table"}),
            ):
                tool = tools[name]
                assert name in caps["datasource_tools"]
                # The MCP SDK renamed inputSchema and readOnlyHint in v2.
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                assert set(schema["required"]) == required
                properties = schema["properties"]
                assert all(properties[key]["type"] == "string" for key in required)
                assert properties["offset"]["default"] == 0 and properties["limit"]["default"] == 50
                assert tool.annotations.model_dump(by_alias=True)["readOnlyHint"] is True

            first = (await client.call_tool("inspect_datasource", {**args, "limit": 1})).data
            assert first["ok"] and first["source_type"] == "duckdb"
            assert first["table_count"] == 3 and first["next_offset"] == 1
            assert first["semantic_model"]["loaded"] is False
            assert first["semantic_model"]["dataset_count"] == 0
            rest = (await client.call_tool("inspect_datasource", {**args, "offset": 1})).data
            assert rest["next_offset"] is None
            tables = {t["source"]: t for t in first["tables"] + rest["tables"]}
            assert set(tables) == {"archive.events", "main.events", "main.broken"}
            assert all(t["unmodeled_reason"] == "no_model_loaded" for t in tables.values())
            assert all("columns" not in t and "row_count" not in t for t in tables.values())
            assert "hidden-history" not in json.dumps([first, rest])

            # A full database profile would fail on the invalid view.
            logical = tables["main.events"]["name"]
            result = await client.call_tool("describe_table", {**args, "table": logical})
            detail = result.data
            assert detail["ok"] and detail["name"] == logical and detail["row_count"] == 3
            assert detail["grain"] == {
                "status": "declared", "columns": ["tenant", "seq"], "basis": "declared_constraint",
            }
            keys = {tuple(k["columns"]): k for k in detail["candidate_primary_keys"]}
            assert keys["tenant", "seq"]["unique_non_null"] is True
            assert keys[("token",)]["unique_non_null"] is False
            columns = {c["name"]: c for c in detail["columns"]}
            assert columns["token"]["null_count"] == 1 and columns["token"]["non_null_count"] == 2
            assert columns["tenant"]["distinct_count"] == 2
            assert columns["tenant"]["unique_non_null"] is False
            assert columns["tenant"]["ossie_datatype"] == "Integer"
            assert columns["tenant"]["semantic_role"] == "identifier"
            wire = json.dumps(detail) + "".join(block.text for block in result.content)
            for hidden in (
                "sample_rows", "top_values", '"min"', '"max"', "candidate_relationships",
                "private-state", "secret-a", "unrelated_column", "archive.events",
            ):
                assert hidden not in wire
            again = (await client.call_tool("describe_table", {**args, "table": "main.events"})).data
            assert again["call_id"] != detail["call_id"] and again["span_id"] != detail["span_id"]
            for result_data in (detail, again):
                assert result_data["traceparent"] == f"00-{result_data['call_id']}-{result_data['span_id']}-01"
            dynamic = {"call_id", "span_id", "traceparent"}
            assert {k: v for k, v in again.items() if k not in dynamic} == {
                k: v for k, v in detail.items() if k not in dynamic
            }
            error = (await client.call_tool("describe_table", {**args, "table": "broken"})).data
            assert not error["ok"] and error["code"] == "DATASOURCE_READ_FAILED"
            assert "obsolete" not in json.dumps(error)
            assert (await client.call_tool("search_metrics", {"query": ""})).data["code"] == "NO_MODEL_LOADED"
            assert not (await _caps(client))["loaded"]

    with duckdb.connect(str(db), read_only=True):
        asyncio.run(run())
    assert db.read_bytes() == original
    assert not (tmp_path / ".metrickite").exists()


def test_file_inventory_and_grain_boundaries(standby: Client, tmp_path: Path) -> None:
    csv = tmp_path / "readings.csv"
    csv.write_text("device_id,day\n1,2024-01-01\n1,2024-01-02\n2,2024-01-01\n", encoding="utf-8")
    with duckdb.connect() as conn:
        conn.execute("COPY (SELECT 1 AS n FROM range(2)) TO 'readings.parquet' (FORMAT PARQUET)")
    (tmp_path / "broken.parquet").write_bytes(b"unreadable-secret")

    async def run() -> None:
        async with standby as client:
            args = {"data_path": str(tmp_path)}
            overview = (await client.call_tool("inspect_datasource", args)).data
            assert overview["source_type"] == "files" and overview["table_count"] == 3
            names = {Path(t["source"]).name: t["name"] for t in overview["tables"]}
            assert names["readings.csv"] != names["readings.parquet"]
            table = (await client.call_tool("describe_table", {**args, "table": names[csv.name]})).data
            assert table["row_count"] == 3 and table["grain"]["status"] == "candidate"
            assert table["grain"]["basis"] == "inferred_composite_time_key"
            assert set(table["grain"]["columns"]) == {"day", "device_id"}
            assert table["candidate_primary_keys"][0]["unique_non_null"] is True
            duplicates = (await client.call_tool(
                "describe_table", {**args, "table": names["readings.parquet"]},
            )).data
            assert duplicates["row_count"] == 2 and not duplicates["candidate_primary_keys"]
            assert duplicates["grain"]["status"] == "unknown"
            assert not duplicates["columns"][0]["unique_non_null"]
            for tool in ("inspect_datasource", "describe_table"):
                params = {"data_path": str(tmp_path / "broken.parquet")}
                if tool == "describe_table":
                    params["table"] = "broken"
                failure = (await client.call_tool(tool, params)).data
                assert failure["code"] == "DATASOURCE_READ_FAILED"
                assert "unreadable-secret" not in json.dumps(failure)

    asyncio.run(run())


def test_structured_errors_and_pagination(standby: Client, tmp_path: Path) -> None:
    db = tmp_path / "measurements.duckdb"
    with duckdb.connect(str(db)) as conn:
        fields = ", ".join(f"i AS k{n}" for n in range(101))
        conn.execute(f"CREATE TABLE wide AS SELECT {fields} FROM range(3) r(i)")
        conn.execute("CREATE TABLE empty_rows(k INT)")
    missing = tmp_path / "missing.duckdb"
    broken = tmp_path / "broken.duckdb"
    broken.write_bytes(b"private-bytes")
    args = {"data_path": str(db)}

    async def run() -> None:
        async with standby as client:
            for tool in ("inspect_datasource", "describe_table"):
                extra = {"table": "wide"} if tool == "describe_table" else {}
                for params, code in (
                    ({"data_path": str(missing)}, "DATASOURCE_EMPTY_OR_NOT_FOUND"),
                    ({"data_path": " "}, "DATASOURCE_EMPTY_OR_NOT_FOUND"),
                    ({"data_path": str(broken)}, "DATASOURCE_READ_FAILED"),
                    ({"offset": -1}, "INVALID_INSPECTION_PAGE"),
                    ({"limit": 101}, "INVALID_INSPECTION_PAGE"),
                    ({"limit": 0}, "INVALID_INSPECTION_PAGE"),
                ):
                    failure = (await client.call_tool(tool, {**args, **extra, **params})).data
                    assert not failure["ok"] and failure["code"] == code
                    assert failure["error_type"] == "ExecutionError" and failure["repair_hint"]
                    assert "private-bytes" not in json.dumps(failure)
            failure = (await client.call_tool("describe_table", {**args, "table": "wid"})).data
            assert failure["code"] == "DATASOURCE_TABLE_NOT_FOUND" and "wide" in failure["candidates"]
            empty = (await client.call_tool("describe_table", {**args, "table": "empty_rows"})).data
            assert empty["grain"]["status"] == "unknown" and empty["row_count"] == 0
            assert empty["columns"][0]["unique_non_null"] is None
            params = {**args, "table": "wide", "limit": 100}
            page = (await client.call_tool("describe_table", params)).data
            assert page["column_count"] == 101 and len(page["columns"]) == 100
            assert len(page["candidate_primary_keys"]) == 20 < page["candidate_primary_key_count"]
            assert page["grain"]["status"] == "unknown"  # Distinct values alone cannot establish grain.
            assert page["next_offset"] == 100
            last = (await client.call_tool("describe_table", {**params, "offset": 100})).data
            assert [c["name"] for c in last["columns"]] == ["k100"] and last["next_offset"] is None

    asyncio.run(run())
    assert not missing.exists()


def test_hot_load_preserves_analysis_on_other_source(
    standby: Client, tmp_path: Path, model_yaml_path: Path, warehouse_db: Path,
) -> None:
    other = tmp_path / "other.duckdb"
    with duckdb.connect(str(other)) as conn:
        conn.execute("CREATE SCHEMA dim; CREATE TABLE dim.dim_store(dummy INT)")

    async def run() -> None:
        async with standby as client:
            loaded = (await client.call_tool(
                "load_workspace", {"model_path": str(model_yaml_path), "db_path": str(warehouse_db)},
            )).data
            caps = await _caps(client)
            assert caps["loaded"] and caps["catalog_version"] == loaded["catalog_version"]
            assert {"inspect_datasource", "describe_table"} <= set(caps["datasource_tools"])
            inventory = (await client.call_tool("inspect_datasource", {"data_path": str(warehouse_db)})).data
            scope = inventory["semantic_model"]
            assert scope["dataset_count"] == loaded["dataset_count"] == scope["matched_table_count"]
            datasets = {t["source"]: t["datasets"] for t in inventory["tables"]}
            assert datasets["dws.dws_order_store_1d"] == ["dws_orders"]

            args = {"data_path": str(other)}
            inventory = (await client.call_tool("inspect_datasource", args)).data
            assert inventory["table_count"] == 1 and inventory["semantic_model"]["matched_table_count"] == 0
            assert inventory["tables"][0]["unmodeled_reason"] == "different_database"
            assert (await client.call_tool("describe_table", {**args, "table": "dim_store"})).data["ok"]
            assert not (await client.call_tool("describe_table", {**args, "table": "missing"})).data["ok"]
            assert await _caps(client) == caps
            result = (await client.call_tool("query_metrics", {
                "metrics": ["gross_sales"], "start_date": "2026-07-01", "end_date": "2026-08-01",
            })).data
            assert result["ok"] and result["rows"] and result["frame_id"]

    asyncio.run(run())
