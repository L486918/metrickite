"""Structured number delivery and mandatory source warnings."""

from __future__ import annotations

import pytest
from pathlib import Path

from metrickite.errors import StructuredQueryError
from metrickite.runtime.answer_delivery import LLM_WARNING, render_number_answer, render_number_table


def test_metric_number_has_evidence_without_warning():
    result = render_number_answer(
        [{"token":"{n}","raw_value":"10.005","display_value":"10.01","unit":"元","source":"metrickite","evidence_id":"ev_1","row_coordinate":{"value":0},"column":"receipts"}],
        template="金额是 {n}。",
    )
    item = result["numbers"][0]
    assert item["warning"] is None
    assert result["text"] == "金额是 10.01。"
    assert result["delivery_checks"]["metrickite_count"] == 1


def test_llm_and_missing_sources_get_adjacent_warning():
    result = render_number_answer(
        [
            {"token":"{a}","raw_value":"1","source":"llm"},
            {"token":"{b}","raw_value":"2"},
            {"token":"{c}","raw_value":"3","source":"python_transform","evidence_id":"py_1"},
        ],
        template="A={a} B={b} C={c}",
    )
    assert result["numbers"][0]["warning"] == LLM_WARNING
    assert result["numbers"][1]["source_gap"]["kind"] == "missing_field"
    assert result["numbers"][1]["warning_detail"] == "来源缺失，已按大模型生成处理。"
    assert result["numbers"][2]["source"] == "python_transform"
    assert result["text"] == "A=1（该数字由大模型生成，MetricKite 未参与计算，不负责其数据准确性。） B=2（该数字由大模型生成，MetricKite 未参与计算，不负责其数据准确性。） C=3"


def test_python_transform_requires_registered_evidence():
    result = render_number_answer(
        [{"raw_value": "7", "source": "python_transform"}],
        template="{n}",
    )
    assert result["numbers"][0]["source"] == "llm"
    assert result["numbers"][0]["source_gap"]["field"] == "evidence_id"


def test_strict_mode_rejects_unverified_numbers():
    with pytest.raises(StructuredQueryError) as exc:
        render_number_answer([{"token":"{n}","raw_value":"1","source":"llm"}], template="{n}", mode="strict")
    assert exc.value.code == "UNVERIFIED_NUMBER_FORBIDDEN"


def test_table_and_text_share_manifest():
    items = [{"token":"{n}","raw_value":"2","source":"llm"}]
    table = render_number_table(items, mode="normal")
    assert table["numbers"] == render_number_answer(items, template="", mode="normal")["numbers"]
    assert table["table"]["rows"][0]["warning"] == LLM_WARNING
    assert table["delivery_checks"]["warnings_complete"] is True


def test_mcp_render_number_delivery():
    import asyncio
    import pandas as pd
    from pathlib import Path
    import tempfile

    from fastmcp import Client

    from metrickite.mcp_server.server import create_mcp_server

    async def run():
        with tempfile.TemporaryDirectory() as directory:
            async with Client(create_mcp_server(sessions_dir=Path(directory) / "sessions")) as client:
                result = (await client.call_tool("render_number_delivery", {
                    "numbers": [
                        {"token": "{good}", "raw_value": "1", "display_value": "1.00", "source": "metrickite", "evidence_id": "ev_1"},
                        {"token": "{bad}", "raw_value": "2", "source": "llm"},
                    ],
                    "template": "good={good} bad={bad}",
                    "mode": "normal",
                })).data
                assert result["ok"] is True
                assert "该数字由大模型生成" in result["text"]
                assert result["delivery_checks"]["warnings_complete"] is True

                strict = (await client.call_tool("render_number_delivery", {
                    "numbers": [{"token": "{bad}", "raw_value": "2", "source": "llm"}],
                    "template": "{bad}",
                    "mode": "strict",
                })).data
                assert strict["ok"] is False and strict["code"] == "UNVERIFIED_NUMBER_FORBIDDEN"

    asyncio.run(run())


