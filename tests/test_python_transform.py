"""Explicitly authorized Python transform lineage over verified saved frames."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

from fastmcp import Client
import pandas as pd

from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.session import SessionStore


def _save(root: Path, values: list[int]):
    return SessionStore(root).save_frame(
        "analysis",
        pd.DataFrame({"amount": [Decimal(f"{value}.25") for value in values]}),
        operation="query_metrics",
        catalog_version="old",
        limit_truncated=False,
    )


async def _call(client: Client, **kwargs):
    return (await client.call_tool("run_python_transform", kwargs)).data


def test_transform_success_lineage_and_rejects_unsafe_paths(tmp_path: Path):
    root = tmp_path / "sessions"
    frame = _save(root, [1, 2, 3])

    async def run():
        async with Client(create_mcp_server(sessions_dir=root)) as client:
            unauthorized = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "session_id": "analysis", "frame_id": frame["frame_id"], "delivery_mode": "full"}],
                code="result = pd.DataFrame({'x':[1]})",
                authorization="wrong",
            )
            assert unauthorized["code"] == "TRANSFORM_NOT_AUTHORIZED"

            preview = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "frame_id": frame["frame_id"], "delivery_mode": "preview"}],
                code="result = pd.DataFrame({'x':[1]})",
                authorization="local-python",
            )
            assert preview["code"] == "TRANSFORM_PREVIEW_REJECTED"

            unsafe = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "frame_id": frame["frame_id"], "delivery_mode": "full"}],
                code="import os\nresult = pd.DataFrame({'x':[1]})",
                authorization="local-python",
            )
            assert unsafe["code"] == "INVALID_TRANSFORM_CODE"

            result = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "session_id": "analysis", "frame_id": frame["frame_id"], "delivery_mode": "full"}],
                code="result = pd.DataFrame({'total':[float(a['amount'].sum())]})",
                params={"scale": 1},
                authorization="local-python",
            )
            assert result["ok"] is True
            assert result["evidence"]["traceability"] == "python_transform"
            assert result["execution"]["code_hash"].startswith("sha256:")
            assert result["inputs"][0]["evidence_id"] == frame["evidence_id"]
            assert result["inputs"][0]["content_hash"].startswith("sha256:")

        async with Client(create_mcp_server(sessions_dir=root)) as client:
            output = (
                await client.call_tool("get_frame", {
                    "session_id": "analysis", "frame_id": result["frame_id"],
                })
            ).data
            assert output["evidence"]["traceability"] == "python_transform"
            cell = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": "analysis", "frame_id": result["frame_id"],
                    "evidence_id": output["cell_evidence_ids"]["total"][0],
                    "row": 0, "column": "total",
                })
            ).data
            assert cell["calculation"]["parent_frame_ids"] == [frame["frame_id"]]
            assert cell["calculation"]["business_scope"]["inputs"][0]["evidence_id"] == frame["evidence_id"]
            assert cell["calculation"]["business_scope"]["code_hash"].startswith("sha256:")
            assert cell["calculation"]["operator"] == "python_transform"
            assert cell["calculation"]["expression"].startswith("受控 Python 转换")
            assert len(cell["calculation"]["input_cells"]) == 3
            assert {item["frame_id"] for item in cell["calculation"]["input_cells"]} == {frame["frame_id"]}
            assert {item["raw_value"] for item in cell["calculation"]["input_cells"]} == {
                "1.25", "2.25", "3.25",
            }
            assert all(
                item["cell_evidence_id"].startswith("ev_")
                for item in cell["calculation"]["input_cells"]
            )

            report = (await client.call_tool("export_cell_evidence", {
                "session_id": "analysis", "frame_id": result["frame_id"], "rows": [0],
            })).data
            document = Path(report["report_path"]).read_text(encoding="utf-8")
            assert "受控 Python 转换" in document
            assert "直接输入单元格" in document

    asyncio.run(run())


def test_failed_empty_and_tampered_inputs_do_not_publish(tmp_path: Path):
    root = tmp_path / "sessions"
    frame = _save(root, [1])

    async def run():
        async with Client(create_mcp_server(sessions_dir=root)) as client:
            failed = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "frame_id": frame["frame_id"], "delivery_mode": "full"}],
                code="result = pd.DataFrame()",
                authorization="local-python",
            )
            assert failed["ok"] is False and failed["code"] == "TRANSFORM_FAILED"

            missing = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "frame_id": "missing", "delivery_mode": "full"}],
                code="result = pd.DataFrame({'x':[1]})",
                authorization="local-python",
            )
            assert missing["code"] == "FRAME_NOT_FOUND"

        parquet = root / "analysis" / f"{frame['frame_id']}.parquet"
        pd.DataFrame({"amount": [999.25]}).to_parquet(parquet)
        async with Client(create_mcp_server(sessions_dir=root)) as client:
            tampered = await _call(
                client,
                session_id="analysis",
                inputs=[{"alias": "a", "frame_id": frame["frame_id"], "delivery_mode": "full"}],
                code="result = pd.DataFrame({'x':[1]})",
                authorization="local-python",
            )
            assert tampered["code"] == "FRAME_EVIDENCE_MISMATCH"
            assert not list((root / "analysis").glob("f_002.meta.json"))

    asyncio.run(run())
