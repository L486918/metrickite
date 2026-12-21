"""Stable owner-scoped history search and evidence availability checks."""

import json

from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.tracing import claims, events, frames, transforms
from metrickite.tracing.policy import fingerprint


def coverage(db, policy, result, records, sessions=None, *, check_files=False):
    tid = result["trace_id"]
    types = {r[0] for r in db.execute("SELECT DISTINCT event_type FROM events WHERE trace_id=?", (tid,))}
    missing = result["missing_items"]
    queried = "query.executed" in types
    captured, na = "captured", "not_applicable"
    gaps = set(missing)
    if not result["final_answer"] and (queried or result["answers"]):
        gaps.update(("final_answer", "answer_bindings"))
    status = {
        "user_question": captured, "clarifications": captured if "user.clarification" in types else na,
        "business_decisions": captured if "agent.decision" in types else na,
        "tool_calls": captured if result["call_count"] else na,
        "semantic_queries": captured if "query.planned" in types else na,
        "executed_sql": captured if queried or "query.failed" in types else na,
        "result_frames": captured if types & {"frame.created", "frame.read"} else na,
        "agent_transformations": captured if "agent.transform" in types else na,
        "final_answer": captured if result["final_answer"] else "unknown",
        "claim_evidence": captured if records["evidence"] else na,
        "answer_bindings": captured if records["bindings"] else na,
    }
    if "host.gap" in types:
        gaps.add("tool_calls")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='host_turns'").fetchone():
        turn = db.execute("SELECT turn_id FROM host_turns WHERE trace_id=? ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone()
        if turn and not any(a.get("turn_id") == turn[0] and a["answer_status"] == "delivered"
                            for a in result["answers"]):
            gaps.update(("final_answer", "answer_bindings"))
    if "agent.clarification" in types and "user.clarification" not in types:
        gaps.add("clarifications")
    if queried and (policy.sql != "raw" or policy.arguments != "raw"):
        gaps.add("executed_sql")
    if any(e.get("transform_id") for e in records["evidence"]) and "agent.transform" not in types:
        gaps.add("agent_transformations")
    if result["final_answer"] and result["final_answer"]["answer"] is None:
        gaps.add("final_answer")
    if check_files:
        refs = {json.loads(r[0])["frame_ref_id"] for r in db.execute(
            "SELECT payload FROM events WHERE trace_id=? AND event_type IN ('frame.created','frame.read')", (tid,))}
        refs.update(e["frame_ref_id"] for e in records["evidence"] if e.get("frame_ref_id"))
        warnings = []
        for ref in sorted(refs):
            try:
                claims.load(frames.resolve(db, ref), policy, sessions)
            except (SemanticEngineError, ValueError, TypeError, OSError) as exc:
                warnings.append({"frame_ref_id": ref, "code": getattr(exc, "code", "FRAME_UNAVAILABLE")})
        graph = transforms.expand(db, policy, tid)
        if graph["gaps"]:
            gaps.add("agent_transformations")
        if warnings:
            gaps.add("result_frames")
            if records["evidence"]:
                gaps.add("claim_evidence")
        restored = bool(refs) and not warnings
        replay = restored and not graph["gaps"] and all(
            step.get("replayable") is True for step in graph["transformations"])
        result.update(warnings=warnings, capabilities={
            "metadata_viewable": True, "frame_recoverable": restored,
            "calculation_replayable": replay, "database_reproducible": False,
            "database_reason": "snapshot_unavailable",
        })
    from metrickite.tracing.retention import expired
    for key in gaps:
        status[key] = "missing"
    if expired(db, "conversation", tid):
        for category in ("user_question", "clarifications", "business_decisions", "final_answer", "answer_bindings"):
            if status[category] != na:
                status[category] = "expired"
                gaps.add(category)
    if any(w["code"] == "FRAME_EXPIRED" for w in result.get("warnings", [])):
        status["result_frames"] = "expired"
    result.update(coverage=status, missing_items=sorted(gaps), verification_statuses=sorted({
        c["verification_status"] for c in records["claims"]}),
        capture_completeness="partial" if gaps else ("unknown" if "unknown" in status.values() else "complete"))


def search(db, policy, summary, page_size, cursor, **filters):
    if not 1 <= page_size <= 500:
        raise StructuredQueryError("INVALID_PAGE_SIZE", "Use 1 to 500.")
    scope = fingerprint([policy.owner, filters])
    before = 2**63 - 1
    if cursor:
        value, _, signature = cursor.partition(".")
        if (not value.isascii() or not value.isdigit() or len(value) > 18
                or signature != fingerprint([scope, value])):
            raise StructuredQueryError("INVALID_TRACE_CURSOR", "Use the original filters.")
        before = int(value)
    start, end = [events.utc(filters[k]) if filters.get(k) else None for k in ("start_time", "end_time")]
    results = []
    last = None
    for row in db.execute("SELECT rowid,trace_id FROM traces WHERE rowid<? AND status!='expired' ORDER BY rowid DESC", (before,)):
        tid = row["trace_id"]
        trace = summary(tid)
        if any(filters.get(k) and filters[k] != trace.get(k)
               for k in ("host_name", "conversation_id", "status", "capture_completeness")):
            continue
        if (start and trace["started_at"] < start) or (end and trace["started_at"] >= end):
            continue
        if filters.get("keyword") and filters["keyword"].casefold() not in str(trace["question"] or "").casefold():
            continue
        if filters.get("verification_status") and filters["verification_status"] not in trace["verification_statuses"]:
            continue
        if filters.get("workspace_id") or filters.get("metric"):
            matched = False
            for call in db.execute("SELECT workspace_id,tool_name,arguments FROM calls WHERE trace_id=?", (tid,)):
                if filters.get("workspace_id") and filters["workspace_id"] != call[0]:
                    continue
                args = policy.call_arguments(call[1], json.loads(call[2]))
                if filters.get("metric") and (not isinstance(args, dict) or
                        filters["metric"] not in (args.get("metrics") or []) + [args.get("metric")]):
                    continue
                matched = True
                break
            if not matched:
                continue
        if len(results) >= page_size:
            return {"ok": True, "traces": results, "next_cursor": last + "." + fingerprint([scope, last])}
        results.append(trace)
        last = str(row[0])
    return {"ok": True, "traces": results, "next_cursor": None}
