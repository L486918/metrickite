import asyncio
import json

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from metrickite.runtime.answer_delivery import LLM_WARNING
from metrickite.semantic.loader import load_catalog
from metrickite_studio.agent.guardrails import StudioAnswer, resolve_answer
from metrickite_studio.agent import analyze
from metrickite_studio.services.workspace import Workspace

from tests.fixtures.studio_helpers import QUERY, make_deps


@pytest.fixture()
def saved(tmp_path, model_yaml_path, warehouse_db):
    ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions")
    sid = ws.store.create_session()
    for _ in range(2):
        assert ws.engine.query_metrics(**QUERY, session_id=sid)["ok"]
    return ws, sid


def binding(token="a", **kwargs):
    return {"token": token, "frame_id": "f_001", "column": "gross_sales", "row": 0, **kwargs}


def test_catalog_numbers_are_verified_in_place(saved, model_yaml_path):
    ws, sid = saved
    catalog = load_catalog(model_yaml_path, strict_ossie=True)
    answer = StudioAnswer(
        template="共有 13 个指标。百单异常率 `incident_per_100_orders`。",
        caveats=["月报来自 ads_region_sales_1m.region。"],
    )
    result = resolve_answer(answer, ws.store, sid, allow_literals=False, catalog=catalog)
    assert result["template"] == answer.template and result["caveats"] == answer.caveats
    assert not result["citations"] and not result["degraded"]
    for text in ("共 12 个指标", "未知 `incident_per_101_orders`", "销售额 `100`", "ads_region_sales_1m2"):
        with pytest.raises(ValueError, match="未绑定数字"):
            resolve_answer(StudioAnswer(template=text), ws.store, sid, allow_literals=False, catalog=catalog)
    mixed = StudioAnswer(template="incident_per_100_orders 为 100，销售额为 13。")
    flagged = resolve_answer(mixed, ws.store, sid, allow_literals=True, catalog=catalog)
    assert [c["raw_value"] for c in flagged["citations"]] == ["100", "13"]


def test_cross_frame_and_exemptions(saved):
    ws, sid = saved
    result = resolve_answer(
        StudioAnswer(
            template="1. 2026年7月1日 Top 10，2026-07-01 至 2026-08-01：{a}、{b2}",
            bindings=[binding(display_format="amount"), binding("b2", frame_id="f_002")],
        ),
        ws.store,
        sid,
        allow_literals=False,
    )
    a, b = result["citations"]
    assert not result["degraded"] and a["evidence_id"] != b["evidence_id"]
    assert a["display_value"] == f"{float(b['raw_value']):,.2f}"
    assert "metadata_hashes" not in a


def test_table_and_ranking_attachments(tmp_path, model_yaml_path, warehouse_db):
    ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions")
    sid = ws.store.create_session()
    ranked = ws.engine.query_metrics(
        **QUERY,
        dimensions=["dim_store.region"],
        order_by=[{"field": "gross_sales", "direction": "desc"}],
        limit=2,
        session_id=sid,
    )
    unsorted = ws.engine.query_metrics(
        **QUERY, dimensions=["dim_store.region"], session_id=sid
    )
    assert ranked["ok"] and unsorted["ok"]
    answer = StudioAnswer(
        template="各地区排行如下：",
        tables=[
            {
                "frame_id": ranked["frame_id"],
                "columns": ["dim_store.region", "gross_sales"],
                "limit": 2,
                "ranked": True,
            }
        ],
    )
    result = resolve_answer(answer, ws.store, sid, allow_literals=False, catalog=ws.engine.catalog)
    assert not result["citations"] and not result["degraded"]
    table = result["tables"][0]
    assert table["ranked"] and len(table["rows"]) == 2
    assert table["rows"][0][1]["column"] == "gross_sales"
    assert table["rows"][0][1]["evidence_id"].startswith("ev_")
    assert table["complete"] is False

    # Unsorted frame cannot be marked ranked.
    with pytest.raises(ValueError, match="order_by"):
        resolve_answer(
            StudioAnswer(
                template="排行：",
                tables=[
                    {
                        "frame_id": unsorted["frame_id"],
                        "columns": ["dim_store.region", "gross_sales"],
                        "ranked": True,
                    }
                ],
            ),
            ws.store,
            sid,
            allow_literals=False,
        )

    # Duplicate or missing columns are rejected.
    for bad_cols in (["gross_sales", "gross_sales"], ["missing_col"]):
        with pytest.raises(ValueError):
            resolve_answer(
                StudioAnswer(
                    template="表：",
                    tables=[{"frame_id": ranked["frame_id"], "columns": bad_cols}],
                ),
                ws.store,
                sid,
                allow_literals=True,
            )


