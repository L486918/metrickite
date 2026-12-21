"""Exercise query_metrics and inspect_trace across the actual MCP boundary."""

import asyncio
from contextlib import closing
import json
import re
import sqlite3

from fastmcp import Client

from metrickite.runtime.session import SessionStore
from metrickite.tracing.policy import TracePolicy
from tests.test_trace_policy import call, server

QUERY = dict(metrics=["gross_sales"], dimensions=["dim_store.city"],
             start_date="2026-07-01", end_date="2026-08-01")


def test_retry_history_and_workspace_snapshot(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=tmp_path / "missing.duckdb")
        async with Client(app) as client:
            trace = await call(client, "start_trace")
            tid = trace["trace_id"]
            context = dict(trace_id=tid, host_tool_call_id="host-1", parent_span_id="a" * 16,
                           turn_id="turn-1", correlation_id="external")
            invalid = await call(client, "query_metrics", metrics=["not_an_actual_metric"], trace_context=context)
            assert (invalid["code"], invalid["failure_stage"]) == ("UNKNOWN_METRIC", "validation")
            failed = await call(client, "query_metrics", **QUERY, trace_context=context)
            assert (failed["code"], failed["failure_stage"]) == ("DATABASE_NOT_FOUND", "execution")
            loaded = await call(client, "load_workspace", model_path=str(model_yaml_path), db_path=str(warehouse_db))
            assert loaded["ok"]
            success = await call(client, "query_metrics", **QUERY, trace_context={"trace_id": tid})
            assert success["ok"] and success["frame_id"] == "f_001"
            attempts = [invalid, failed, success]
            for item in attempts:
                assert item["trace_id"] == tid and item["recording_status"] == "recorded"
                assert re.fullmatch("[0-9a-f]{16}", item["span_id"])
            assert len({r["call_id"] for r in attempts}) == len({r["span_id"] for r in attempts}) == 3

        async with Client(server(tmp_path, TracePolicy())) as client:
            page = await call(client, "inspect_trace", trace_id=tid, view="calls", page_size=2)
            assert page["call_count"] == 3 and page["failed_call_count"] == 2
            assert page["next_cursor"]
            more = await call(client, "inspect_trace", trace_id=tid, view="calls", cursor=page["next_cursor"])
            assert more["next_cursor"] is None
            rows = page["calls"] + more["calls"]
            assert [r["call_id"] for r in rows] == [a["call_id"] for a in attempts]
            assert [r["root_span_id"] for r in rows] == [a["span_id"] for a in attempts]
            for r in rows:
                assert r["tool_name"] == "query_metrics" and r["started_at"] <= r["ended_at"]
                assert r["duration_ms"] >= 0
            assert all(rows[0][k] == v for k, v in context.items())
            assert rows[0]["arguments"]["metrics"] == ["not_an_actual_metric"]
            assert rows[1]["workspace_id"] != rows[2]["workspace_id"]
            assert rows[2]["status"] == "completed" and rows[2]["parent_span_id"] == trace["root_span_id"]
            assert rows[2]["response_summary"]["frame_id"] == success["frame_id"]
            assert "rows" not in rows[2]["response_summary"]
            errors = await call(client, "inspect_trace", trace_id=tid, view="errors")
            assert errors["errors"] == rows[:2]
            for err, reply in zip(errors["errors"], attempts):
                assert err["status"] == "failed" and "frame_id" not in err["response_summary"]
                assert err["error"]["code"] == reply["code"] and err["failure_stage"] == reply["failure_stage"]
            for item in attempts:
                history = await call(client, "inspect_trace", trace_id=tid, view="timeline", call_id=item["call_id"])
                assert [e["event_type"] for e in history["events"] if e["event_type"].startswith("tool.")] == [
                    "tool.started", "tool.completed" if item["ok"] else "tool.failed",
                ]
                assert all(e["span_id"] == item["span_id"] and e["source"] == "metrickite" for e in history["events"])
            only = await call(client, "inspect_trace", trace_id=tid, view="calls", span_id=success["span_id"])
            assert only["calls"] == rows[2:]
            assert (await call(client, "inspect_trace", trace_id=tid))["call_count"] == 3

    asyncio.run(run())


