"""Business tool registration and recording through the FastMCP transport."""

import asyncio
import json

from fastmcp import Client

from metrickite.tracing.policy import TracePolicy
from tests.test_trace_calls import QUERY
from tests.test_trace_policy import call, server


def test_all_tools_and_call_statistics(tmp_path, model_yaml_path, warehouse_db, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("METRICKITE_MODEL_PATH", raising=False)

    async def run():
        async with Client(server(tmp_path, TracePolicy())) as client:
            management = {"start_trace", "record_trace_events", "inspect_trace", "verify_claim", "trace_value", "list_traces", "finish_trace"}
            tools = await client.list_tools()
            for tool in tools:
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                assert ("trace_context" in schema["properties"]) == (tool.name not in management)
                assert "trace_context" not in schema.get("required", []) and "workspace" not in schema["properties"]
            tid = (await call(client, "start_trace"))["trace_id"]
            replies = []

            async def tracked(tool, **args):
                result = await call(client, tool, **args, trace_context={"trace_id": tid})
                assert result["trace_id"] == tid and result["recording_status"] == "recorded"
                replies.append((tool, result))
                return result

            assert (await tracked("search_metrics", query="sales"))["failure_stage"] == "workspace"
            for tool in ("inspect_datasource", "suggest_table_roles", "suggest_metrics", "discover_relationships"):
                assert not (await tracked(tool, data_path=""))["ok"]
            assert not (await tracked("describe_table", data_path="", table="missing"))["ok"]
            assert not (await tracked("verify_relationship", data_path="", from_table="a", to_table="b",
                                      from_columns=["k"], to_columns=["k"]))["ok"]
            assert not (await tracked("validate_model", raw_yaml="invalid: {}"))["ok"]
            loaded = await tracked("load_workspace", model_path=str(model_yaml_path), db_path=str(warehouse_db))
            assert loaded["ok"]
            search = await tracked("search_metrics", query="gross_sales")
            metric = await tracked("describe_metric", metric_name="gross_sales")
            assert search["count"] and metric["ok"]
            assert (await tracked("explain_query", **QUERY))["ok"]
            period = dict(current_start="2026-07-01", current_end="2026-08-01",
                          baseline_start="2026-06-01", baseline_end="2026-07-01")
            assert (await tracked("compare_periods", metrics=["gross_sales"], **period))["ok"]
            assert (await tracked("breakdown_contribution", metric="gross_sales", by_dimension="dim_store.city",
                                  **period))["ok"]
            for _ in range(2):
                page = await tracked("query_metrics", **QUERY)
                ids = {k: page[k] for k in ("session_id", "frame_id")}
                assert (await tracked("get_frame", **ids))["ok"]
                assert (await tracked("inspect_session", **ids))["ok"]
            for tool in ("audit_model", "reconcile_metric"):
                assert (await tracked(tool))["ok"]
            await call(client, "finish_trace", trace_id=tid, status="completed")
            history = await call(client, "inspect_trace", trace_id=tid, view="calls")
            rows = history["calls"]
            assert {r["tool_name"] for r in rows} == {t.name for t in tools} - management
            assert history["call_count"] == len(replies) == len({r["call_id"] for r in rows})
            for row, (tool, reply) in zip(rows, replies, strict=True):
                assert row["tool_name"] == tool and row["call_id"] == reply["call_id"]
                assert row["status"] == ("completed" if reply["ok"] else "failed")
            for name, stats in history["tool_stats"].items():
                items = [r for r in rows if r["tool_name"] == name]
                assert stats["call_count"] == len(items)
                assert stats["failed_call_count"] == sum(i["status"] == "failed" for i in items)
                assert stats["duration_ms"] == round(sum(i["duration_ms"] for i in items), 3)
            by_tool = {r["tool_name"]: r for r in rows}
            assert by_tool["load_workspace"]["workspace_id"] == by_tool["query_metrics"]["workspace_id"]
            lookup = by_tool["search_metrics"]
            assert lookup["arguments"]["query"] == "gross_sales"
            assert "gross_sales" in {m["name"] for m in lookup["response_summary"]["candidates"]}
            assert by_tool["describe_metric"]["response_summary"]["metric_definition"]["expression"] == metric["expression"]
            events = await call(client, "inspect_trace", trace_id=tid, view="timeline", event_type="workspace.loaded")
            assert events["events"][0]["payload"]["catalog_version"] == loaded["catalog_version"]
            for event_type, tool in (("metric.searched", "search_metrics"), ("metric.described", "describe_metric")):
                page = await call(client, "inspect_trace", trace_id=tid, view="timeline", event_type=event_type)
                event, = page["events"]
                assert event["call_id"] == by_tool[tool]["call_id"]
                assert event["payload"]["response_summary"] == by_tool[tool]["response_summary"]
            assert (await call(client, "inspect_trace", trace_id=tid))["call_count"] == len(replies)

    asyncio.run(run())


def test_tightened_catalog_reads_and_bounded_baseline(tmp_path, model_yaml_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy(), model_path=model_yaml_path)) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            ctx = {"trace_id": tid}
            await call(client, "describe_metric", metric_name="gross_sales", trace_context=ctx)
            await call(client, "search_metrics", query="gross_sales", trace_context=ctx)
            await call(client, "audit_model", baseline={"cases": [{"rows": ["private-row"]}]}, trace_context=ctx)
            assert b"private-row" not in (tmp_path / "traces/traces.sqlite3").read_bytes()
        async with Client(server(tmp_path, TracePolicy(arguments="none"))) as client:
            for view in ("calls", "timeline"):
                result = await call(client, "inspect_trace", trace_id=tid, view=view)
                assert result["ok"] and "gross_sales" not in json.dumps(result)

    asyncio.run(run())
