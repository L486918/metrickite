import asyncio
from tests.conftest import ROOT_DIR

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from metrickite_studio.dal.sqlite import StudioDB
from metrickite_studio.agent import (
    ConfigurationError,
    StudioDeps,
    TraceCapability,
    analyze,
    configured_model,
    studio_agent,
)
from metrickite_studio.services.workspace import Workspace

DATES = {
    "current_start": "2026-07-01",
    "current_end": "2026-08-01",
    "baseline_start": "2026-06-01",
    "baseline_end": "2026-07-01",
}
QUERY = {"metrics": ["gross_sales"], "start_date": "2026-07-01", "end_date": "2026-08-01"}


async def make_deps(ws, events):
    db = StudioDB(ws.store.base_dir.parent / "studio.db")
    await db.initialize()
    await db.save_workspace(ws.status())
    sid = ws.store.create_session()
    thread = await db.create_thread(ws.id, sid, "Sales")
    mid = await db.begin_turn(thread["id"], "销售额", "strict")
    observer = TraceCapability(db, mid, lambda name, data: events.append((name, data)))
    return StudioDeps(engine=ws.engine, session_id=sid, observer=observer)


def test_singleton_agent_and_tool_schemas():
    tools = studio_agent._function_toolset.tools
    assert set(tools) == {
        "search_metrics",
        "describe_metric",
        "query_metrics",
        "compare_periods",
        "breakdown_contribution",
        "read_frame_rows",
    }
    query_schema = tools["query_metrics"].function_schema.json_schema
    defs = query_schema.get("$defs", {})
    assert {"FilterClause", "HavingClause", "OrderClause"} <= set(defs)
    assert query_schema["properties"]["metrics"].get("description")
    assert query_schema["properties"]["start_date"].get("description")
    assert tools["describe_metric"].function_schema.json_schema["properties"]["metric_name"].get(
        "description"
    )


def test_six_tools_and_trace(tmp_path, model_yaml_path, warehouse_db):
    calls = [
        ("search_metrics", {"query": "sales"}),
        ("describe_metric", {"metric_name": "gross_sales"}),
        ("query_metrics", QUERY),
        ("compare_periods", dict(metrics=["gross_sales"], **DATES)),
        ("breakdown_contribution", dict(metric="gross_sales", by_dimension="dim_store.region", **DATES)),
        ("read_frame_rows", {"frame_id": "f_001"}),
    ]
    remaining = iter(calls)

    def model(messages, info):
        assert {tool.name for tool in info.function_tools} == {name for name, _ in calls}
        call = next(remaining, None)
        return ModelResponse(
            parts=[
                ToolCallPart(*call)
                if call
                else ToolCallPart(info.output_tools[0].name, {"template": "完成"})
            ]
        )

    async def run():
        events = []
        ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions")
        deps = await make_deps(ws, events)
        try:
            result = await analyze("销售额", deps, model=FunctionModel(model))
            assert result["template"] == "完成"
            assert [e for e, _ in events] == ["step_start", "tool_call", "tool_result"] * len(calls)
            steps = await deps.observer.db.trace(deps.observer.message_id)
            assert [s["tool"] for s in steps] == [n for n, _ in calls]
            for step in steps:
                assert step["status"] == "ok", step
                assert "rows" not in step["summary"]
            for step in steps[2:]:
                _, meta = ws.store.load_frame(deps.session_id, step["frame_id"])
                assert meta["evidence_complete"] and meta["compiled_sql"]
        finally:
            await deps.observer.db.close()

    asyncio.run(run())


def test_config_env_precedence_and_dotenv(tmp_path, monkeypatch):
    template = (ROOT_DIR / ".env.example").read_text()
    monkeypatch.chdir(tmp_path)
    for key in ("OPENAI_API_KEY", "METRICKITE_STUDIO_MODEL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ConfigurationError, match="OPENAI_API_KEY"):
        configured_model()

    # Workspace .env overrides stale shell environment variables.
    monkeypatch.setenv("OPENAI_API_KEY", "shell-key")
    monkeypatch.setenv("METRICKITE_STUDIO_MODEL", "openai:shell-model")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9999/v1")
    env = tmp_path / ".env"
    env.write_text(template.replace("OPENAI_API_KEY=", "OPENAI_API_KEY=dotenv-key"))
    model = configured_model()
    try:
        assert model.model_name == "deepseek-flash"
        assert model.provider.name == "deepseek"
        assert model.settings["thinking"] is False
        assert model.profile["openai_chat_thinking_false_body"] == {"thinking": {"type": "disabled"}}
        assert model.base_url.rstrip("/") == "https://api.deepseek.com"
        assert model.client.api_key == "dotenv-key"
    finally:
        asyncio.run(model.client.close())

    # Process environment works when no .env is present.
    env.unlink()
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    monkeypatch.setenv("METRICKITE_STUDIO_MODEL", "openai:qwen")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9876/v1")
    model = configured_model()
    try:
        assert model.model_name == "qwen"
        assert model.base_url.rstrip("/") == "http://127.0.0.1:9876/v1"
        assert model.client.api_key == "env-key"
    finally:
        asyncio.run(model.client.close())

    # Reject /chat/completions suffix in OPENAI_BASE_URL.
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9876/v1/chat/completions")
    with pytest.raises(ConfigurationError, match="OPENAI_BASE_URL"):
        configured_model()

    # METRICKITE_STUDIO_IPV4=1 binds IPv4 transport when no proxy is configured.
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("METRICKITE_STUDIO_IPV4", "1")
    monkeypatch.setattr("metrickite_studio.agent.llm.getproxies", lambda: {})
    model = configured_model()
    try:
        assert model.provider.name == "deepseek"
        assert getattr(model.client._client._transport, "_pool", None) is not None
    finally:
        asyncio.run(model.client.close())
