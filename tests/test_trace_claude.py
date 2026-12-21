from concurrent.futures import ThreadPoolExecutor
import json

from metrickite.tracing.calls import Call
from metrickite.tracing.hooks import config, skill
from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.store import TraceStore
from tests.test_trace_codex import send


def claude(store, kind, turn=None, **kw):
    return send(store, kind, host="claude", turn=turn, **kw)


def test_missing_turn_nested_failure_and_delayed_calls(tmp_path):
    store = TraceStore(tmp_path)
    claude(store, "UserPromptSubmit", prompt="[mk:order] query", turn="t1")
    tid = store.list_traces()["traces"][0]["trace_id"]
    tool = "mcp__metrickite__query_metrics"
    call = store.run_call(Call("query_metrics", "test"), {}, None, lambda: {"ok": True})
    args = dict(tool_use_id="host-call", tool_name=tool, tool_response=[{"type": "text", "text": json.dumps(call)}])
    claude(store, "PostToolUse", agent_id="nested", **args)
    assert store.inspect(tid)["call_count"] == 0
    claude(store, "PostToolUse", agent_id="nested", tool_input={"trace_context": {"trace_id": tid}}, **args)
    claude(store, "Stop", last_assistant_message="First answer")
    claude(store, "PostToolUse", turn="t1", **args)
    assert store.inspect(tid)["call_count"] == 1
    claude(store, "UserPromptSubmit", prompt="[mk:order] weekly")
    claude(store, "Stop", last_assistant_message="Second answer")
    assert len(store.inspect(tid)["answers"]) == 2
    assert "weekly" in str(store.inspect(tid, "timeline"))
    claude(store, "UserPromptSubmit", prompt="[mk:new] report", turn="t3")
    claude(store, "PostToolUseFailure", tool_name=tool, tool_use_id="bad")
    claude(store, "StopFailure", last_assistant_message="error text")
    failed = store.list_traces()["traces"][0]
    assert failed["status"] == "failed" and not failed["final_answer"] and "tool_calls" in failed["missing_items"]
    assert "StopFailure" in config("claude")["hooks"] and "claude" in skill("claude")


def test_concurrent_and_ambiguous_routes(tmp_path):
    store = TraceStore(tmp_path, TracePolicy(question="redacted"))
    def session(name):
        claude(store, "UserPromptSubmit", prompt="[mk:sales] secret", sid=name, turn="1")
        claude(store, "Stop", sid=name, last_assistant_message=name)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(session, ["one", "two"]))
    for record in store.list_traces()["traces"]:
        assert record["question"] == "[REDACTED]"
        assert record["final_answer"]["answer"] == record["host_session_id"]
    for turn in ("a", "b"):
        claude(store, "UserPromptSubmit", prompt=f"[mk:{turn}] item", turn=turn)
    claude(store, "Stop", last_assistant_message="uncertain")
    claude(store, "UserPromptSubmit", prompt="unrelated")
    claude(store, "Stop", last_assistant_message="unrelated")
    assert b"uncertain" not in store.path.read_bytes() and b"unrelated" not in store.path.read_bytes()
