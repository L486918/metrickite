import asyncio

from fastmcp import Client

from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.store import TraceStore
from tests.test_trace_links import event
from tests.test_trace_policy import call, server


def test_revisions_after_interruption_and_host_boundary(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as c:
            tid = (await call(c, "start_trace", question="收入？"))["trace_id"]
            args = dict(trace_id=tid, status="interrupted", answer="100", answer_event_id="draft")
            assert not (await call(c, "finish_trace", **args, answer_status="delivered"))["ok"]
            first = await call(c, "finish_trace", **args)
            assert first == await call(c, "finish_trace", **args)
            assert first["capture_completeness"] == "partial"
            assert {"final_answer", "answer_bindings"} <= set(first["missing_items"])
            args["answer"] = "101"
            assert (await call(c, "finish_trace", **args))["code"] == "EVENT_CONFLICT"
            revision = event("rev", "agent.answer", answer="102")
            assert (await call(c, "record_trace_events", trace_id=tid, events=[revision]))["ok"]
            delivered = event("actual", "agent.answer", answer="103", answer_status="delivered")
            assert not (await call(c, "record_trace_events", trace_id=tid, events=[delivered]))["ok"]
        TraceStore(tmp_path / "traces").host_events(tid, [delivered])
        async with Client(server(tmp_path, TracePolicy())) as c:
            page = await call(c, "inspect_trace", trace_id=tid)
            assert page["ended_at"] == first["ended_at"] and page["status"] == "interrupted"
            assert [(a["event_id"], a["answer"]) for a in page["answers"]] == [
                ("draft", "100"), ("rev", "102"), ("actual", "103")]
            assert page["final_answer"]["source"] == "host"
            assert all(a["occurred_at"] and a["recorded_at"] for a in page["answers"])
    asyncio.run(run())


def test_disable_answer_capture(tmp_path):
    store = TraceStore(tmp_path, TracePolicy(answer="none"))
    tid = store.start()["trace_id"]
    store.host_events(tid, [event("actual", "agent.answer", answer="private-message", answer_status="delivered")])
    assert store.inspect(tid)["answers"][0]["answer"] is None
    assert b"private-message" not in store.path.read_bytes()
