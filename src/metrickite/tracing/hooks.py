"""Trusted local host adapters. No transcript reads, implicit opt-in or global current trace."""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shlex
import sys

from metrickite.errors import SemanticEngineError
from metrickite.tracing.context import TraceContext
from metrickite.tracing.policy import TracePolicy, fingerprint
from metrickite.tracing.store import TraceStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS host_tools (
    session_key TEXT NOT NULL,
    host_id TEXT NOT NULL,
    route TEXT NOT NULL REFERENCES host_turns(route) ON DELETE CASCADE,
    PRIMARY KEY(session_key,host_id)
);
CREATE TABLE IF NOT EXISTS host_turns (
    route TEXT PRIMARY KEY,
    session_key TEXT NOT NULL,
    trace_id TEXT NOT NULL REFERENCES traces(trace_id),
    turn_id TEXT NOT NULL,
    closed INTEGER DEFAULT 0
);
"""
HOSTS = {"codex": ("UserPromptSubmit", "PostToolUse", "Interrupt", "Stop", "SessionEnd")}
HOSTS["claude"] = HOSTS["codex"] + ("PreToolUse", "PostToolUseFailure", "StopFailure")
FIELDS = {"question", "clarifications", "calls", "answer"}
PREFIX = re.compile(r"^\[mk:([A-Za-z0-9_-]{1,64})\]\s+(.+)$", re.S)
MANAGEMENT = {"start_trace", "finish_trace", "inspect_trace", "list_traces", "record_trace_events",
              "trace_value", "verify_claim"}


def tool_result(raw):
    if isinstance(raw, list):
        raw = {"content": raw}
    if not isinstance(raw, dict):
        return {}
    structured = raw.get("structuredContent") or raw.get("structured_content")
    if isinstance(structured, dict):
        return structured
    if "call_id" in raw:
        return raw
    for block in raw.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                value = json.loads(block["text"])
            except (TypeError, ValueError, KeyError):
                continue
            if isinstance(value, dict) and "call_id" in value:
                return value
    return {}


def capture(store, host, packet, grants):
    """A tagged prompt authorizes only this turn. Reuse the tag for a clarification."""
    sid, turn = packet.get("session_id"), packet.get("turn_id")
    event = packet.get("hook_event_name")
    nested = bool(packet.get("agent_id"))
    if (not grants or not grants <= FIELDS or event not in HOSTS[host] or not isinstance(sid, str)
            or not sid or (nested and not (host == "claude" and event == "PostToolUse"))):
        return {}
    session_key = fingerprint([host, sid])
    if event == "SessionEnd" and not turn and store.path.exists():
        with store._transaction(write=True) as db:
            turns = list(db.execute("SELECT turn_id FROM host_turns WHERE session_key=? AND closed=0",
                                    (session_key,)))
        for active in turns:
            capture(store, host, {**packet, "turn_id": active[0]}, grants)
        return {}
    if host == "claude":
        mapping = packet.get("tool_use_id")
        if event in ("PostToolUse", "PostToolUseFailure") and mapping and not turn and store.path.exists():
            with store._transaction(write=True) as db:
                bound = db.execute("""SELECT turn_id FROM host_turns JOIN host_tools USING(route)
                                     WHERE host_tools.session_key=? AND host_id=?""",
                                   (session_key, mapping)).fetchone()
            if bound:
                turn = bound[0]
        # Some versions omit the turn on Stop and PostToolUse. A session alone is
        # insufficient if two tagged turns are open. Nested tools need explicit scope.
        if event == "UserPromptSubmit":
            if not PREFIX.fullmatch(packet.get("prompt") or ""):
                if store.path.exists():
                    capture(store, host, {"session_id": sid, "hook_event_name": "SessionEnd"}, grants)
                return {}
            turn = turn or fingerprint([session_key, packet["prompt"], packet.get("prompt_id")])
        elif not turn or nested:
            if not store.path.exists():
                return {}
            explicit = ((packet.get("tool_input") or {}).get("trace_context") or {}).get("trace_id")
            if not explicit:
                explicit = tool_result(packet.get("tool_response")).get("trace_id")
            if nested and not explicit:
                return {}
            with store._transaction(write=True) as db:
                candidates = list(db.execute("""SELECT turn_id,trace_id FROM host_turns WHERE session_key=?
                    AND (closed=0 OR ? IS NOT NULL) AND (? IS NULL OR trace_id=?) AND (? IS NULL OR turn_id=?)""",
                    (session_key, explicit, explicit, explicit, turn, turn)))
            if event == "PostToolUse" and not explicit and not turn:
                if len(candidates) == 1 and "calls" in grants and packet.get("tool_name", "").startswith("mcp__metrickite__"):
                    # A delayed receipt may belong to another turn in the same session.
                    report(store, candidates[0]["trace_id"], candidates[0]["turn_id"], "host.gap",
                           {"reason": "missing_call_context"}, packet.get("tool_use_id"))
                return {}
            if not candidates or (len(candidates) != 1 and not explicit):
                return {}
            turn = candidates[-1][0]
    if not isinstance(turn, str) or not turn:
        return {}
    route = fingerprint([host, sid, turn])
    if event == "UserPromptSubmit":
        match = PREFIX.fullmatch(packet.get("prompt") or "")
        if not match:
            return {}
        tag, text = match.groups()
        tid = fingerprint([store.policy.owner, host, sid, tag])[:32]
        trace = store.start(trace_id=tid, host_name=host, host_session_id=sid, conversation_id=sid)
        with store._transaction(write=True) as db:
            prior = db.execute("SELECT trace_id FROM host_turns WHERE route=?", (route,)).fetchone()
            if prior and prior[0] != tid:
                return {}
            db.execute("INSERT OR IGNORE INTO host_turns VALUES (?,?,?,?,0)", (route, session_key, tid, turn))
            first = db.execute("SELECT route FROM host_turns WHERE trace_id=? ORDER BY rowid LIMIT 1",
                               (tid,)).fetchone()[0] == route
        if trace["status"] in {"waiting_for_user", "interrupted"}:
            store.transition(TraceContext(tid, turn_id=turn), "running")
        if first and "question" in grants:
            report(store, tid, turn, "user.question", {"question": text})
        elif not first and "clarifications" in grants:
            report(store, tid, turn, "user.clarification", {"answer": text})
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext":
            f"MetricKite trace_id={tid}. Pass trace_context with this trace_id to MetricKite business tools. "
            "Record decisions and evidence. Only report proposed answers."}}

    if not store.path.exists():
        return {}
    with store._transaction(write=True) as db:
        row = db.execute("SELECT * FROM host_turns WHERE route=?", (route,)).fetchone()
    if not row:
        return {}
    tid = row["trace_id"]
    if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        tool = packet.get("tool_name", "")
        if "calls" not in grants or not tool.startswith("mcp__metrickite__") or tool.split("__")[-1] in MANAGEMENT:
            return {}
        if event == "PreToolUse":
            if packet.get("tool_use_id"):
                with store._transaction(write=True) as db:
                    db.execute("INSERT OR IGNORE INTO host_tools VALUES (?,?,?)",
                               (session_key, packet["tool_use_id"], route))
            return {}
        result = tool_result(packet.get("tool_response"))
        cid = result.get("call_id")
        mapping = packet.get("tool_use_id")
        if not cid:
            report(store, tid, turn, "host.gap", {"reason": "missing_call_id"}, mapping)
            return {}
        payload = {"call_id": cid}
        if mapping:
            payload["host_tool_call_id"] = mapping
        try:
            report(store, tid, turn, "trace.call_linked", payload, cid)
        except SemanticEngineError:
            report(store, tid, turn, "host.gap", {"reason": "unresolved_call"}, cid)
    elif event in ("Stop", "StopFailure", "Interrupt", "SessionEnd"):
        answer = packet.get("last_assistant_message")
        if event == "Stop" and isinstance(answer, str) and answer.strip() and "answer" in grants:
            report(store, tid, turn, "agent.answer", {"answer_status": "delivered", "answer": answer})
        if not row["closed"]:
            status = {"Stop": "completed", "StopFailure": "failed"}.get(event, "interrupted")
            if store.inspect(tid)["status"] in {"running", "waiting_for_user"}:
                store.transition(TraceContext(tid, turn_id=turn), status)
            with store._transaction(write=True) as db:
                db.execute("UPDATE host_turns SET closed=1 WHERE route=?", (route,))
    return {}


def report(store, tid, turn, kind, payload, key=None):
    event_id = fingerprint(["host", tid, turn, kind, key, payload])
    with store._transaction(write=False) as db:
        previous = db.execute("SELECT occurred_at FROM events WHERE event_id=?", (event_id,)).fetchone()
    store.host_events(tid, [{
        "event_id": event_id, "schema_version": "1.0", "event_type": kind,
        "occurred_at": previous[0] if previous else datetime.now(timezone.utc).isoformat(),
        "payload": {**payload, "turn_id": turn},
    }])


def config(host):
    command = shlex.join([sys.executable, "-m", "metrickite.tracing.hooks", host])
    return {"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]
                      for event in HOSTS[host]}}


def skill(host):
    return f"""---
