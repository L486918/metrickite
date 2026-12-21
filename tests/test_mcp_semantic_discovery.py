"""Exercise semantic discovery over FastMCP, comparing the wire contract to the CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import duckdb
from fastmcp import Client
import pytest

from metrickite import cli
from metrickite.mcp_server.server import create_mcp_server


_PAGED = {"suggest_table_roles", "discover_relationships", "suggest_metrics"}
_TOOLS = _PAGED | {"verify_relationship"}


@pytest.fixture
def standby(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    monkeypatch.chdir(tmp_path)
    for key in ("METRICKITE_MODEL_PATH", "METRICKITE_DB_PATH", "METRICKITE_SESSIONS_DIR"):
        monkeypatch.delenv(key, raising=False)
    return Client(create_mcp_server())


async def _caps(client: Client) -> dict:
    return json.loads((await client.read_resource("metrickite://capabilities"))[0].text)


async def _call(client: Client, tool: str, **args) -> dict:
    result = await client.call_tool(tool, args)
    wire = json.dumps(result.data) + "".join(block.text for block in result.content)
    for private in (
        "sample_rows", "top_values", '"min"', '"max"', "clarification_questions",
        "private-token", "private-refund", "private-sql", "private-enum",
    ):
        assert private not in wire
    return result.data


def _cli(capsys, *args, rc=0) -> dict:
    assert cli.main(list(args)) == rc
    return json.loads(capsys.readouterr().out)


def _cli_check(capsys, args, rc=0) -> dict:
    return _cli(
        capsys, "verify-relationship", args["data_path"],
        "--from-table", args["from_table"], "--from-columns", ",".join(args["from_columns"]),
        "--to-table", args["to_table"], "--to-columns", ",".join(args["to_columns"]),
        rc=rc,
    )


def test_tool_contract_and_standby_profile(standby, tmp_path, capsys):
    db = tmp_path / "fleet.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE devices(
                device_id INT PRIMARY KEY, valid_from DATE, description VARCHAR, unit_price DECIMAL(9,2)
            );
            INSERT INTO devices VALUES
                (1,'2022-01-01','private-token',350), (2,'2023-01-01','other',220);
            CREATE TABLE fact_repairs(
                device_id INT, amount DECIMAL(9,2), quantity INT, unit_price DECIMAL(9,2),
                state VARCHAR, event_year INT
            );
            INSERT INTO fact_repairs VALUES
                (1,55,1,33,'private-refund',2022), (1,360,2,20,'done',2023), (2,140,1,20,'done',2022);
        """)
    before = db.read_bytes()
    args = {"data_path": str(db), "sample_limit": 1}
    profile = _cli(capsys, "profile", str(db), "--sample-limit", "1")
    check = {
        "data_path": str(db), "from_table": "fact_repairs", "from_columns": ["device_id"],
        "to_table": "main.devices", "to_columns": ["device_id"],
    }
    expected = _cli_check(capsys, check)

    async def run():
        async with standby as client:
            caps = await _caps(client)
            assert not caps["loaded"] and _TOOLS <= set(caps["datasource_tools"])
            sop = await client.get_prompt("metrickite_analyst_sop")
            assert all(name in sop.messages[0].content.text for name in _TOOLS)
            tools = {tool.name: tool for tool in await client.list_tools()}
            for name in _TOOLS:
                tool = tools[name]
                assert tool.annotations.model_dump(by_alias=True)["readOnlyHint"] is True
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                props = schema["properties"]
                assert props["data_path"]["type"] == "string"
                if name in _PAGED:
                    assert schema["required"] == ["data_path"]
                    assert props["table"]["default"] is None
                    assert props["offset"]["default"] == 0 and props["limit"]["default"] == 50
                    assert props["sample_limit"]["default"] == 1000
                else:
                    assert set(schema["required"]) == set(check)
                    assert set(props) == set(check) | {"schemas", "trace_context"}
                    for key in ("from_columns", "to_columns"):
                        assert props[key]["type"] == "array" and props[key]["items"]["type"] == "string"

            roles = await _call(client, "suggest_table_roles", **args, table="main.devices")
            assert roles["tables_profiled"] == 2 and roles["table_count"] == 1
            device, = roles["tables"]
            assert device["initial_role_hint"] == "unknown" and device["role_hint"] == "dim"
            assert device["role_evidence"]["incoming_sources"] == ["fact_repairs"]
            reference = next(t for t in profile["tables"] if t["name"] == "devices")
            assert device == {key: reference[key] for key in device}

            incoming = await _call(client, "discover_relationships", **args, table="devices")
            assert incoming["adoption_scope"] == "profile"
            assert incoming["candidate_relationships"] == profile["candidate_relationships"]
            edge = next(e for e in incoming["candidate_relationships"] if e["from_table"] == "fact_repairs")
            assert edge["sample_truncated"] and edge["reverse_coverage_kind"] == "lower_bound"
            assert edge["verification"]["reverse_coverage_kind"] == "exact"
            assert edge["adoption"] == "verified"
            standalone = await _call(client, "verify_relationship", **check)
            assert {key: standalone[key] for key in expected} == expected
            assert standalone["adoption_scope"] == "standalone"
            assert standalone["verification_status"] == "passed" and standalone["adoption"] == "proposed"
            assert "discover_relationships" in standalone["next_step"]

            params = {**args, "table": "fact_repairs", "limit": 1}
            metrics = []
            for offset in range(3):
                page = await _call(client, "suggest_metrics", **params, offset=offset)
                assert page["metric_candidate_count"] == 2 and page["pending_metric_count"] == 1
                assert page["next_offset"] == (offset + 1 if offset < 2 else None)
                item, = page["metric_candidates"] + page["pending_metrics"]
                metrics.append(item)
            assert metrics == [
                m for m in profile["metric_candidates"] + profile["pending_metrics"]
                if m["table"] == "fact_repairs"
            ]
            assert {m["column"] for m in metrics if m["aggregation"] == "SUM"} == {"amount", "quantity"}
            assert metrics[-1]["aggregation"] is None and metrics[-1]["next_step"]
            assert await _caps(client) == caps

    with duckdb.connect(str(db), read_only=True):
        asyncio.run(run())
    assert db.read_bytes() == before and not (tmp_path / ".metrickite").exists()


