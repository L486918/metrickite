"""Regression cases for evidence, delivery, authorization and late reports."""

import asyncio
from decimal import Decimal

from fastmcp import Client
import pandas as pd
import pytest

from metrickite.errors import StructuredQueryError
from metrickite.runtime import frame_reader
from metrickite.runtime.delivery import format_amount
from metrickite.runtime.session import SessionStore
from metrickite.tracing.calls import Call
from metrickite.tracing.retention import Retention, purge
from metrickite.tracing.store import TraceStore
from metrickite.tracing.verification import display
from tests.test_trace_artifacts import file
from tests.test_trace_claude import claude
from tests.test_trace_links import event
from tests.test_trace_policy import call, TracePolicy
from tests.test_trace_transforms import step
from tests.test_trace_value import ledger, query, amount


def test_injected_cells_answer_text_and_revision(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            data = amount(ref)
            fake = dict(data["evidence"][0], evidence_type="candidates", cells={"receipts": "999"})
            assert not (await call(c, "finish_trace", trace_id=tid, status="completed",
                                   claims=data["claims"], evidence=[fake]))["ok"]
            data["bindings"][0].update(location_type="text", location={"start": 0, "end": 9})
            store = TraceStore(tmp_path / "traces")
            store.host_events(tid, [event("v1", "agent.answer", answer_status="delivered",
                                          answer="12,345.67 12,345.94")])
            assert (await call(c, "finish_trace", trace_id=tid, status="completed", answer_event_id="v1", **data))["ok"]
            assert (await call(c, "verify_claim", trace_id=tid, claim_id="a"))["status"] == "verified"
            extra = dict(data["bindings"][0], binding_id="second", location={"start": 10, "end": 19}, answer_event_id="v1")
            store.record_events(tid, [event("extra", "agent.claim", bindings=[extra])])
            trace = await call(c, "trace_value", claim_id="a")
            assert trace["verification_status"] == "unverified" and len(trace["claim"]["verification_runs"]) == 1
            result = await call(c, "verify_claim", trace_id=tid, claim_id="a")
            assert result["status"] == "mismatch"
            assert any(r["check"] == "answer_text" and not r["passed"] for r in result["checks"])
    asyncio.run(run())


def test_partial_artifact_and_indirect_expiry_under_tightened_policy(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            data = amount(ref)
            data["bindings"].append(dict(data["bindings"][0], binding_id="artifact", artifact_id="sales",
                                         location_type="csv", location={"row_id": 51, "field": "receipts"}))
            assert (await call(c, "finish_trace", trace_id=tid, status="completed", answer="12,345.67",
                               artifacts=[file("sales")], **data))["ok"]
            store = TraceStore(tmp_path / "traces", sessions=tmp_path / "sessions")
            other = store.start()["trace_id"]
            store.record_events(other, [step("step", "sort", [{"frame_ref_id": ref}]),
                event("claim", "agent.claim", claims=[{"claim_id": "calc"}], evidence=[
                    dict(claim_id="calc", evidence_id="indirect", transform_id="step")])])
            purge(store, Retention(artifact_days=0))
            trace = store.trace_value(claim_id="a")
            assert trace["gaps"] == ["artifact_expired"] and trace["evidence"][0]["cells"]
            assert store.verify_claim(tid, "a", "raw_value")["status"] == "verified"
            assert store.verify_claim(tid, "a")["status"] == "insufficient_evidence"
            sid = store.resolve_frame(ref)["session_id"]
            locked = TraceStore(tmp_path / "traces", TracePolicy(results="none"), tmp_path / "sessions")
            assert not purge(locked, Retention(frame_days=0))["warnings"]
            assert not list(tmp_path.rglob("*.parquet"))
            assert "FRAME_EXPIRED" in store.trace_value(claim_id="calc")["gaps"]
            assert store.inspect(other, "coverage")["coverage"]["result_frames"] == "expired"
            page = await call(c, "inspect_session", session_id=sid)
            assert page["ok"] and page["frames"][0]["operation"] == "expired"
    asyncio.run(run())


def test_late_tool_receipt_never_guesses_foreign_turn(tmp_path):
    store = TraceStore(tmp_path)
    tool = "mcp__metrickite__query_metrics"
    claude(store, "UserPromptSubmit", prompt="[mk:a] A", turn="a")
    claude(store, "PreToolUse", tool_name=tool, tool_use_id="known")
    responses = [store.run_call(Call("query_metrics", "w"), {}, None, lambda: {"ok": True}) for _ in range(2)]
    claude(store, "Stop", last_assistant_message="A")
    claude(store, "UserPromptSubmit", prompt="[mk:b] B", turn="b")
    for key, reply in zip(("known", "unmapped"), responses):
        claude(store, "PostToolUse", tool_name=tool, tool_use_id=key, tool_response=reply)
    b, a = store.list_traces()["traces"]
    assert a["call_count"] == 1 and b["call_count"] == 0
    assert store.standalone()["calls"][0]["call_id"] == responses[1]["call_id"]


def test_budget_float32_and_unknown_completeness(tmp_path, monkeypatch):
    sessions = SessionStore(tmp_path)
    sessions.save_frame("one", pd.DataFrame({"v": pd.Series([12345.5], dtype="float32")}),
                        operation="manual", catalog_version="v1")
    page = frame_reader.read_frame(sessions, "one", "f_001", format="display")
    assert page["rows"][0]["v"] == "12,345.50"
    assert frame_reader.read_frame(sessions, "one", "f_001", delivery_mode="export")["result_complete"] is None
    assert display(Decimal("1.005"), {"grouping": True}) == format_amount(Decimal("1.005"), "v")
    monkeypatch.setattr(frame_reader, "MAX_RESPONSE_BYTES", 128)
    with pytest.raises(StructuredQueryError, match="budget"):
        frame_reader.read_frame(sessions, "one", "f_001", delivery_mode="export")


def test_real_markdown_coordinates_and_ranking_text(tmp_path):
    from tests.test_trace_ranking import verify

    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            result = await verify(c, tid, ref, "rank", 51, target=51, ties="ordinal",
                                  columns=("ledger.account", "receipts"))
            assert result["status"] == "verified"
            binding = dict(binding_id="rank-display", claim_id="rank", location_type="text",
                           location={"start": 1, "end": 3}, display_value="51")
            await call(c, "finish_trace", trace_id=tid, status="completed", answer="第52名", bindings=[binding])
            result = await call(c, "verify_claim", trace_id=tid, claim_id="rank")
            assert result["status"] == "mismatch"
            data = amount(ref)
            data["bindings"][0]["location"].update(row=1, column=2)
            md = "|账户|金额|\n|---|---|\n|51|12,345.67|"
            await call(c, "finish_trace", trace_id=tid, status="completed", answer=md, **data)
            assert (await call(c, "verify_claim", trace_id=tid, claim_id="a"))["status"] == "verified"
    asyncio.run(run())