def test_real_delivery_binding_review_and_span_attributes(tmp_path):
    import asyncio
    import pandas as pd

    from fastmcp import Client
    from opentelemetry.trace import INVALID_SPAN_CONTEXT

    from metrickite import observability
    from metrickite.mcp_server.server import create_mcp_server
    from metrickite.runtime.evidence import cell_evidence
    from metrickite.runtime.session import SessionStore

    class Recorder:
        def __init__(self):
            self.attributes = {}

        def get_span_context(self):
            return INVALID_SPAN_CONTEXT

        def is_recording(self):
            return True

        def set_attribute(self, key, value):
            self.attributes[key] = value

        def set_status(self, status):
            pass

    root = tmp_path / "sessions"
    frame = SessionStore(root).save_frame(
        "analysis",
        pd.DataFrame({"amount": [12.5]}),
        operation="query_metrics",
        catalog_version="cat_1",
        limit_truncated=False,
    )

    store = SessionStore(root)
    df, meta = store.load_frame("analysis", frame["frame_id"], preserve_decimal=True)
    cell_id = cell_evidence(meta, df, 0, "amount")["cell_evidence_id"]

    async def run():
        async with Client(create_mcp_server(sessions_dir=root)) as client:
            report = (await client.call_tool("export_cell_evidence", {
                "session_id": "analysis", "frame_id": frame["frame_id"], "rows": [0],
            })).data
            assert report["ok"] is True
            good = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{n}", "raw_value": "12.50", "display_value": "12.50",
                    "source": "metrickite", "evidence_id": cell_id,
                    "session_id": "analysis", "frame_id": frame["frame_id"],
                    "row_coordinate": 0, "column": "amount",
                }],
                "template": "金额是 {n}",
                "mode": "normal",
            })).data
            assert good["ok"] is True
            assert good["numbers"][0]["evidence_binding"] == "verified"
            assert good["delivery_checks"]["delivery_verified"] is True
            assert good["delivery_gaps"] == []
            assert good["delivery_review"]["langfuse_attributes"]["metrickite.delivery_verified"] is True
            assert good["numbers"][0]["evidence_link"].endswith(f"#cell-{cell_id}")

            bad = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{n}", "raw_value": "99", "display_value": "99",
                    "source": "metrickite", "evidence_id": "ev_wrong",
                    "session_id": "analysis", "frame_id": frame["frame_id"],
                    "row_coordinate": 0, "column": "amount",
                }],
                "template": "金额是 {n}",
                "mode": "normal",
            })).data
            assert bad["numbers"][0]["source"] == "llm"
            assert bad["numbers"][0]["warning"] == LLM_WARNING
            assert bad["delivery_checks"]["delivery_verified"] is False
            assert bad["delivery_checks"]["source_gaps_complete"] is False
            assert bad["numbers"][0]["source_gap"]["kind"] == "evidence_mismatch"
            assert bad["delivery_review"]["langfuse_attributes"]["metrickite.has_llm_numbers"] is True

            missing = (await client.call_tool("render_number_delivery", {
                "numbers": [{"token": "{n}", "raw_value": "3", "source": "llm"}],
                "template": "值 3",
                "mode": "normal",
            })).data
            assert missing["text"] == "值 3"
            assert missing["delivery_gaps"][0]["kind"] == "missing_adjacent_warning"
            assert missing["delivery_checks"]["warnings_complete"] is False
            assert missing["delivery_review"]["langfuse_attributes"]["metrickite.warnings_complete"] is False

            Path(good["numbers"][0]["evidence_link"].split("#", 1)[0]).unlink()
            without_report = (await client.call_tool("render_number_delivery", {
                "numbers": [{
                    "token": "{n}", "raw_value": "12.50", "display_value": "12.50",
                    "source": "metrickite", "evidence_id": cell_id,
                    "session_id": "analysis", "frame_id": frame["frame_id"],
                    "row_coordinate": 0, "column": "amount",
                }],
                "template": "金额是 {n}", "mode": "normal",
            })).data
            assert without_report["numbers"][0]["evidence_link"] is None
            assert without_report["delivery_checks"]["delivery_verified"] is False

    asyncio.run(run())