def test_adoption_precedes_table_filter_and_pagination(standby, tmp_path, capsys):
    db = tmp_path / "competing.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_staff(id INT PRIMARY KEY);
            CREATE TABLE dim_vendor(id INT PRIMARY KEY);
            INSERT INTO dim_staff VALUES (1), (2);
            INSERT INTO dim_vendor VALUES (1), (2);
            CREATE TABLE fact_orders(order_id INT PRIMARY KEY, amount DOUBLE);
            INSERT INTO fact_orders VALUES (101, 8), (102, 9);
            CREATE TABLE dim_zone(zone_id INT PRIMARY KEY);
            INSERT INTO dim_zone VALUES (51), (52);
            CREATE TABLE fact_events(actor INT REFERENCES dim_vendor(id), order_id INT, batch_id INT);
            INSERT INTO fact_events VALUES (1,101,51), (2,102,52), (1,102,51);
            CREATE TABLE opaque(x INT);
        """)
    (tmp_path / "joins.sql").write_text(
        "SELECT 'private-sql' FROM fact_events e JOIN dim_staff s ON e.actor = s.id", encoding="utf-8",
    )
    args = {"data_path": str(db), "sql_dir": str(tmp_path), "schemas": ["main"]}
    profile = _cli(capsys, "profile", str(db), "--sql-dir", str(tmp_path), "--schemas", "main")
    expected = [e for e in profile["candidate_relationships"] if "fact_events" in (e["from_table"], e["to_table"])]

    async def run():
        async with standby as client:
            first = await _call(client, "discover_relationships", **args, table="fact_events", limit=1)
            assert first["next_offset"] == 1 and first["candidate_relationship_count"] == len(expected)
            rest = await _call(client, "discover_relationships", **args, table="fact_events", offset=1)
            edges = first["candidate_relationships"] + rest["candidate_relationships"]
            assert edges == expected
            for table in ("dim_staff", "dim_vendor"):
                result = await _call(client, "discover_relationships", **args, table=table)
                assert all(table in (e["from_table"], e["to_table"]) for e in result["candidate_relationships"])
                edge = next(e for e in result["candidate_relationships"] if e["from_column"] == "actor")
                assert edge["verification_status"] == "passed" and edge["adoption"] == "ambiguous"
                assert "competing_targets" in edge["counter_evidence"] and edge["next_step"]
            collision = next(e for e in edges if e["to_table"] == "dim_zone" and e["from_column"] == "batch_id")
            assert collision["containment"] == 1 and collision["adoption"] == "rejected"
            assert "insufficient_semantic_evidence" in collision["counter_evidence"]
            conflict = next(e for e in edges if e["to_table"] == "fact_orders")
            assert conflict["adoption"] == "rejected" and "target_not_dimension" in conflict["counter_evidence"]
            assert conflict["next_step"]
            unknown = await _call(client, "suggest_table_roles", **args, table="opaque")
            role, = unknown["tables"]
            assert role["role_hint"] == "unknown" and role["next_step"]

    asyncio.run(run())


def test_new_composite_candidate_and_errors_match_cli(standby, tmp_path, capsys):
    db = tmp_path / "manual.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE entries(a INT, b INT, label VARCHAR);
            INSERT INTO entries VALUES (1,2,'private-token'), (1,2,NULL), (2,1,NULL), (2,2,NULL), (1,NULL,NULL);
            CREATE TABLE lookup(x INT, y INT, PRIMARY KEY(x,y));
            INSERT INTO lookup VALUES (1,2), (2,1);
            CREATE TABLE repeated(x INT, y INT);
            INSERT INTO repeated VALUES (1,2), (1,2), (2,1), (NULL,1);
            CREATE TABLE absent(x INT, y INT);
            CREATE VIEW broken AS SELECT CAST('private-token' AS INT) AS x;
        """)
    args = {
        "data_path": str(db), "from_table": "entries", "from_columns": ["b", "a"],
        "to_table": "lookup", "to_columns": ["y", "x"],
    }

    async def run():
        async with standby as client:
            async def verify(code=None, **changes):
                params = {**args, **changes}
                expected = _cli_check(capsys, params, rc=1 if code else 0)
                result = await _call(client, "verify_relationship", **params)
                assert {key: result[key] for key in expected} == expected
                assert result["adoption_scope"] == "standalone" and result["next_step"]
                if code:
                    assert result["code"] == code and result["repair_hint"]
                    assert result["verification_status"] == "pending" and result["adoption"] == "proposed"
                return result

            full = await verify()
            assert full["source_null_rows"] == full["orphan_rows"] == 1
            assert full["target_unique"] and full["target_key_covered"]
            assert full["verification_status"] == "failed" and full["adoption"] == "proposed"
            partial = await verify(from_columns=["a"], to_columns=["x"])
            assert partial["target_unique"] and not partial["target_key_covered"]
            assert partial["adoption"] == "rejected" and "incomplete_target_key" in partial["reasons"]
            dup = await verify(to_table="repeated")
            assert dup["target_duplicate_rows"] == dup["target_null_rows"] == 1
            assert dup["row_count_delta"] == 2 and dup["adoption"] == "rejected"
            empty = await verify(to_table="absent")
            assert empty["verification_status"] == "pending" and empty["target_unique"] is None

            await verify("RELATIONSHIP_TABLE_NOT_FOUND", from_table="no_such_table")
            await verify("RELATIONSHIP_COLUMN_NOT_FOUND", from_columns=["a", "bad"])
            await verify("RELATIONSHIP_TYPE_MISMATCH", from_columns=["a", "label"])
            await verify("RELATIONSHIP_KEY_MISMATCH", from_columns=["a"])
            await verify("INVALID_RELATIONSHIP_COLUMNS", to_columns=["x", "x"])
            await verify("INVALID_RELATIONSHIP_COLUMNS", to_columns=[])
            await verify("DATASOURCE_EMPTY_OR_NOT_FOUND", data_path=str(tmp_path / "missing.duckdb"))
            error = await _call(client, "verify_relationship", **{
                **args, "from_columns": ["a"], "to_table": "broken", "to_columns": ["x"],
            })
            assert error["code"] == "RELATIONSHIP_VERIFICATION_FAILED"
            assert error["verification_status"] == "pending" and error["repair_hint"]
            failure = await _call(client, "suggest_table_roles", data_path=str(db))
            assert failure["code"] == "DATASOURCE_READ_FAILED" and failure["repair_hint"]

    asyncio.run(run())
    assert not (tmp_path / "missing.duckdb").exists()


