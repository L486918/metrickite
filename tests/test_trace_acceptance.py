"""Synthetic three-channel acceptance through FastMCP, no LLM or production data."""

import asyncio

import duckdb
from fastmcp import Client
import pytest

from metrickite.errors import StructuredQueryError
from metrickite.tracing.retention import Retention, purge
from metrickite.tracing.store import TraceStore
from tests.test_result_delivery import MODEL
from tests.test_trace_artifacts import file
from tests.test_trace_links import event
from tests.test_trace_policy import call, server, TracePolicy
from tests.test_trace_value import ledger, query, amount


def brands(root):
    model, db = root / "model.yaml", root / "sales.duckdb"
    model.write_text(MODEL.replace("account", "brand").replace("datatype: Integer, dimension",
                     "datatype: String, dimension").replace("      - {name: credit", """
      - {name: channel, expression: {sql: channel}, datatype: String, dimension: {is_time: false}}
      - {name: credit"""))
    with duckdb.connect(str(db)) as con:
        con.execute("""CREATE TABLE ledger AS
            SELECT CASE WHEN i=356 THEN NULL ELSE printf('B%03d',i) END AS brand,
                   channel, DATE '2024-01-01' AS booked_on, 12000.00::DECIMAL(20,2) AS credit
            FROM range(1,357) t(i) CROSS JOIN (VALUES ('store'),('web'),('partner')) c(channel);
            INSERT INTO ledger SELECT brand,channel,booked_on,345.67 FROM ledger""")
    return server(root, TracePolicy(), model_path=model, db_path=db)


def test_three_channels_host_delivery_offline_and_scope(tmp_path, monkeypatch):
    async def run():
        store = TraceStore(tmp_path / "traces")
        async with Client(brands(tmp_path)) as c:
            tid = (await call(c, "start_trace", question="三个渠道按品牌统计销售额"))["trace_id"]
            events = [event("ask", "agent.clarification", question="同名品牌如何处理？"),
                      event("ok", "user.clarification", answer="同名合并，空品牌单列"),
                      event("rule", "agent.decision", basis="user_confirmation", choice="按品牌名汇总",
                            rationale="已确认", confirmation_event_id="ok")]
            assert (await call(c, "record_trace_events", trace_id=tid, events=events))["ok"]
            data = {"claims": [], "evidence": [], "bindings": []}
            for channel in ("store", "web", "partner"):
                result = await call(c, "query_metrics", metrics=["receipts"], dimensions=["ledger.brand"],
                                    filters=[{"field": "ledger.channel", "op": "=", "value": channel}],
                                    order_by=[{"field": "ledger.brand", "nulls": "last"}],
                                    trace_context={"trace_id": tid})
                assert result["ok"], result
                assert result["returned_row_count"] == 50 and result["row_count"] == 356
                assert result["frame_complete"] and not result["result_complete"]
                ref = result["frame_ref_id"]
                full = await call(c, "get_frame", frame_ref_id=ref, delivery_mode="full", trace_context={"trace_id": tid})
                assert full["rows"][-1]["ledger.brand"] is None and full["rows"][50]["ledger.brand"] == "B051"
                entry = amount(ref, channel)
                entry["evidence"][0]["row_selector"] = {"ledger.brand": "B051"}
                entry["bindings"][0]["location"]["table_id"] = channel
                for key in data:
                    data[key].extend(entry[key])
            store.host_events(tid, [event("actual", "agent.answer", answer_status="delivered",
                                          answer="门店 12,345.67，网店 12,345.67，合作方 12,345.67")])
            result = await call(c, "finish_trace", trace_id=tid, status="completed", answer_event_id="actual", **data)
            assert result["capture_completeness"] == "complete" and result["unverified_claim_count"] == 3
        (tmp_path / "sales.duckdb").unlink()
        (tmp_path / "model.yaml").unlink()
        monkeypatch.setattr(duckdb, "connect", lambda *a, **kw: pytest.fail("unexpected live query"))
        async with Client(server(tmp_path, TracePolicy())) as c:
            assert len((await call(c, "trace_value", trace_id=tid, value="12,345.67"))["candidates"]) == 3
            for channel in ("store", "web", "partner"):
                trace = await call(c, "trace_value", binding_id="b"+channel)
                assert trace["question"] and trace["context"][-1]["payload"]["confirmation_event_id"] == "ok"
                evidence = trace["evidence"][0]
                assert evidence["cells"] == {"receipts": "12345.67"}
                sql = evidence["queries"][0]
                assert channel in sql["executed_sql"] and sql["query"]["metrics"] == ["receipts"]
                assert sql["business_scope"]["metrics"]["receipts"]
            assert (await call(c, "inspect_trace", trace_id=tid))["call_count"] == 6
    asyncio.run(run())


def test_independent_ttl_and_shared_source(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            await call(c, "finish_trace", trace_id=tid, status="completed", answer="private answer",
                       artifacts=[file("report")], **amount(ref))
            other = (await call(c, "start_trace"))["trace_id"]
            await call(c, "get_frame", frame_ref_id=ref, trace_context={"trace_id": other})
            store = TraceStore(tmp_path / "traces")
            purge(store, Retention(conversation_days=0))
            assert not store.list_traces(keyword="到账")["traces"]
            assert "private answer" not in str(store.inspect(tid, "timeline"))
            assert store.inspect(tid)["coverage"]["final_answer"] == "expired"
            assert store.inspect(tid, "coverage")["capabilities"]["frame_recoverable"]
            assert not purge(store, Retention(frame_days=0, artifact_days=0))["warnings"]
            assert store.inspect(tid, "artifacts")["artifacts"][0]["status"] == "expired"
            assert store.inspect(other, "coverage")["coverage"]["result_frames"] == "expired"
            assert "FRAME_EXPIRED" in store.trace_value(binding_id="ba")["gaps"]
            assert not (await call(c, "get_frame", frame_ref_id=ref, delivery_mode="export"))["ok"]
            purge(store, Retention(metadata_days=0))
            with pytest.raises(StructuredQueryError, match="expired"):
                store.inspect(tid)
            assert [r["trace_id"] for r in store.list_traces()["traces"]] == [other]
    asyncio.run(run())
