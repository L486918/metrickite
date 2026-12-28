"""Offline cell evidence reports and verified number links."""

import asyncio
import hashlib

from fastmcp import Client
import pandas as pd

from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.evidence import cell_evidence
from metrickite.runtime.session import SessionStore
from tests.integration.test_mcp_get_frame import MODEL


def test_export_report_links_and_offline_lineage(tmp_path):
    sessions = tmp_path / "sessions"
    store = SessionStore(sessions)
    meta = store.save_frame(
        "analysis",
        pd.DataFrame({"item.i_brand": ["<brand>&\""], "amount": [12.50]}),
        operation="query_metrics",
        catalog_version="catalog-1",
        query={"metrics": ["amount"], "dimensions": ["item.i_brand"]},
        business_scope={"metrics": {"amount": {"expression": "SUM(amount)", "unit": "元"}}},
        compiled_sql="SELECT SUM(amount) FROM ledger",
    )
    saved, saved_meta = store.load_frame("analysis", meta["frame_id"], preserve_decimal=True)
    cell_id = cell_evidence(saved_meta, saved, 0, "amount")["cell_evidence_id"]
    numbers = [{
        "token": "{amount}", "raw_value": "12.50", "display_value": "12.50",
        "source": "metrickite", "evidence_id": cell_id,
        "session_id": "analysis", "frame_id": meta["frame_id"],
        "row_coordinate": 0, "column": "amount",
    }]

    async def run():
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            report = (await client.call_tool("export_cell_evidence", {
                "session_id": "analysis", "frame_id": meta["frame_id"], "rows": [0],
            })).data
            assert report["ok"] and report["row_count"] == 1 and report["cell_count"] == 2
            assert report["evidence"]["evidence_id"] == meta["evidence_id"]
            document_path = tmp_path / "sessions" / report["report_file"]
            document = document_path.read_text(encoding="utf-8")
            assert report["sha256"] == hashlib.sha256(document_path.read_bytes()).hexdigest()
            assert "<brand>&\"" not in document and "&lt;brand&gt;&amp;&quot;" in document
            assert f'id="cell-{cell_id}"' in document
            assert "SUM(amount)" in document and "SELECT SUM(amount) FROM ledger" in document

            delivered = (await client.call_tool("render_number_delivery", {
                "numbers": numbers, "template": "金额为 {amount}", "mode": "strict",
            })).data
            item = delivered["numbers"][0]
            expected = f"{document_path.resolve()}#cell-{cell_id}"
            assert item["evidence_link"] == expected
            assert delivered["text"] == f"金额为 [12.50]({expected})"
            assert delivered["delivery_checks"]["delivery_verified"] is True

            document_path.unlink()
            missing = (await client.call_tool("render_number_delivery", {
                "numbers": numbers, "template": "金额为 {amount}", "mode": "strict",
            })).data
            assert missing["text"] == "金额为 12.50"
            assert missing["numbers"][0]["evidence_link"] is None

            for bad_rows, code in [
                ([], "INVALID_EVIDENCE_ROWS"), ([1], "INVALID_EVIDENCE_ROWS"),
                ([0, 0], "INVALID_EVIDENCE_ROWS"), ([True], "INVALID_EVIDENCE_ROWS"),
            ]:
                error = (await client.call_tool("export_cell_evidence", {
                    "session_id": "analysis", "frame_id": meta["frame_id"], "rows": bad_rows,
                })).data
                assert error["code"] == code

    asyncio.run(run())


def test_report_rejects_invalid_paths_without_creating_store(tmp_path):
    async def run():
        sessions = tmp_path / "missing"
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            result = (await client.call_tool("export_cell_evidence", {
                "session_id": "../", "frame_id": "f_001",
            })).data
            assert result["code"] == "INVALID_SESSION_ID"
            assert not sessions.exists()

    asyncio.run(run())


def test_real_query_exports_linked_numbers_without_database(tmp_path):
    import duckdb

    model = tmp_path / "model.yaml"
    model.write_text(MODEL)
    database = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("CREATE TABLE ledger AS SELECT 'A' AS account, 12.50::DECIMAL(10, 2) AS credit")
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, database, sessions)) as client:
            query = (await client.call_tool("query_metrics", {
                "metrics": ["receipts"], "dimensions": ["ledger.account"],
            })).data
            assert query["ok"] and query["row_count"] == 1
            cell_id = query["cell_evidence_ids"]["receipts"][0]
            report = (await client.call_tool("export_cell_evidence", {
                "session_id": query["session_id"], "frame_id": query["frame_id"], "rows": [0],
            })).data
            assert report["ok"]
        database.unlink()
        model.unlink()
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            delivered = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{receipts}", "raw_value": "12.50", "display_value": "12.50",
                    "source": "metrickite", "evidence_id": cell_id,
                    "session_id": query["session_id"], "frame_id": query["frame_id"],
                    "row_coordinate": 0, "column": "receipts",
                }],
                "template": "| 账户 | 收款 |\n|---|---:|\n| A | {receipts} |", "mode": "strict",
            })).data
            assert delivered["delivery_checks"]["delivery_verified"] is True
            assert f"[12.50]({report['report_path']}#cell-{cell_id})" in delivered["text"]

    asyncio.run(run())


