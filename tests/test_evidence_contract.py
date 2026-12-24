"""Real MCP acceptance tests for frame evidence identity and integrity."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from fastmcp import Client

from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.session import SessionStore

import pandas as pd


async def _query(client: Client, **overrides):
    args = {
        "metrics": ["receipts"],
        "dimensions": ["ledger.account"],
        "order_by": [
            {"field": "receipts", "direction": "desc"},
            {"field": "ledger.account"},
        ],
        **overrides,
    }
    return (await client.call_tool("query_metrics", args)).data


def _write_workspace(tmp_path: Path) -> tuple[Path, Path]:
    model = tmp_path / "model.yaml"
    db = tmp_path / "ledger.duckdb"
    model.write_text(
        """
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
""",
        encoding="utf-8",
    )
    import duckdb

    with duckdb.connect(str(db)) as conn:
        conn.execute(
            """
            CREATE TABLE ledger (account INTEGER, booked_on DATE, credit DECIMAL(30, 3));
            INSERT INTO ledger VALUES
              (1, DATE '2023-06-01', 10.005),
              (2, DATE '2023-06-01', 10.005),
              (3, DATE '2023-06-01', 20.000);
            """
        )
    return model, db


def test_new_semantic_evidence_survives_offline_read(tmp_path: Path):
    model, db = _write_workspace(tmp_path)
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, db, sessions)) as client:
            result = await _query(client)
            assert result["ok"] is True
            evidence = result["evidence"]
            assert evidence["traceability"] == "metrickite"
            assert evidence["evidence_contract_version"] == "1"
            assert evidence["verified_at_read"] is True
            assert evidence["evidence_complete"] is True
            assert evidence["evidence_gaps"] == []
            assert evidence["data_version"].startswith("sha256:")
            assert evidence["content_hash"].startswith("sha256:")
            assert evidence["metadata_hash"].startswith("sha256:")
            assert result["citation"].startswith(
                f"session={result['session_id']} / frame={result['frame_id']}"
            )

            listing = (await client.call_tool("inspect_session", {"session_id": result["session_id"]})).data
            assert listing["frames"][0]["evidence_id"] == evidence["evidence_id"]
            assert listing["frames"][0]["evidence_complete"] is True

        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            detail = (
                await client.call_tool("inspect_session", {
                    "session_id": result["session_id"], "frame_id": result["frame_id"],
                })
            ).data
            assert detail["evidence"] == evidence
            offline = (
                await client.call_tool("get_frame", {
                    "session_id": result["session_id"], "frame_id": result["frame_id"],
                })
            ).data
            assert offline["evidence"]["evidence_id"] == evidence["evidence_id"]
            assert offline["citation"] == detail["citation"]

    asyncio.run(run())


def test_tampered_content_is_rejected_before_delivery(tmp_path: Path):
    model, db = _write_workspace(tmp_path)
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, db, sessions)) as client:
            result = await _query(client)
            assert result["ok"] is True
        parquet = sessions / result["session_id"] / f"{result['frame_id']}.parquet"
        pd.DataFrame({"account": [1, 2, 3], "credit": [999.0, 999.0, 999.0]}).to_parquet(parquet)
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            error = (
                await client.call_tool("get_frame", {
                    "session_id": result["session_id"], "frame_id": result["frame_id"],
                })
            ).data
            assert error["ok"] is False and error["code"] == "FRAME_EVIDENCE_MISMATCH"

    asyncio.run(run())


def test_memory_and_legacy_frames_never_fake_versions(tmp_path: Path):
    sessions = tmp_path / "sessions"
    store = SessionStore(sessions)
    legacy = store.save_frame(
        "legacy",
        pd.DataFrame({"id": [1], "amount": [2.0]}),
        operation="query_metrics",
        catalog_version="old",
        limit_truncated=False,
    )
    meta_path = sessions / "legacy" / f"{legacy['frame_id']}.meta.json"
    meta = json.loads(meta_path.read_text())
    for field in ("evidence_id", "evidence_contract_version", "metadata_hash", "traceability"):
        meta.pop(field)
    meta_path.write_text(json.dumps(meta))

    async def run():
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            memory = (await client.call_tool("query_metrics", {"metrics": ["receipts"]})).data
            assert memory["ok"] is False and memory["code"] == "NO_MODEL_LOADED"

            frame = (
                await client.call_tool("get_frame", {
                    "session_id": "legacy", "frame_id": legacy["frame_id"],
                })
            ).data
            assert frame["evidence"]["data_version"] == "unknown"
            assert [gap["field"] for gap in frame["evidence"]["evidence_gaps"]] == [
                "evidence_contract_version", "evidence_id", "metadata_hash", "traceability",
            ]
            assert frame["evidence"]["verified_at_read"] is True

    asyncio.run(run())


def test_unknown_data_version_stays_explicit(tmp_path: Path):
    sessions = tmp_path / "sessions"
    store = SessionStore(sessions)
    frame_meta = store.save_frame(
        "memory-like",
        pd.DataFrame({"id": [1]}),
        operation="query_metrics",
        catalog_version="old",
        limit_truncated=False,
    )
    assert frame_meta["data_version"] == "unknown"

    async def run():
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            result = (
                await client.call_tool("get_frame", {
                    "session_id": "memory-like", "frame_id": frame_meta["frame_id"],
                })
            ).data
            assert result["evidence"]["data_version"] == "unknown"
            assert result["evidence"]["evidence_gaps"] == []
            assert result["evidence"]["evidence_complete"] is True

    asyncio.run(run())


def test_same_amount_cells_have_distinct_lookup_ids(tmp_path: Path):
    model, db = _write_workspace(tmp_path)
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, db, sessions)) as client:
            result = await _query(client)
            assert result["ok"] is True
            assert result["cell_evidence_ids"]["receipts"][0] != result["cell_evidence_ids"]["receipts"][1]

            first = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": result["session_id"],
                    "frame_id": result["frame_id"],
                    "evidence_id": result["cell_evidence_ids"]["receipts"][0],
                    "row": 0,
                    "column": "receipts",
                })
            ).data
            second = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": result["session_id"],
                    "frame_id": result["frame_id"],
                    "evidence_id": result["cell_evidence_ids"]["receipts"][1],
                    "row": 1,
                    "column": "receipts",
                })
            ).data
            values = [first["raw_value"], second["raw_value"]]
            assert values == ["10.005", "10.005"] or values == ["20.000", "10.005"]
            assert first["cell_evidence_id"] != second["cell_evidence_id"]
            assert first["row_coordinate"]["value"] == 0
            assert second["row_coordinate"]["value"] == 1
            assert first["metric_definition"]["expression"] == "SUM(credit)"
            assert "sum(base.credit)" in first["calculation"]["compiled_sql"].lower()

        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            bad = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": result["session_id"],
                    "frame_id": result["frame_id"],
                    "evidence_id": result["cell_evidence_ids"]["receipts"][0],
                    "row": 1,
                    "column": "receipts",
                })
            ).data
            assert bad["ok"] is False and bad["code"] == "EVIDENCE_ID_MISMATCH"

    asyncio.run(run())


def test_analysis_cells_keep_parent_and_rule_context(tmp_path: Path):
    model, db = _write_workspace(tmp_path)
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, db, sessions)) as client:
            compare = (await client.call_tool("compare_periods", {
                "metrics": ["receipts"],
                "current_start": "2023-01-01", "current_end": "2024-01-01",
                "baseline_start": "2022-01-01", "baseline_end": "2023-01-01",
                "session_id": "compare",
            })).data
            breakdown = (await client.call_tool("breakdown_contribution", {
                "metric": "receipts",
                "current_start": "2023-01-01", "current_end": "2024-01-01",
                "baseline_start": "2022-01-01", "baseline_end": "2023-01-01",
                "by_dimension": "ledger.account", "session_id": "breakdown",
            })).data
            assert compare["ok"] is True
            assert breakdown["ok"] is True

        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            compare_evidence = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": "compare", "frame_id": compare["frame_id"],
                    "evidence_id": compare["cell_evidence_ids"]["receipts_abs_change"][0],
                    "row": 0, "column": "receipts_abs_change",
                })
            ).data
            assert compare_evidence["calculation"]["parent_frame_ids"] == [
                compare["parent_frame_ids"][0], compare["parent_frame_ids"][1],
            ]
            assert compare_evidence["calculation"]["operation"] == "compare_periods"

            breakdown_evidence = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": "breakdown", "frame_id": breakdown["frame_id"],
                    "evidence_id": breakdown["cell_evidence_ids"]["contribution_share"][0],
                    "row": 0, "column": "contribution_share",
                })
            ).data
            assert breakdown_evidence["calculation"]["parent_frame_ids"] == [
                breakdown["parent_frame_ids"][0], breakdown["parent_frame_ids"][1],
            ]
            assert breakdown_evidence["calculation"]["operation"] == "breakdown_contribution"
            assert breakdown_evidence["calculation"]["summary"]["method"] == "additive"
            assert breakdown_evidence["calculation"]["operator"] == "breakdown_contribution"
            assert "delta / total_delta" in breakdown_evidence["calculation"]["expression"]
            input_cells = breakdown_evidence["calculation"]["input_cells"]
            assert 2 <= len(input_cells) <= 4
            assert {
                item["column"] for item in input_cells
            } == {"ledger.account", "receipts"}
            assert all(
                item["cell_evidence_id"].startswith("ev_")
                for item in input_cells
            )

    asyncio.run(run())
