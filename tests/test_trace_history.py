import asyncio

from fastmcp import Client

from tests.test_trace_policy import call, server, TracePolicy
from tests.test_trace_value import ledger, amount, query


def test_owner_history_filters_cursor_and_capabilities(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tids = []
            for i in range(3):
                tid, ref = await query(c)
                tids.insert(0, tid)
                await call(c, "finish_trace", trace_id=tid, status="completed", answer="12,345.67",
                           **amount(ref, str(i)))
            workspace = (await call(c, "inspect_trace", trace_id=tid, view="calls"))["calls"][0]["workspace_id"]
            args = dict(keyword="到账", workspace_id=workspace, metric="receipts", status="completed",
                        verification_status="unverified", capture_completeness="partial", page_size=1,
                        start_time="2020-01-01T00:00:00Z", end_time="2120-01-01T00:00:00Z")
            page = await call(c, "list_traces", **args)
            seen = [page["traces"][0]["trace_id"]]
            await call(c, "start_trace", host_name="codex", conversation_id="room")
            assert len((await call(c, "list_traces", host_name="codex", conversation_id="room"))["traces"]) == 1
            assert not (await call(c, "list_traces", metric="other"))["traces"]
            assert (await call(c, "list_traces", cursor=page["next_cursor"]))["code"] == "INVALID_TRACE_CURSOR"
            while page["next_cursor"]:
                page = await call(c, "list_traces", cursor=page["next_cursor"], **args)
                seen.append(page["traces"][0]["trace_id"])
            assert seen == tids
        (tmp_path / "warehouse.duckdb").unlink()
        async with Client(server(tmp_path, TracePolicy())) as c:
            data = await call(c, "inspect_trace", trace_id=tid, view="coverage")
            assert len(data["coverage"]) == 11 and data["coverage"]["final_answer"] == "missing"
            assert data["coverage"]["executed_sql"] == "captured"
            assert data["capabilities"]["frame_recoverable"] and not data["capabilities"]["database_reproducible"]
            for f in tmp_path.rglob("*.parquet"):
                f.unlink()
            data = await call(c, "inspect_trace", trace_id=tid, view="coverage")
            assert not data["capabilities"]["frame_recoverable"] and data["warnings"]
    asyncio.run(run())