def test_standalone_and_rejected_contexts(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as client:
            before = await call(client, "query_metrics", **QUERY)
            assert before["failure_stage"] == "workspace" and before["code"] == "NO_MODEL_LOADED"
            assert before["trace_id"] is None and before["recording_status"] == "recorded"
            one = await call(client, "start_trace")
            two = await call(client, "start_trace")
            await call(client, "load_workspace", model_path=str(model_yaml_path), db_path=str(warehouse_db))
            standalone = await call(client, "query_metrics", **QUERY)
            assert standalone["ok"] and standalone["trace_id"] is None
            assert standalone["recording_status"] == "recorded"
            for context in [{}, {"trace_id": "b" * 32}, {"trace_id": 123},
                            {"trace_id": one["trace_id"], "source": "host"},
                            {"trace_id": one["trace_id"], "turn_id": []},
                            {"trace_id": one["trace_id"], "parent_span_id": two["root_span_id"]}]:
                result = await call(client, "query_metrics", **QUERY, trace_context=context)
                assert not result["ok"] and result["failure_stage"] == "trace_context"
                assert result["trace_id"] is None and result["recording_status"] == "recorded"
            for trace in (one, two):
                assert (await call(client, "inspect_trace", trace_id=trace["trace_id"]))["call_count"] == 0
        with closing(sqlite3.connect(tmp_path / "traces/traces.sqlite3")) as db:
            counts = db.execute("SELECT tool_name,count(*) FROM calls WHERE trace_id IS NULL GROUP BY tool_name")
            assert dict(counts) == {"query_metrics": 8, "load_workspace": 1}
            row = db.execute("""SELECT c.status,s.status,s.parent_span_id,s.span_id FROM calls c
                                JOIN spans s USING(call_id) WHERE c.call_id=?""", (standalone["call_id"],)).fetchone()
            assert row == ("completed", "completed", None, standalone["span_id"])

    asyncio.run(run())


def test_concurrent_calls_same_session(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        app = server(tmp_path, TracePolicy("alice", "sales"), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            async def query(i):
                tid = (await call(client, "start_trace"))["trace_id"]
                context = dict(trace_id=tid, turn_id=str(i))
                reply = await call(client, "query_metrics", **QUERY, trace_context=context, session_id="shared", limit=i)
                assert reply["ok"] and reply["trace_id"] == tid
                history = await call(client, "inspect_trace", trace_id=tid, view="calls")
                item, = history["calls"]
                assert item["workspace_id"] == "sales" and item["turn_id"] == str(i)
                assert item["call_id"] == reply["call_id"] and item["arguments"]["limit"] == i
                frame = await call(client, "get_frame", session_id="shared", frame_id=reply["frame_id"])
                assert frame["ok"] and frame["row_count"] == reply["row_count"]
                return reply["frame_id"]

            assert len(set(await asyncio.gather(*(query(i) for i in range(1, 7))))) == 6

    asyncio.run(run())


def test_storage_errors_are_separate_from_query_result(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            with closing(sqlite3.connect(tmp_path / "traces/traces.sqlite3")) as db:
                for kind in ("tool.started", "tool.completed"):
                    db.execute(f"""CREATE TRIGGER reject_event BEFORE INSERT ON events
                                   WHEN NEW.event_type='{kind}' BEGIN SELECT RAISE(ABORT, 'no write'); END""")
                    reply = await call(client, "query_metrics", **QUERY, trace_context={"trace_id": tid})
                    assert reply["ok"] and reply["recording_status"] == "failed" and reply["trace_id"] == tid
                    assert reply["recording_error"] == "TRACE_STORE_ERROR"
                    assert reply["call_id"] and reply["span_id"]
                    db.execute("DROP TRIGGER reject_event")
                    page = await call(client, "inspect_trace", view="calls", trace_id=tid)
                    assert [c["status"] for c in page["calls"]] == ([] if kind == "tool.started" else ["running"])
                    assert db.execute("SELECT count(*) FROM spans WHERE status='completed'").fetchone()[0] == 0

    asyncio.run(run())


def test_failed_frame_save_preserves_error_without_raw_diagnostics(tmp_path, model_yaml_path, warehouse_db, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private-path")

    monkeypatch.setattr(SessionStore, "save_frame", fail)

    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            reply = await call(client, "query_metrics", **QUERY, trace_context={"trace_id": tid})
            assert reply["recording_status"] == "recorded" and reply["failure_stage"] == "frame_persistence"
            assert reply["code"] == "FRAME_WRITE_FAILED" and "frame_id" not in reply
            page = await call(client, "inspect_trace", view="errors", trace_id=tid)
            assert page["errors"][0]["error"] == {
                "code": reply["code"], "stage": "frame_persistence", "error_type": "OSError",
            }
            assert "private-path" not in json.dumps([reply, page])

    asyncio.run(run())


def test_policy_protects_call_arguments_and_history(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        for mode in ("raw", "none"):
            policy = TracePolicy("alice", "sales", arguments=mode)
            async with Client(server(tmp_path, policy, model_path=model_yaml_path, db_path=warehouse_db)) as client:
                if mode == "raw":
                    tid = (await call(client, "start_trace"))["trace_id"]
                error = await call(client, "query_metrics", metrics=["secret-" + mode], trace_context={"trace_id": tid})
                assert not error["ok"] and error["failure_stage"] == "validation"
                for view in ("timeline", "calls", "errors"):
                    history = await call(client, "inspect_trace", trace_id=tid, view=view)
                    assert ("secret-" in json.dumps(history)) == (mode == "raw")
            if mode == "none":
                assert b"secret-none" not in next(tmp_path.rglob("traces.sqlite3")).read_bytes()
        async with Client(server(tmp_path, TracePolicy("bob", "sales"))) as client:
            for view in ("calls", "errors"):
                assert (await call(client, "inspect_trace", trace_id=tid, view=view))["code"] == "TRACE_NOT_FOUND"

    asyncio.run(run())