@pytest.mark.parametrize(
    ("template", "bindings"),
    [
        ("{a}{a}", [binding()]),
        ("{b}", [binding()]),
        ("{a}", [binding(), binding()]),
        ("{a}", [binding(row=999)]),
        ("{a}", [binding(column="missing")]),
    ],
)
def test_invalid_references_always_fail(saved, template, bindings):
    ws, sid = saved
    with pytest.raises(ValueError):
        resolve_answer(StudioAnswer(template=template, bindings=bindings), ws.store, sid, allow_literals=True)


def test_incomplete(saved):
    ws, sid = saved
    path = ws.store.base_dir / sid / "f_001.meta.json"
    meta = json.loads(path.read_text())
    del meta["evidence_id"]
    path.write_text(json.dumps(meta))
    with pytest.raises(ValueError, match="不完整"):
        resolve_answer(StudioAnswer(template="{a}", bindings=[binding()]), ws.store, sid, allow_literals=True)


@pytest.mark.parametrize(("mode", "calls"), [("strict", 2), ("normal", 1)])
def test_warning_retry(tmp_path, model_yaml_path, warehouse_db, mode, calls):
    runs = []
    events = []

    def model(messages, info):
        runs.append(messages)
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"template": "增幅 -12.3%，共 2,026 元", "caveats": ["误差 3%"]},
                )
            ]
        )

    async def run():
        deps = await make_deps(Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions"), events)
        deps.mode = mode
        try:
            result = await analyze("问题", deps, model=FunctionModel(model))
            assert len(runs) == calls and len(events) == calls - 1
            assert result["degraded"] and len(result["citations"]) == 3
            assert all(c["warning"] == LLM_WARNING and c["source"] == "llm" for c in result["citations"])
        finally:
            await deps.observer.db.close()

    asyncio.run(run())


def test_invalid_frame_requests_repair(tmp_path, model_yaml_path, warehouse_db):
    events = []

    def model(messages, info):
        data = (
            {"template": "暂时没有结果"}
            if events
            else {"template": "{a}", "bindings": [binding(frame_id="missing")]}
        )
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, data)])

    async def run():
        deps = await make_deps(Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions"), events)
        try:
            result = await analyze("问题", deps, model=FunctionModel(model))
            assert result["template"] == "暂时没有结果"
            assert len(events) == 1 and events[0][0] == "validation_retry"
            assert "FRAME_NOT_FOUND" in events[0][1]["message"]
        finally:
            await deps.observer.db.close()

    asyncio.run(run())


def test_output_retry_budget_allows_multiple_repairs(tmp_path, model_yaml_path, warehouse_db):
    ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions")
    sid = ws.store.create_session()
    assert ws.engine.query_metrics(**QUERY, dimensions=["dim_store.region"], session_id=sid)["ok"]

    # Case 1: two validation errors followed by a valid response succeed under output=3.
    events_ok = []
    attempts = 0

    def repair_model(messages, info):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            data = {"template": "{a}{a}", "bindings": [binding()]}
        elif attempts == 2:
            data = {"template": "{region}", "bindings": [binding(token="region", column="dim_store.region")]}
        else:
            data = {"template": "暂时没有结果"}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, data)])

    async def run_ok():
        deps = await make_deps(ws, events_ok)
        deps.session_id = sid
        try:
            result = await analyze("问题", deps, model=FunctionModel(repair_model))
            assert result["template"] == "暂时没有结果"
            assert attempts == 3
            assert [e[0] for e in events_ok] == ["validation_retry", "validation_retry"]
            assert "一一对应" in events_ok[0][1]["message"]
            assert "不是数字" in events_ok[1][1]["message"]
        finally:
            await deps.observer.db.close()

    asyncio.run(run_ok())

    # Case 2: four consecutive validation errors exhaust output=3 and record 3 retries + 1 failure.
    events_fail = []

    def always_bad_model(messages, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"template": "{region}", "bindings": [binding(token="region", column="dim_store.region")]},
                )
            ]
        )

    async def run_fail():
        deps = await make_deps(ws, events_fail)
        deps.session_id = sid
        try:
            with pytest.raises(UnexpectedModelBehavior) as exc_info:
                await analyze("问题", deps, model=FunctionModel(always_bad_model))
            assert type(exc_info.value).__name__ == "OutputRetriesExceeded"
            assert [e[0] for e in events_fail] == [
                "validation_retry",
                "validation_retry",
                "validation_retry",
            ]
            steps = await deps.observer.db.trace(deps.observer.message_id)
            assert [s["tool"] for s in steps] == [
                "validation_retry",
                "validation_retry",
                "validation_retry",
                "validation_failed",
            ]
            assert deps.observer.last_validation_error is not None
            assert "不是数字" in deps.observer.last_validation_error
        finally:
            await deps.observer.db.close()

    asyncio.run(run_fail())