def test_compare_top_n_has_direct_parent_cells_and_one_step_delivery(tmp_path):
    import duckdb

    model = tmp_path / "model.yaml"
    model.write_text(MODEL)
    database = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("""
            CREATE TABLE ledger AS SELECT * FROM (VALUES
                ('A', DATE '2023-01-01', 10.00::DECIMAL(10, 2)),
                ('A', DATE '2024-01-01', 15.00::DECIMAL(10, 2)),
                ('B', DATE '2023-01-01', 30.00::DECIMAL(10, 2)),
                ('B', DATE '2024-01-01', 10.00::DECIMAL(10, 2)),
                ('C', DATE '2023-01-01', 20.00::DECIMAL(10, 2)),
                ('C', DATE '2024-01-01', 25.00::DECIMAL(10, 2))
            ) AS entries(account, booked_on, credit)
        """)
    sessions = tmp_path / "sessions"

    async def run():
        async with Client(create_mcp_server(model, database, sessions)) as client:
            result = (await client.call_tool("compare_periods", {
                "metrics": ["receipts"], "dimensions": ["ledger.account"],
                "current_start": "2024-01-01", "current_end": "2025-01-01",
                "baseline_start": "2023-01-01", "baseline_end": "2024-01-01",
                "order_by": [
                    {"field": "receipts_abs_change", "direction": "desc"},
                    {"field": "ledger.account", "direction": "desc"},
                ],
                "limit": 2, "session_id": "comparison",
            })).data
            assert result["ok"] is True
            assert [row["ledger.account"] for row in result["rows"]] == ["C", "A"]
            assert result["limit_truncated"] is True
            current_id, baseline_id = result["parent_frame_ids"]
            change = (await client.call_tool("get_cell_evidence", {
                "session_id": "comparison", "frame_id": result["frame_id"],
                "evidence_id": result["cell_evidence_ids"]["receipts_abs_change"][0],
                "row": 0, "column": "receipts_abs_change",
            })).data
            assert float(change["raw_value"]) == 5.0
            assert "999999" not in str(change["raw_value"])
            assert "当期 receipts - 基期 receipts" in change["calculation"]["expression"]
            assert [item["frame_id"] for item in change["calculation"]["input_cells"]] == [
                current_id, baseline_id,
            ]
            assert all(item["cell_evidence_id"].startswith("ev_") for item in change["calculation"]["input_cells"])

            relative = (await client.call_tool("get_cell_evidence", {
                "session_id": "comparison", "frame_id": result["frame_id"],
                "evidence_id": result["cell_evidence_ids"]["receipts_rel_change"][0],
                "row": 0, "column": "receipts_rel_change",
            })).data
            assert float(relative["raw_value"]) == 0.25
            assert len(relative["calculation"]["input_cells"]) == 2

            delivered = (await client.call_tool("deliver_frame_numbers", {
                "session_id": "comparison", "frame_id": result["frame_id"], "rows": [0],
                "numbers": [
                    {"token": "{base}", "row": 0, "column": "receipts_baseline", "display_format": "amount"},
                    {"token": "{current}", "row": 0, "column": "receipts_current", "display_format": "amount"},
                    {"token": "{change}", "row": 0, "column": "receipts_abs_change", "display_format": "signed_amount"},
                    {"token": "{relative}", "row": 0, "column": "receipts_rel_change", "display_format": "signed_percent"},
                ],
                "template": "基期 {base}，当期 {current}，差额 {change}，增长率 {relative}",
            })).data
            assert delivered["ok"] is True
            assert delivered["delivery_checks"]["delivery_verified"] is True
            assert delivered["delivery_checks"]["html_links_complete"] is True
            assert delivered["text"].count("](file") == 0
            assert delivered["text"].count("#cell-ev_") == 4
            assert "{[" not in delivered["text"]
            assert "基期 [20.00](" in delivered["text"]
            assert "差额 [+5.00](" in delivered["text"]
            assert "增长率 [+25.00%](" in delivered["text"]
            assert "[打开 HTML 证据报告](" in delivered["text"]
            assert "session=comparison" in delivered["text"]
            assert f"evidence={result['evidence']['evidence_id']}" in delivered["text"]
            assert delivered["report"]["report_path"].endswith(".html")
            document = open(delivered["report"]["report_path"], encoding="utf-8").read()
            assert "直接输入单元格" in document
            assert 'id="cell-ev_' in document
            assert "当期 receipts - 基期 receipts" in document

            wrong = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{wrong}", "raw_value": "999", "display_value": "999",
                    "source": "metrickite", "evidence_id": result["cell_evidence_ids"]["receipts_abs_change"][0],
                    "session_id": "comparison", "frame_id": result["frame_id"],
                    "row_coordinate": 0, "column": "receipts_abs_change",
                }],
                "template": "差额 {wrong}", "mode": "normal",
            })).data
            assert wrong["numbers"][0]["source"] == "llm"
            assert wrong["numbers"][0]["source_gap"]["kind"] == "value_mismatch"
            assert "不负责其数据准确性" in wrong["text"]

        database.unlink()
        model.unlink()
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            offline = (await client.call_tool("get_cell_evidence", {
                "session_id": "comparison", "frame_id": result["frame_id"],
                "evidence_id": result["cell_evidence_ids"]["receipts_abs_change"][0],
                "row": 0, "column": "receipts_abs_change",
            })).data
            assert offline["calculation"]["input_cells"] == change["calculation"]["input_cells"]

    asyncio.run(run())


