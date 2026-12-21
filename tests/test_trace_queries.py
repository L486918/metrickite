"""Historical SQL, plans and actual execution boundaries through FastMCP."""

import asyncio
import json

import duckdb
from fastmcp import Client

from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.queries import QueryLog
from tests.test_mcp_audit import _export, _load, _SCOPE, _SQL, standby
from tests.test_trace_calls import QUERY
from tests.test_trace_policy import call, server


async def queries(client, tid, **filters):
    result = await call(client, "inspect_trace", view="queries", trace_id=tid, **filters)
    assert result["ok"], result
    return result["queries"]


def test_plan_probe_and_cold_history(tmp_path, model_yaml_path, warehouse_db, pure_ossie_yaml_path):
    args = {**QUERY, "limit": 1, "metrics": ["fulfillment_rate"]}

    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            ctx = {"trace_id": tid}
            invalid = await call(client, "query_metrics", metrics=["wrong"], trace_context=ctx)
            assert invalid["code"] == "UNKNOWN_METRIC" and not await queries(client, tid)
            explain = await call(client, "explain_query", **args, trace_context=ctx)
            plan, = await queries(client, tid)
            assert plan["statement_type"] == "explain" and plan["execution_status"] == "not_executed"
            assert plan["compiled_sql"] == explain["compiled_sql"] and plan["executed_sql"] is None
            assert plan["duration_ms"] is None and plan["call_id"] == explain["call_id"]
            result = await call(client, "query_metrics", **args, trace_context=ctx)
            main, probe = await queries(client, tid, call_id=result["call_id"])
            assert main["query_ref"] == probe["query_ref"] and main["sql_id"] != probe["sql_id"]
            assert main["statement_type"] == "main" and probe["statement_type"] == "limit_probe"
            assert main["executed_sql"] == result["compiled_sql"]
            assert probe["executed_sql"] == result["limit_probe_sql"] and "OFFSET 1" in probe["executed_sql"]
            for item in (main, probe):
                assert item["execution_status"] == "completed" and item["duration_ms"] >= 0
                assert item["span_id"] == result["span_id"] and item["dialect"] == "duckdb"
                assert item["data_version_status"] == "unknown" and item["snapshot_available"] is False
            assert main["query"]["limit"] == 1 and main["catalog_version"] == result["catalog_version"]
            scope = main["business_scope"]
            assert scope["subqueries"][0]["join_paths"]
            assert set(scope["metrics"]["fulfillment_rate"]["dependencies"]) == {"fulfilled_orders", "total_orders"}
            assert {"fulfilled_orders", "total_orders"} <= set(scope["metrics"])
            assert await queries(client, tid, event_type="query.executed") == [main, probe]
            changed = await call(client, "load_workspace", model_path=str(pure_ossie_yaml_path), db_path=":memory:")
            assert changed["catalog_version"] != main["catalog_version"]
        async with Client(server(tmp_path, TracePolicy())) as client:
            page = await call(client, "inspect_trace", trace_id=tid, view="queries", page_size=1)
            assert page["queries"] == [plan] and page["next_cursor"]
            assert await queries(client, tid, cursor=page["next_cursor"]) == [main, probe]
        async with Client(server(tmp_path, TracePolicy(sql="none", arguments="none"))) as client:
            for row in await queries(client, tid):
                assert row["query"] is row["business_scope"] is row["compiled_sql"] is row["executed_sql"] is None

    asyncio.run(run())


def test_submission_failure_and_missing_database(tmp_path, model_yaml_path):
    async def run():
        for db, code in ((tmp_path / "missing.duckdb", "DATABASE_NOT_FOUND"), (":memory:", "SQL_EXECUTION_FAILED")):
            async with Client(server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=db)) as client:
                tid = (await call(client, "start_trace"))["trace_id"]
                result = await call(client, "query_metrics", **QUERY, trace_context={"trace_id": tid})
                assert result["code"] == code
                row, = await queries(client, tid)
                assert row["error"]["code"] == code
                if code == "DATABASE_NOT_FOUND":
                    assert row["execution_status"] == "not_executed" and row["executed_sql"] is None
                else:
                    assert row["execution_status"] == "failed" and row["error"]["code"] == code
                    assert row["executed_sql"] == row["compiled_sql"] and row["duration_ms"] >= 0
                    assert await queries(client, tid, event_type="query.failed") == [row]

    asyncio.run(run())


def test_audit_inventory_and_reconciliation(standby):
    async def run():
        async with standby as client:
            await _load(client)
            baseline = await _export(client)
            tid = (await call(client, "start_trace"))["trace_id"]
            result = await call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline, trace_context={"trace_id": tid})
            rows = await queries(client, tid)
            assert result["ok"] and all(r["call_id"] == result["call_id"] for r in rows)
            assert {"audit_inventory", "audit_plan", "audit_query"} <= {r["statement_type"] for r in rows}
            assert not any(r["executed_sql"] == _SQL for r in rows)
            executed, = [r for r in rows if r["statement_type"] == "audit_query"]
            assert executed["data_version"] == baseline["data_version"]
            assert executed["data_version_status"] == "known" and not executed["snapshot_available"]
            assert executed["execution_status"] == "completed"

    asyncio.run(run())


def test_parameter_bindings_and_sql_policy(tmp_path, model_yaml_path, warehouse_db):
    log = QueryLog()
    with duckdb.connect() as conn:
        assert log.inventory(conn, "SELECT ?::INT", [5]).fetchone() == (5,)
    assert log.statements[0]["bindings"] == [{"type": "int", "value": 5}]

    async def run():
        app = server(tmp_path, TracePolicy(sql="none", arguments="none"),
                     model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            result = await call(client, "query_metrics", **QUERY, trace_context={"trace_id": tid},
                                filters=[{"field": "dim_store.city", "op": "=", "value": "hidden-filter"}])
            assert result["ok"]
            row, = await queries(client, tid)
            assert row["compiled_sql"] is row["executed_sql"] is row["bindings"] is None
            assert "hidden-filter" not in json.dumps(row)
        assert b"hidden-filter" not in (tmp_path / "traces/traces.sqlite3").read_bytes()

    asyncio.run(run())
