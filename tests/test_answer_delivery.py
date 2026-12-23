"""Structured number delivery and mandatory source warnings."""

from __future__ import annotations

import pytest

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
