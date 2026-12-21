import asyncio
from concurrent.futures import ThreadPoolExecutor

from fastmcp import Client

from metrickite.errors import StructuredQueryError
from metrickite.tracing.calls import Call
from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.store import TraceStore
from tests.test_trace_calls import QUERY
from tests.test_trace_policy import call, server


def event(key, kind, /, **payload):
    return dict(schema_version="1.0", event_id=key, occurred_at="2026-01-01T00:00:00Z",
                event_type=kind, payload=payload)


def test_link_success_failure_and_replay(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        async with Client(server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)) as c:
            success = await call(c, "query_metrics", **QUERY)
            failure = await call(c, "query_metrics", metrics=["missing"])
            tid = (await call(c, "start_trace"))["trace_id"]
            prev = await call(c, "list_traces", view="unlinked_calls")
            assert [x["call_id"] for x in prev["calls"]] == [success["call_id"], failure["call_id"]]
            for i, reply in enumerate([success, failure, success]):
                link = event(str(i), "trace.call_linked", call_id=reply["call_id"], host_tool_call_id="host"+str(i%2))
                assert (await call(c, "record_trace_events", trace_id=tid, events=[link]))["committed"]
            assert not (await call(c, "list_traces", view="unlinked_calls"))["calls"]
            page = await call(c, "inspect_trace", trace_id=tid, view="calls")
            assert (page["call_count"], page["failed_call_count"]) == (2, 1)
            for before, after in zip(prev["calls"], page["calls"]):
                assert after["host_tool_call_id"]
                for k in ("started_at", "ended_at", "status", "arguments", "response_summary"):
                    assert before[k] == after[k]
            lineage = await call(c, "inspect_trace", trace_id=tid, view="lineage")
            assert success["frame_ref_id"] in str(lineage)
    asyncio.run(run())


def test_concurrent_link_and_rollback(tmp_path):
    store = TraceStore(tmp_path)
    tids = [store.start()["trace_id"] for _ in range(2)]
    cid = store.run_call(Call("test", "w"), {}, None, lambda: {"ok": True})["call_id"]

    def attach(tid):
        try:
            store.record_events(tid, [event(tid, "trace.call_linked", call_id=cid)])
            return "ok"
        except StructuredQueryError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attach, tids)) == ["CALL_LINK_CONFLICT", "ok"]
    assert sum(store.inspect(t)["call_count"] for t in tids) == 1
