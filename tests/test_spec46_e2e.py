"""Spec46 end-to-end acceptance through real MCP tools and offline evidence reads."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastmcp import Client
from opentelemetry import trace
from opentelemetry.trace import INVALID_SPAN_CONTEXT

from metrickite import observability
from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.answer_delivery import LLM_WARNING
from metrickite.runtime.evidence import cell_evidence
from metrickite.runtime.session import SessionStore

import pandas as pd


class _Recorder:
    def __init__(self) -> None:
        self.attributes = {}

    def get_span_context(self):
        return INVALID_SPAN_CONTEXT

    def is_recording(self) -> bool:
        return True

    def set_attribute(self, key, value) -> None:
        self.attributes[key] = value

    def set_status(self, status) -> None:
        pass


def test_spec46_end_to_end_acceptance(model_yaml_path: Path, warehouse_db: Path, tmp_path: Path):
    sessions = tmp_path / "sessions"
    online = _Recorder()
    offline = _Recorder()
    original_get_current_span = observability.trace.get_current_span
    observability.trace.get_current_span = lambda *args, **kwargs: online

    async def run():
        async with Client(create_mcp_server(model_yaml_path, warehouse_db, sessions)) as client:
            current = (await client.call_tool("query_metrics", {
                "metrics": ["gross_sales"],
                "dimensions": ["dim_store.region"],
                "start_date": "2026-07-01",
                "end_date": "2026-08-01",
            })).data
            baseline = (await client.call_tool("query_metrics", {
                "metrics": ["gross_sales"],
                "dimensions": ["dim_store.region"],
                "start_date": "2026-06-01",
                "end_date": "2026-07-01",
                "session_id": current["session_id"],
            })).data
            assert current["ok"] is True and baseline["ok"] is True
            assert current["evidence"]["traceability"] == "metrickite"
            assert current["evidence"]["data_version"].startswith("sha256:")
            assert current["cell_evidence_ids"]["gross_sales"][0] != current["cell_evidence_ids"]["gross_sales"][1]

            compare = (await client.call_tool("compare_periods", {
                "metrics": ["gross_sales"],
                "dimensions": ["dim_store.region"],
                "current_start": "2026-07-01", "current_end": "2026-08-01",
                "baseline_start": "2026-06-01", "baseline_end": "2026-07-01",
                "session_id": current["session_id"],
            })).data
            assert compare["ok"] is True
            compare_cell = (await client.call_tool("get_cell_evidence", {
                "session_id": compare["session_id"],
                "frame_id": compare["frame_id"],
                "evidence_id": compare["cell_evidence_ids"]["gross_sales_abs_change"][0],
                "row": 0,
                "column": "gross_sales_abs_change",
            })).data
            assert compare_cell["calculation"]["parent_frame_ids"] == compare["parent_frame_ids"]

            first_cell = (await client.call_tool("get_cell_evidence", {
                "session_id": current["session_id"],
                "frame_id": current["frame_id"],
                "evidence_id": current["cell_evidence_ids"]["gross_sales"][0],
                "row": 0,
                "column": "gross_sales",
            })).data
            assert first_cell["raw_value"] is not None
            assert first_cell["metric_definition"]["expression"] == "SUM(gross_sales)"

            transform = (await client.call_tool("run_python_transform", {
                "session_id": current["session_id"],
                "inputs": [{
                    "alias": "frame", "session_id": current["session_id"],
                    "frame_id": current["frame_id"], "delivery_mode": "full",
                }],
                "code": "result = frame[['gross_sales']].copy(); result['total'] = [str(frame['gross_sales'].sum())] * len(frame)",
                "authorization": "local-python",
            })).data
            assert transform["ok"] is True
            assert transform["evidence"]["traceability"] == "python_transform"
            assert transform["inputs"][0]["evidence_id"] == current["evidence"]["evidence_id"]

            output = (await client.call_tool("get_frame", {
                "session_id": current["session_id"], "frame_id": transform["frame_id"],
            })).data
            assert output["ok"] is True
            output_cell = (
                await client.call_tool("get_cell_evidence", {
                    "session_id": current["session_id"], "frame_id": transform["frame_id"],
                    "evidence_id": output["cell_evidence_ids"]["total"][0],
                    "row": 0, "column": "total",
                })
            ).data
            assert output_cell["calculation"]["parent_frame_ids"] == [current["frame_id"]]
            assert output_cell["calculation"]["business_scope"]["inputs"][0]["evidence_id"] == (
                current["evidence"]["evidence_id"]
            )

            for parent in (current, transform):
                report = (await client.call_tool("export_cell_evidence", {
                    "session_id": current["session_id"], "frame_id": parent["frame_id"], "rows": [0],
                })).data
                assert report["ok"] is True

            verified = (await client.call_tool("render_number_delivery", {
                "numbers": [
                    {
                        "token": "{base}", "raw_value": str(first_cell["raw_value"]),
                        "display_value": str(first_cell["raw_value"]), "unit": "元",
                        "source": "metrickite", "evidence_id": current["cell_evidence_ids"]["gross_sales"][0],
                        "session_id": current["session_id"], "frame_id": current["frame_id"],
                        "row_coordinate": 0, "column": "gross_sales",
                    },
                    {
                        "token": "{derived}", "raw_value": output_cell["raw_value"], "display_value": output_cell["raw_value"], "unit": "元",
                        "source": "python_transform", "evidence_id": output_cell["cell_evidence_id"],
                        "session_id": current["session_id"], "frame_id": transform["frame_id"],
                        "row_coordinate": 0, "column": "total",
                    },
                ],
                "template": "基础金额 {base}，加工结果 {derived}",
                "mode": "normal",
            })).data
            assert verified["ok"] is True
            assert [item["evidence_binding"] for item in verified["numbers"]] == ["verified", "verified"]
            assert verified["delivery_checks"]["delivery_verified"] is True
            assert verified["delivery_review"]["langfuse_attributes"]["metrickite.delivery_verified"] is True
            assert verified["delivery_review"]["lookup"]["by_answer_id"].startswith("metrickite.answer_id=")
            assert online.attributes["metrickite.delivery_verified"] is True

            mismatched = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{wrong}", "raw_value": "8888", "display_value": "8,888",
                    "source": "python_transform", "evidence_id": output_cell["cell_evidence_id"],
                    "session_id": current["session_id"], "frame_id": transform["frame_id"],
                    "row_coordinate": 0, "column": "total",
                }],
                "template": "加工结果 {wrong}", "mode": "normal",
            })).data
            assert mismatched["numbers"][0]["source"] == "llm"
            assert mismatched["numbers"][0]["source_gap"] == {
                "field": "raw_value", "kind": "value_mismatch",
            }
            assert "不负责其数据准确性" in mismatched["text"]
            assert mismatched["delivery_checks"]["delivery_verified"] is False

            strict = (await client.call_tool("render_number_delivery", {
                "numbers": [{"raw_value": "999", "source": "llm"}],
                "template": "估算 {n}",
                "mode": "strict",
            })).data
            assert strict["ok"] is False and strict["code"] == "UNVERIFIED_NUMBER_FORBIDDEN"

            session_id, frame_id = current["session_id"], current["frame_id"]
            expected_evidence_id = current["evidence"]["evidence_id"]
            expected_data_version = current["evidence"]["data_version"]

        assert online.attributes["metrickite.session_id"] == session_id
        assert online.attributes["metrickite.frame_id"] == transform["frame_id"]
        assert online.attributes["metrickite.metrics"] == ["gross_sales"]
        assert online.attributes["metrickite.traceability"] == "python_transform"
        assert online.attributes["metrickite.evidence_id"] == transform["evidence"]["evidence_id"]
        assert online.attributes["metrickite.answer_id"]
        assert online.attributes["metrickite.delivery_verified"] is False

        observability.trace.get_current_span = lambda *args, **kwargs: offline
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            offline_frame = (await client.call_tool("get_frame", {
                "session_id": session_id, "frame_id": frame_id,
            })).data
            assert offline_frame["ok"] is True
            assert offline_frame["evidence"]["evidence_id"] == expected_evidence_id
        assert offline.attributes["metrickite.evidence_id"] == expected_evidence_id

    asyncio.run(run())
    observability.trace.get_current_span = original_get_current_span
