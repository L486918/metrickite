import asyncio
import base64
import sqlite3

from fastmcp import Client

from metrickite.runtime import frame_reader
from tests.test_trace_links import event
from tests.test_trace_policy import call, server, TracePolicy
from tests.test_trace_value import ledger, query


def file(key, kind="csv", **kw):
    return dict(artifact_id=key, kind=kind, name="sales", version=key, content_base64="YWJj", **kw)


def test_export_offline_over_capacity(tmp_path, monkeypatch):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            _, limited = await query(c, limit=100)
        (tmp_path / "warehouse.duckdb").unlink()
        monkeypatch.setattr(frame_reader, "MAX_RESPONSE_BYTES", 2048)
        async with Client(server(tmp_path, TracePolicy())) as c:
            for source, count, complete in [(ref, 356, True), (limited, 100, False)]:
                result = await call(c, "get_frame", frame_ref_id=source, delivery_mode="export",
                                    trace_context={"trace_id": tid})
                assert result["frame_complete"] is complete and result["result_complete"] is complete
                assert "rows" not in result and "_csv" not in result
                page = await call(c, "inspect_trace", trace_id=tid, view="artifacts", download=True,
                                  artifact_id=result["artifact_id"])
                entry = page["artifacts"][0]
                assert entry["status"] == "available" and entry["frame_ref_id"] == source
                assert len(base64.b64decode(entry["content_base64"]).splitlines()) == count + 1
    asyncio.run(run())


def test_integrity_expiry_and_owner(tmp_path):
    async def run():
        owner = TracePolicy("a", "w")
        async with Client(server(tmp_path, owner)) as c:
            tid = (await call(c, "start_trace"))["trace_id"]
            events = [event(k, "agent.artifact", **file(k, k)) for k in ("csv", "html", "chart", "excel")]
            assert (await call(c, "record_trace_events", trace_id=tid, events=events))["ok"]
            assert (await call(c, "finish_trace", trace_id=tid, status="completed",
                               artifacts=[file("old", expires_at="2021-01-01T00:00:00Z")]))["ok"]
            with sqlite3.connect(owner.directory(tmp_path / "traces") / "traces.sqlite3") as db:
                db.execute("UPDATE artifacts SET content=NULL WHERE artifact_id='html'")
                db.execute("UPDATE artifacts SET content=x'00' WHERE artifact_id='csv'")
            page = await call(c, "inspect_trace", trace_id=tid, view="artifacts")
            assert [a["status"] for a in page["artifacts"]] == [
                "changed", "missing", "available", "available", "expired"]
        for policy in (TracePolicy("b", "w"), TracePolicy("a", "w", artifacts="none")):
            async with Client(server(tmp_path, policy)) as c:
                assert not (await call(c, "inspect_trace", trace_id=tid, view="artifacts"))["ok"]
    asyncio.run(run())
