"""Server-bound ownership and capture policies, exercised over real FastMCP clients."""

import asyncio
import json

from fastmcp import Client
import pandas as pd
import pytest

from metrickite.errors import StructuredQueryError
from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime.session import SessionStore
from metrickite.tracing.policy import MASK, TracePolicy


async def call(client, name, **args):
    return (await client.call_tool(name, args)).data


def server(tmp_path, policy, **options):
    return create_mcp_server(
        sessions_dir=tmp_path / "sessions", traces_dir=tmp_path / "traces", trace_policy=policy, **options,
    )


def test_scoped_history_and_same_name_frames(tmp_path, model_yaml_path):
    alice = TracePolicy("alice", "sales")
    users = [TracePolicy("bob", "sales"), TracePolicy("alice", "finance")]
    ids = dict(session_id="same", frame_id="f_001")
    frame = SessionStore(tmp_path / "sessions", policy=alice)
    frame.save_frame("same", pd.DataFrame({"v": ["private-row"]}), operation="query", catalog_version="old")

    async def run():
        async with Client(server(tmp_path, alice, model_path=model_yaml_path)) as client:
            trace = await call(client, "start_trace", question="private-question")
            tid = trace["trace_id"]
            assert (await call(client, "inspect_trace", trace_id=tid))["question"] == "private-question"
            assert (await call(client, "inspect_session", **ids))["rows"] == [{"v": "private-row"}]
        for user in users:
            async with Client(server(tmp_path, user, model_path=model_yaml_path)) as client:
                for tool, args in [
                    ("inspect_trace", {"trace_id": tid}), ("finish_trace", {"trace_id": tid, "status": "failed"}),
                    ("start_trace", {"related_trace_ids": [tid]}), ("get_frame", ids),
                    ("inspect_session", ids), ("inspect_session", {"session_id": "same"}),
                    ("load_workspace", {"model_path": str(model_yaml_path), "sessions_dir": str(frame.base_dir)}),
                    ("inspect_datasource", {"data_path": str(frame.base_dir)}),
                ]:
                    error = await call(client, tool, **args)
                    assert not error["ok"] and "private-" not in json.dumps(error), error
                other = SessionStore(tmp_path / "sessions", policy=user)
                other.save_frame("same", pd.DataFrame({"v": ["local"]}), operation="query", catalog_version="new")
                assert (await call(client, "get_frame", **ids))["rows"] == [{"v": "local"}]
                assert (await call(client, "get_frame", store_id=frame.store_id, **ids))["code"] == "FRAME_STORE_MISMATCH"
        async with Client(server(tmp_path, alice)) as client:
            assert (await call(client, "inspect_trace", trace_id=tid))["status"] == "running"

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["raw", "redacted", "summary", "none"])
def test_capture_modes_and_retries(tmp_path, mode):
    policy = TracePolicy("alice", "sales", question=mode, arguments=mode, sql=mode, results=mode, artifacts=mode)
    store = SessionStore(tmp_path / "sessions", policy=policy)
    store.save_frame(
        "same", pd.DataFrame({"v": ["private-result"]}), operation="query", catalog_version="old",
        query={"filters": ["private-argument"]}, compiled_sql="SELECT 'private-sql'",
        business_scope={"expression": "private-sql"}, summary={"total": "private-result"},
    )

    async def run():
        async with Client(server(tmp_path, policy)) as client:
            params = dict(trace_id="a" * 32, question="private-question",
                          metadata={"messages": ["unrelated"], "source": "metrickite", "verified": True})
            trace = await call(client, "start_trace", **params)
            assert await call(client, "start_trace", **params) == trace
            other = await call(client, "start_trace", **{**params, "question": "changed"})
            assert other["code"] == "TRACE_CONFLICT"
            assert trace["metadata"] == {}
            expected = {"raw": "private-question", "redacted": MASK,
                        "summary": {"capture": "summary", "count": 1}, "none": None}
            assert trace["question"] == expected[mode]
            history = await call(client, "inspect_trace", trace_id=trace["trace_id"], view="timeline")
            assert [e["source"] for e in history["events"]] == (
                ["metrickite"] if mode == "none" else ["metrickite", "agent"]
            )
            result = await call(client, "get_frame", session_id="same", frame_id="f_001")
            if mode in {"summary", "none"}:
                assert not result["ok"] and not list(tmp_path.rglob("*.parquet"))
            else:
                assert result["rows"] == [{"v": "private-result" if mode == "raw" else MASK}]
            if mode != "raw":
                assert "private-" not in json.dumps([history, result])
        for file in tmp_path.rglob("*"):
            if file.is_file():
                assert b"unrelated" not in file.read_bytes()
                if mode != "raw":
                    assert b"private-" not in file.read_bytes()
        for field in ("sql", "artifacts", "results"):
            assert policy.resource(owner=policy.owner, field=field, value="private-question") == expected[mode]
            with pytest.raises(StructuredQueryError, match="ACCESS_DENIED"):
                policy.resource(owner="other", field=field, value="private-question")

    asyncio.run(run())


def test_policy_on_live_query_and_tightened_reads(tmp_path, model_yaml_path, warehouse_db):
    args = dict(metrics=["gross_sales"], dimensions=["dim_store.city"], start_date="2026-07-01",
                end_date="2026-08-01", filters=[{"field": "dim_store.city", "op": "=", "value": "Tokyo"}])
    config = dict(model_path=model_yaml_path, db_path=warehouse_db)

    async def run():
        raw = TracePolicy("alice", "sales")
        async with Client(server(tmp_path, raw, **config)) as client:
            tid = (await call(client, "start_trace", question="private-data"))["trace_id"]
            query = await call(client, "query_metrics", **args)
            assert query["ok"] and "Tokyo" in query["compiled_sql"]
        ids = {key: query[key] for key in ("session_id", "frame_id")}
        strict = TracePolicy("alice", "sales", question="none", arguments="none", results="redacted")
        async with Client(server(tmp_path, strict, **config)) as client:
            history = await call(client, "inspect_trace", trace_id=tid, view="timeline")
            assert "private-data" not in json.dumps(history)
            for tool, params in [("get_frame", ids), ("inspect_session", ids), ("query_metrics", args)]:
                result = await call(client, tool, **params)
                assert result["ok"] and "Tokyo" not in json.dumps(result)
                assert result["rows"][0]["gross_sales"] == MASK and not result["result_complete"]
            assert "Tokyo" not in json.dumps(await call(client, "explain_query", **args))

    asyncio.run(run())


def test_fail_closed_configuration(monkeypatch):
    monkeypatch.setenv("METRICKITE_USER_ID", "one")
    monkeypatch.delenv("METRICKITE_WORKSPACE_ID", raising=False)
    with pytest.raises(ValueError):
        create_mcp_server()
    monkeypatch.setenv("METRICKITE_WORKSPACE_ID", "sales")
    monkeypatch.setenv("METRICKITE_TRACE_POLICY", '{"sql":"bad"}')
    with pytest.raises(ValueError):
        create_mcp_server()