def test_page_budget_and_bounded_diagnostics(standby, tmp_path, capsys):
    db = tmp_path / "many.duckdb"
    with duckdb.connect(str(db)) as conn:
        columns = ", ".join(f"stage_{n}_port_id INT REFERENCES dim_port(port_id)" for n in range(32))
        conn.execute(f"""
            CREATE TABLE dim_port(port_id INT PRIMARY KEY);
            INSERT INTO dim_port VALUES (1), (2);
            CREATE TABLE fact_routes({columns});
            INSERT INTO fact_routes SELECT {", ".join(["1"] * 32)};
            CREATE TABLE restricted(k ENUM('private-enum', 'other'));
        """)
    args = {"data_path": str(db)}
    profile = _cli(capsys, "profile", str(db))
    expected = profile["candidate_relationships"]

    async def run():
        async with standby as client:
            edges = []
            while True:
                result = await _call(client, "discover_relationships", **args, limit=100, offset=len(edges))
                assert result["candidate_relationship_count"] == len(expected)
                edges.extend(result["candidate_relationships"])
                if result["next_offset"] is None:
                    break
                assert result["candidate_relationships"] and result["next_offset"] == len(edges)
            assert result["offset"] > 0 and edges == expected
            params = {
                **args, "from_table": "fact_routes", "from_columns": ["missing"],
                "to_table": "dim_port", "to_columns": ["port_id"],
            }
            bad = await _call(client, "verify_relationship", **params)
            assert bad["code"] == "RELATIONSHIP_COLUMN_NOT_FOUND"
            assert len(bad["candidates"]) < bad["candidate_count"] == 32
            params.update(from_columns=["stage_0_port_id"], to_table="restricted", to_columns=["k"])
            bad = await _call(client, "verify_relationship", **params)
            assert bad["code"] == "RELATIONSHIP_TYPE_MISMATCH" and bad["repair_hint"]
            for tool in _PAGED:
                for update, code in (
                    ({"offset": -1}, "INVALID_INSPECTION_PAGE"),
                    ({"limit": 101}, "INVALID_INSPECTION_PAGE"),
                    ({"sample_limit": 0}, "PROFILE_FAILED"),
                    ({"data_path": " "}, "DATASOURCE_EMPTY_OR_NOT_FOUND"),
                ):
                    bad = await _call(client, tool, **{**args, **update})
                    assert not bad["ok"] and bad["code"] == code and bad["repair_hint"]
            first = await _call(client, "suggest_table_roles", **args, limit=1)
            last = await _call(client, "suggest_table_roles", **args, offset=first["next_offset"])
            assert first["next_offset"] == 1 and last["next_offset"] is None
            assert [t["name"] for t in first["tables"] + last["tables"]] == [
                t["name"] for t in profile["tables"]
            ]

    asyncio.run(run())


