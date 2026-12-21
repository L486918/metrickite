from metrickite.tracing.calls import Call
from metrickite.tracing.hooks import FIELDS, capture, config, skill
from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.store import TraceStore


def send(store, event, turn="one", host="codex", sid="room", grants=FIELDS, **fields):
    return capture(store, host, dict(session_id=sid, turn_id=turn, hook_event_name=event, **fields), grants)


def test_codex_authorized_turns_late_calls_and_revisions(tmp_path):
    store = TraceStore(tmp_path)
    assert not send(store, "UserPromptSubmit", prompt="ordinary unrelated text")
    assert not send(store, "UserPromptSubmit", grants=set(), prompt="[mk:q] secret")
    assert not store.path.exists()
    context = send(store, "UserPromptSubmit", prompt="[mk:q] sales?")
    tid = store.list_traces()["traces"][0]["trace_id"]
    assert tid in context["hookSpecificOutput"]["additionalContext"]
    call = store.run_call(Call("query_metrics", "test"), {}, None, lambda: {"ok": True})
    for _ in range(2):
        send(store, "PostToolUse", tool_name="mcp__metrickite__query_metrics", tool_use_id="x",
             tool_response={"structuredContent": call})
    send(store, "Stop", last_assistant_message="First")
    send(store, "UserPromptSubmit", turn="two", prompt="[mk:q] store only")
    assert "final_answer" in store.inspect(tid)["missing_items"]
    for message in ("Revised", "Final", "Final"):
        send(store, "Stop", turn="two", last_assistant_message=message)
    data = store.inspect(tid, "calls")
    assert data["question"] == "sales?" and data["call_count"] == 1
    assert data["calls"][0]["host_tool_call_id"] == "x"
    assert [a["answer"] for a in data["answers"]] == ["First", "Revised", "Final"]
    assert data["final_answer"]["source"] == "host"
    assert "store only" in str(store.inspect(tid, "timeline"))
    assert "ordinary" not in str(store.inspect(tid, "timeline"))
    assert "PostToolUse" in config("codex")["hooks"] and "trace_id" in skill("codex")


def test_interrupt_missing_events_and_policy(tmp_path):
    store = TraceStore(tmp_path, TracePolicy(question="none", answer="none"))
    send(store, "UserPromptSubmit", prompt="[mk:q] private prompt")
    send(store, "PostToolUse", tool_name="mcp__metrickite__query_metrics", tool_response={})
    send(store, "Interrupt")
    tid = store.list_traces()["traces"][0]["trace_id"]
    summary = store.inspect(tid)
    assert summary["status"] == "interrupted" and not summary["final_answer"]
    assert "tool_calls" in summary["missing_items"]
    send(store, "UserPromptSubmit", turn="new", prompt="[mk:other] second")
    send(store, "SessionEnd", turn=None)
    assert all(t["status"] == "interrupted" for t in store.list_traces()["traces"])
    send(store, "Stop", last_assistant_message="sensitive answer")
    assert b"private prompt" not in store.path.read_bytes() and b"sensitive answer" not in store.path.read_bytes()