name: metrickite-trace
description: Trace explicitly tagged MetricKite analyses in {host}.
---
Only for a prompt starting with [mk:topic] and a trace_id supplied by the host.
Use the same topic for follow-up clarification. Use a different topic for a new analysis.
Pass trace_context.trace_id on business calls. Keep returned call_id and frame_ref_id.
Log business decisions, confirmation references and structured transformations with record_trace_events.
Use agent.answer with proposed status and bind each claim to that exact version.
Preserve raw decimals, candidate completeness, units and display coordinates. Verify before publication.
Never assert host delivery. Report missing evidence if a hook or tool response is unavailable.
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=HOSTS)
    parser.add_argument("--config", action="store_true")
    parser.add_argument("--skill", action="store_true")
    args = parser.parse_args()
    if args.config:
        print(json.dumps(config(args.host), indent=2))
        return
    if args.skill:
        print(skill(args.host))
        return
    grants = set(filter(None, os.getenv("METRICKITE_HOST_CAPTURE", "").split(",")))
    if not grants:
        return
    try:
        store = TraceStore(os.getenv("METRICKITE_TRACES_DIR", ".metrickite/traces"), TracePolicy.from_env())
        output = capture(store, args.host, json.load(sys.stdin), grants)
        if output:
            print(json.dumps(output))
    except (OSError, SemanticEngineError, TypeError, ValueError, AttributeError):
        print("MetricKite hook capture unavailable.", file=sys.stderr)


if __name__ == "__main__":
    main()