def test_file_discovery_preserves_loaded_workspace(standby, tmp_path, model_yaml_path, warehouse_db):
    files = tmp_path / "other"
    files.mkdir()
    (files / "dim_asset.csv").write_text("asset_id,label\n1,private-token\n2,other\n")
    (files / "fact_jobs.csv").write_text("asset_id,amount\n1,15\n2,25\n1,12\n")
    original = {p: p.read_bytes() for p in files.iterdir()}
    model = model_yaml_path.read_bytes()

    async def run():
        async with standby as client:
            loaded = await _call(
                client, "load_workspace", model_path=str(model_yaml_path), db_path=str(warehouse_db),
            )
            caps = await _caps(client)
            assert caps["loaded"] and caps["catalog_version"] == loaded["catalog_version"]
            assert _TOOLS <= set(caps["datasource_tools"])
            for tool in _PAGED:
                result = await _call(client, tool, data_path=str(files), table="fact_jobs")
                assert result["ok"] and result["source_type"] == "files"
            bad = await _call(client, "suggest_metrics", data_path=str(files), table="fact_job")
            assert bad["code"] == "DATASOURCE_TABLE_NOT_FOUND" and bad["repair_hint"]
            assert "fact_jobs" in bad["candidates"]
            check = await _call(
                client, "verify_relationship", data_path=str(files),
                from_table="fact_jobs", from_columns=["asset_id"],
                to_table="dim_asset", to_columns=["asset_id"],
            )
            assert check["verification_status"] == "passed" and check["adoption"] == "proposed"
            assert await _caps(client) == caps
            inventory = await _call(client, "inspect_datasource", data_path=str(warehouse_db))
            assert inventory["semantic_model"]["matched_table_count"] == loaded["dataset_count"]

    asyncio.run(run())
    assert original == {p: p.read_bytes() for p in files.iterdir()}
    assert model_yaml_path.read_bytes() == model
