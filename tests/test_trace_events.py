"""Atomic agent reporting over FastMCP, including references and late submissions."""

import asyncio
import json

from fastmcp import Client

from metrickite.tracing.policy import TracePolicy
from tests.test_trace_policy import call, server


def event(key, kind="user.question", *, minute=1, **payload):
    return dict(schema_version="1.0", event_id=key, event_type=kind,
                occurred_at=f"2026-01-02T08:{minute:02d}:00+08:00", payload=payload or {"text": "hello"})


def test_decisions_timeline_paging_and_corrections(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as client:
            trace = await call(client, "start_trace")
            tid = trace["trace_id"]
            batch = [
                event("q", text="销售额"), event("ask", "agent.clarification", text="按哪个渠道？"),
                event("confirm", "user.clarification", answer="门店", minute=2),
                event("intent", "agent.intent", intent="按品牌汇总", event_refs=["q"]),
                event("assume", "agent.assumption", assumption="自然年"),
                event("decide", "agent.decision", choice="门店", rationale="用户确认",
                      basis="user_confirmation", confirmation_event_id="confirm", minute=3),
            ]
            for basis in ("model_definition", "enterprise_policy", "historical_analysis", "agent_assumption"):
                batch.append(event(basis, "agent.decision", basis=basis, choice="合并品牌",
                                   rationale="口径", event_refs=["intent"], minute=4))
            args = dict(trace_id=tid, events=batch, batch_id="first")
            added = await call(client, "record_trace_events", **args)
            assert added["committed"] and added["written"] == [e["event_id"] for e in batch]
            again = await call(client, "record_trace_events", **args)
            assert again["existing"] == added["written"] and not again["written"]
            decisions = await call(client, "inspect_trace", trace_id=tid, view="decisions")
            assert decisions["event_ids"] == added["written"][5:]
            assert decisions["events"][0]["payload"]["confirmation_event_id"] == "confirm"
            assert all(e["source"] == "agent" for e in decisions["events"])
            assert decisions["question"] == "销售额"
            window = await call(client, "inspect_trace", trace_id=tid, view="timeline",
                                start_time="2026-01-02T00:02:00Z", end_time="2026-01-02T00:03:00Z")
            assert window["event_ids"] == ["confirm"]
            assert window["events"][0]["occurred_at"] == "2026-01-02T00:02:00.000000+00:00"
            assert window["events"][0]["recorded_at"] != window["events"][0]["occurred_at"]
            done = await call(client, "finish_trace", trace_id=tid, status="completed")
            correction = {**event("fix", "agent.assumption", assumption="财年", minute=0),
                          "correction_of": "assume"}
            stored = await call(client, "record_trace_events", trace_id=tid, events=[correction])
            assert stored["committed"]
        async with Client(server(tmp_path, TracePolicy())) as client:
            args = dict(trace_id=tid, view="timeline", page_size=3)
            page = await call(client, "inspect_trace", **args)
            assert page["status"] == "completed" and page["ended_at"] == done["ended_at"]
            invalid = await call(client, "inspect_trace", **args, cursor=page["next_cursor"], event_type="user.question")
            assert invalid["code"] == "INVALID_TRACE_CURSOR"
            items = page["events"]
            while page["next_cursor"]:
                page = await call(client, "inspect_trace", **args, cursor=page["next_cursor"])
                items.extend(page["events"])
            assert [e["event_id"] for e in items] == done["event_ids"] + ["fix"]
            assert items == sorted(items, key=lambda e: e["sequence_no"])
            assert items[-1]["correction_of"] == "assume"
            only = await call(client, "inspect_trace", **args, event_type="agent.assumption")
            assert [e["payload"]["assumption"] for e in only["events"]] == ["自然年", "财年"]

    asyncio.run(run())


def test_rejection_rolls_back_batch_and_rejects_forgery(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as client:
            first = await call(client, "start_trace")
            tid = first["trace_id"]
            other = (await call(client, "start_trace"))["trace_id"]
            await call(client, "record_trace_events", trace_id=other, events=[event("foreign", "user.clarification")])
            invalid = await call(client, "record_trace_events", trace_id=tid, events=[event("valid"), None])
            assert not invalid["committed"] and invalid["rejected"][0]["index"] == 1
            for bad in [
                {"schema_version": "2.0"}, {"source": "metrickite"}, {"source": "host"},
                {"event_type": "query.executed"}, {"event_type": "agent.answer"},
                {"payload": {"text": "qa", "verification_status": "verified"}},
                {"payload": {"text": "qa", "answer_status": "delivered"}},
                {"occurred_at": "2026-01-01"}, {"trace_id": other}, {"correction_of": "foreign"},
                {"call_id": "unavailable"}, {"span_id": "1" * 16},
                {"event_type": "agent.decision", "payload": {"basis": "user_confirmation", "choice": "x",
                 "rationale": "y", "confirmation_event_id": "foreign"}},
                {"event_type": "agent.decision", "payload": {"basis": "user_confirmation", "choice": "x",
                 "rationale": "y", "confirmation_event_id": "valid"}},
            ]:
                response = await call(client, "record_trace_events", trace_id=tid,
                                      events=[event("valid"), {**event("bad"), **bad}])
                assert not response["committed"] and not response["written"]
                assert response["rejected"][0]["index"] == 1 and response["rejected"][0]["event_id"] == "bad"
                assert await call(client, "inspect_trace", trace_id=tid) == first
            repeated = await call(client, "record_trace_events", trace_id=tid, batch_id="one",
                                  events=[event("one"), event("one")])
            assert repeated["written"] == repeated["existing"] == ["one"]
            conflict = await call(client, "record_trace_events", trace_id=tid,
                                  events=[event("two"), event("one", text="different")])
            assert conflict["code"] == "EVENT_CONFLICT" and conflict["rejected"][0]["index"] == 1
            conflict = await call(client, "record_trace_events", trace_id=tid, batch_id="one", events=[event("two")])
            assert conflict["code"] == "BATCH_CONFLICT"
            assert (await call(client, "inspect_trace", trace_id=tid))["event_ids"] == first["event_ids"] + ["one"]

    asyncio.run(run())


def test_concurrent_retries_protect_sensitive_events(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy(question="none", clarifications="redacted",
                                                       decisions="summary"))) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            batch = [event("question", question="secret-question"),
                     event("user", "user.clarification", answer="secret-answer"),
                     event("decision", "agent.decision", choice="secret-choice", rationale="secret-reason",
                           basis="user_confirmation", confirmation_event_id="user")]
            replies = await asyncio.gather(*(call(client, "record_trace_events", trace_id=tid, events=batch)
                                             for _ in range(6)))
            assert sum(len(r["written"]) for r in replies) == 3
            assert sum(len(r["existing"]) for r in replies) == 15
            result = await call(client, "inspect_trace", trace_id=tid, view="timeline")
            assert "secret-" not in json.dumps(result)
            assert result["events"][-1]["payload"]["confirmation_event_id"] == "user"
            conflict = await call(client, "record_trace_events", trace_id=tid,
                                  events=[event("question", question="changed")])
            assert conflict["code"] == "EVENT_CONFLICT"
        assert b"secret-" not in (tmp_path / "traces/traces.sqlite3").read_bytes()

    asyncio.run(run())
