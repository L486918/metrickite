"""Trace lifecycle through FastMCP, including offline recovery and failed writes."""

import asyncio
from contextlib import closing
import re
import sqlite3

from fastmcp import Client
import pytest

from metrickite.errors import StructuredQueryError
from metrickite.mcp_server.server import create_mcp_server
from metrickite.tracing.context import TraceContext


async def call(client, tool, **kwargs):
    return (await client.call_tool(tool, kwargs)).data


def test_trace_lifecycle_and_recovery(tmp_path, monkeypatch, model_yaml_path, pure_ossie_yaml_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("METRICKITE_MODEL_PATH", raising=False)
    root = tmp_path / "history #1"
    monkeypatch.setenv("METRICKITE_TRACES_DIR", str(root))

    async def run():
        async with Client(create_mcp_server()) as client:
            previous = await call(client, "start_trace")
            assert re.fullmatch("[0-9a-f]{32}", previous["trace_id"])
            await call(client, "finish_trace", trace_id=previous["trace_id"], status="completed")
            params = dict(
                trace_id="A1" * 16, host_name="sample", host_session_id="host-session",
                conversation_id="conversation", turn_id="turn-1", question="各品牌的销售额？",
                related_trace_ids=[previous["trace_id"]], metadata={"currency": "CNY"},
            )
            start = await call(client, "start_trace", **params)
            tid = start["trace_id"]
            assert tid == "a1" * 16 and start["status"] == "running"
            assert re.fullmatch("[0-9a-f]{16}", start["root_span_id"])
            assert start == await call(client, "start_trace", **params)
            for key in ("question", "host_session_id", "turn_id", "conversation_id"):
                other = await call(client, "start_trace", **{**params, key: "other"})
                assert other["code"] == "TRACE_CONFLICT"
            waiting = await call(client, "start_trace", trace_id=tid, action="wait")
            assert waiting["status"] == "waiting_for_user" and waiting["ended_at"] is None
            assert await call(client, "start_trace", **params) == waiting

        async with Client(create_mcp_server(model_path=model_yaml_path, sessions_dir=tmp_path / "one")) as client:
            assert await call(client, "inspect_trace", trace_id=tid) == waiting
            loaded = await call(client, "load_workspace", model_path=str(pure_ossie_yaml_path),
                                db_path=":memory:", sessions_dir=str(tmp_path / "two"))
            assert loaded["ok"]
            assert await call(client, "inspect_trace", trace_id=tid) == waiting
            resumed = await call(client, "start_trace", trace_id=tid, action="resume", turn_id="turn-2")
            assert resumed["status"] == "running"
            interrupted = await call(client, "finish_trace", trace_id=tid, status="interrupted")
            assert interrupted["status"] == "interrupted" and interrupted["ended_at"]

        async with Client(create_mcp_server()) as client:
            assert await call(client, "inspect_trace", trace_id=tid) == interrupted
            resumed = await call(client, "start_trace", trace_id=tid, action="resume", turn_id="turn-3")
            assert resumed["ended_at"] is None
            done = await call(client, "finish_trace", trace_id=tid, status="completed")
            assert done["status"] == "completed" and done["ended_at"]
            assert done["capture_completeness"] == "partial" and "final_answer" in done["missing_items"]
            assert await call(client, "start_trace", **params) == done
            assert await call(client, "finish_trace", trace_id=tid, status="completed") == done
            timeline = await call(client, "inspect_trace", trace_id=tid, view="timeline")
            for key in ("question", "related_trace_ids", "host_session_id", "metadata", "conversation_id"):
                assert timeline[key] == params[key]
            events = timeline["events"]
            assert [e["event_type"] for e in events] == [
                "trace.started", "user.question", "trace.waiting_for_user", "trace.resumed",
                "trace.interrupted", "trace.resumed", "trace.completed",
            ]
            assert events[1]["source"] == "agent" and events[3]["payload"]["turn_id"] == "turn-2"
            assert [e["event_id"] for e in events] == done["event_ids"]
            assert all(e["span_id"] == start["root_span_id"] and e["schema_version"] == "1.0" for e in events)
            assert all(e["recorded_at"] >= e["occurred_at"] for e in events)
            assert events == sorted(events, key=lambda e: e["sequence_no"])

        async with Client(create_mcp_server(traces_dir=tmp_path / "other")) as client:
            assert (await call(client, "inspect_trace", trace_id=tid))["code"] == "TRACE_NOT_FOUND"

    asyncio.run(run())


def test_invalid_trace_inputs_and_final_states(tmp_path):
    async def run():
        async with Client(create_mcp_server(traces_dir=tmp_path)) as client:
            for invalid in ("", "0" * 32, "f" * 31, "x" * 32, "1" * 32 + "\n"):
                assert (await call(client, "start_trace", trace_id=invalid))["code"] == "INVALID_TRACE_ID"
            invalid_link = await call(client, "start_trace", related_trace_ids=["1" * 32])
            assert invalid_link["code"] == "TRACE_NOT_FOUND"
            assert (await call(client, "start_trace", action="resume"))["code"] == "INVALID_TRACE_ACTION"
            for state in ("completed", "failed", "cancelled"):
                tid = (await call(client, "start_trace"))["trace_id"]
                invalid = await call(client, "finish_trace", trace_id=tid, status="running")
                assert invalid["code"] == "INVALID_TRACE_STATUS"
                done = await call(client, "finish_trace", trace_id=tid, status=state)
                assert done["status"] == state
                for action in ("wait", "resume"):
                    result = await call(client, "start_trace", trace_id=tid, action=action)
                    assert result["code"] == "INVALID_TRACE_TRANSITION"
                assert await call(client, "inspect_trace", trace_id=tid) == done

    asyncio.run(run())
    with pytest.raises(StructuredQueryError, match="INVALID_SPAN_ID"):
        TraceContext("a" * 32, parent_span_id="0" * 16)


def test_concurrent_trace_isolation(tmp_path):
    async def run():
        async with Client(create_mcp_server(traces_dir=tmp_path)) as client:
            same = await asyncio.gather(*(call(client, "start_trace", trace_id="c" * 32) for _ in range(8)))
            assert all(r == same[0] and len(r["event_ids"]) == 1 for r in same)

            async def task(i):
                trace = await call(client, "start_trace", question=str(i))
                tid = trace["trace_id"]
                end = "failed" if i % 2 else "completed"
                await call(client, "finish_trace", trace_id=tid, status=end)
                result = await call(client, "inspect_trace", trace_id=tid, view="timeline")
                assert result["status"] == end and result["question"] == str(i)
                assert len(result["events"]) == 3
                assert all(event["trace_id"] == tid for event in result["events"])
                return tid

            assert len(set(await asyncio.gather(*(task(i) for i in range(10))))) == 10

    asyncio.run(run())


def test_event_failure_rolls_back_trace_and_span(tmp_path):
    async def run():
        async with Client(create_mcp_server(traces_dir=tmp_path)) as client:
            before = await call(client, "start_trace")
            tid = before["trace_id"]
            with closing(sqlite3.connect(tmp_path / "traces.sqlite3")) as db:
                db.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON events
                              BEGIN SELECT RAISE(ABORT, 'test write failure'); END""")
                result = await call(client, "finish_trace", trace_id=tid, status="failed")
                assert not result["ok"] and result["code"] == "TRACE_STORE_ERROR"
                assert (await call(client, "start_trace"))["code"] == "TRACE_STORE_ERROR"
                assert await call(client, "inspect_trace", trace_id=tid) == before
                assert db.execute("SELECT status FROM spans").fetchall() == [("running",)]
                assert db.execute("SELECT count(*) FROM traces").fetchone()[0] == 1

    asyncio.run(run())