def test_braced_and_bare_tokens_produce_actual_table_links(tmp_path):
    sessions = tmp_path / "sessions"
    frame = SessionStore(sessions).save_frame(
        "analysis", pd.DataFrame({"amount": [12.5]}),
        operation="query_metrics", catalog_version="catalog", limit_truncated=False,
    )

    async def run():
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            delivered = (await client.call_tool("deliver_frame_numbers", {
                "session_id": "analysis", "frame_id": frame["frame_id"], "rows": [0],
                "numbers": [{"token": "{amount}", "row": 0, "column": "amount", "display_format": "amount"}],
                "template": "| 金额 |\n|---:|\n| {amount} |",
            })).data
            assert delivered["ok"] is True
            assert "| [12.50](" in delivered["text"]
            assert "{[" not in delivered["text"]
            assert delivered["delivery_checks"]["delivery_verified"] is True

            table = (await client.call_tool("deliver_frame_numbers", {
                "session_id": "analysis", "frame_id": frame["frame_id"], "rows": [0],
                "numbers": [{"token": "{amount}", "row": 0, "column": "amount"}],
                "template": "", "output_format": "table",
            })).data
            assert table["ok"] is True
            assert table["table"]["rows"][0]["display_link"].startswith("[12.5](")
            assert table["delivery_checks"]["delivery_verified"] is True

            duplicate = (await client.call_tool("deliver_frame_numbers", {
                "session_id": "analysis", "frame_id": frame["frame_id"], "rows": [0],
                "numbers": [{"token": "{n}", "row": 0, "column": "amount"}],
                "template": "{n} {n}",
            })).data
            assert duplicate["ok"] is False and duplicate["code"] == "DUPLICATE_DELIVERY_TOKEN"
            assert "Never reuse {n}" in duplicate["repair_hint"]

            duplicate_number = (await client.call_tool("deliver_frame_numbers", {
                "session_id": "analysis", "frame_id": frame["frame_id"], "rows": [0],
                "numbers": [
                    {"token": "{amount}", "row": 0, "column": "amount"},
                    {"token": "{amount}", "row": 0, "column": "amount"},
                ],
                "template": "{amount}",
            })).data
            assert duplicate_number["code"] == "DUPLICATE_DELIVERY_TOKEN"

    asyncio.run(run())


def test_compare_top_n_does_not_inherit_default_parent_limit(tmp_path):
    import duckdb

    model = tmp_path / "model.yaml"
    model.write_text(MODEL)
    database = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("""
            CREATE TABLE ledger AS
            SELECT printf('A%04d', i) AS account, DATE '2023-01-01' AS booked_on,
                   10.00::DECIMAL(10, 2) AS credit FROM range(1000) entries(i);
            INSERT INTO ledger
            SELECT account, DATE '2024-01-01', 11.00::DECIMAL(10, 2) FROM ledger;
            INSERT INTO ledger VALUES
                ('Z_LAST', DATE '2023-01-01', 10.00::DECIMAL(10, 2)),
                ('Z_LAST', DATE '2024-01-01', 1000.00::DECIMAL(10, 2));
        """)

    async def run():
        async with Client(create_mcp_server(model, database, tmp_path / "sessions")) as client:
            result = (await client.call_tool("compare_periods", {
                "metrics": ["receipts"], "dimensions": ["ledger.account"],
                "current_start": "2024-01-01", "current_end": "2025-01-01",
                "baseline_start": "2023-01-01", "baseline_end": "2024-01-01",
                "order_by": [{"field": "receipts_abs_change", "direction": "desc"}],
                "limit": 1, "session_id": "many_groups",
            })).data
            assert result["ok"] is True
            assert result["rows"][0]["ledger.account"] == "Z_LAST"
            assert float(result["rows"][0]["receipts_abs_change"]) == 990.0
            assert result["business_scope"]["comparison"]["parent_frames_complete"] is True
            assert result["business_scope"]["comparison"]["parent_candidate_limit"] == 10000
            parents = [(await client.call_tool("get_frame", {
                "session_id": "many_groups", "frame_id": frame_id, "delivery_mode": "preview",
            })).data for frame_id in result["parent_frame_ids"]]
            assert [parent["row_count"] for parent in parents] == [1001, 1001]

    asyncio.run(run())
