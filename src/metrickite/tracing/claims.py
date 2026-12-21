"""Immutable conclusion, evidence and display coordinates within an owner-scoped store."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.tracing import artifacts, frames, queries, transforms, verification
from metrickite.tracing.events import protected

SCHEMA = """
CREATE TABLE IF NOT EXISTS claim_items (
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    trace_id TEXT NOT NULL REFERENCES traces(trace_id),
    claim_id TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY(kind,id)
);
CREATE INDEX IF NOT EXISTS claim_trace ON claim_items(trace_id,claim_id,kind);
"""
RESOLVED = {"cells", "matched_rows", "candidate_count", "queries", "frame", "verified",
            "verification_status", "verification_runs", "source"}
KEYS = {"claims": "claim_id", "evidence": "evidence_id", "bindings": "binding_id"}


def require(condition, message):
    if not condition:
        raise StructuredQueryError("INVALID_CLAIM", message)


def visible(policy, kind, data):
    keep = {"claim_id", "answer_event_id", "binding_id", "evidence_id", "frame_ref_id", "transform_id",
            "artifact_id", "event_ref"}
    if (policy.results != "raw" or policy.answer != "raw" or policy.arguments != "raw"
            or (data.get("artifact_id") and policy.artifacts != "raw")):
        return {k: v for k, v in data.items() if k in keep}
    return data


def register(db, policy, tid, payload):
    data = dict(payload)
    if "claim_id" in data:
        data["claims"] = [{k: data.pop(k) for k in list(data) if k not in KEYS}]
    require(data and set(data) <= set(KEYS), "Send claims, evidence or bindings.")
    refs = {}
    for kind, key in KEYS.items():
        rows = data.get(kind, [])
        require(isinstance(rows, list), "Expected a list.")
        refs[kind] = []
        for raw in rows:
            require(isinstance(raw, dict), "Expected a structured item.")
            row = dict(raw)
            require(not RESOLVED.intersection(row),
                    "Verification and source are assigned by the server.")
            for field in ("claim_id", key):
                require(isinstance(row.get(field), str) and row[field].strip(), "A stable ID is required.")
            if kind != "claims":
                parent = db.execute("SELECT details FROM claim_items WHERE trace_id=? AND kind='claims' AND id=?",
                                    (tid, row["claim_id"])).fetchone()
                require(parent, "Claim unavailable in this analysis.")
            version = row.get("answer_event_id")
            if version is not None:
                require(isinstance(version, str) and db.execute(
                    "SELECT 1 FROM events WHERE trace_id=? AND event_type='agent.answer' AND event_id=?",
                    (tid, version)).fetchone(), "Answer version unavailable.")
            if kind == "bindings":
                aid = row.get("artifact_id")
                if aid is None:
                    require(version and json.loads(parent[0]).get("answer_event_id", version) == version,
                            "Bind a single answer version.")
                else:
                    require(isinstance(aid, str) and aid, "Provide artifact_id.")
                    info = artifacts.inspect(db, policy, tid, aid)["artifacts"][0]
                    require(info["status"] == "available", "Cannot bind an unavailable artifact.")
                    artifacts.validate_location(info, row)
                    row["artifact_version"] = info["version"]
                loc = row.get("location")
                require(isinstance(loc, dict) and loc and "display_value" in row, "Missing display coordinate.")
                if row.get("location_type") == "markdown":
                    require({"table_id", "row", "column"} <= set(loc), "Supply table_id, row and column.")
            if kind == "evidence":
                require(isinstance(row.get("row_selector", {}), dict) and isinstance(row.get("columns", []), list)
                        and all(isinstance(c, str) for c in row.get("columns", [])), "Invalid cell selector.")
                for field in ("frame_ref_id", "transform_id", "event_ref"):
                    require(field not in row or isinstance(row[field], str), "Invalid evidence reference.")
            saved = visible(policy, kind, row)
            prev = db.execute("SELECT trace_id,details FROM claim_items WHERE kind=? AND id=?",
                              (kind, row[key])).fetchone()
            if prev:
                require(prev[0] == tid and json.loads(prev[1]) == saved, "Immutable item already exists.")
            else:
                db.execute("INSERT INTO claim_items VALUES (?,?,?,?,?)",
                           (kind, row[key], tid, row["claim_id"], json.dumps(saved, allow_nan=False)))
            refs[kind].append(row[key])
    return refs


def items(db, policy, tid):
    result = {k: [] for k in KEYS}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='claim_items'").fetchone():
        return result
    for row in db.execute("SELECT kind,details FROM claim_items WHERE trace_id=? ORDER BY rowid", (tid,)):
        kind = row["kind"]
        item = visible(policy, kind, json.loads(row["details"]))
        if kind == "claims":
            item["verification_status"] = "unverified"
            verification.current(db, policy, tid, item)
        result[kind].append(item)
    return result


def load(origin, policy, sessions):
    from metrickite.runtime.session import SessionStore

    if policy.results != "raw":
        raise StructuredQueryError("ACCESS_DENIED", "No raw result access.")
    directory = sessions if policy.restricted else origin["directory"] or sessions
    if not directory or not origin["content_hash"]:
        raise StructuredQueryError("FRAME_UNAVAILABLE", "Frame has no accessible snapshot.")
    observer = frames.FrameLog(expected_ref=origin["frame_ref_id"])
    store = SessionStore(Path(directory), create=False, policy=policy, frames=observer)
    if store.store_id != origin["store_id"]:
        raise StructuredQueryError("FRAME_STORE_MISMATCH", "Store unavailable.")
    return store.load_frame(origin["session_id"], origin["frame_id"], preserve_decimal=True)[0]


def source(db, policy, sessions, ev, gaps):
    from metrickite.runtime.frame_reader import _cell

    result = {k: v for k, v in ev.items() if k not in RESOLVED}
    try:
        origin = frames.resolve(db, ev["frame_ref_id"])
        result["frame"] = {k: origin[k] for k in origin.keys() if k not in ("directory", "metadata")}
        result["frame"].update(json.loads(origin["metadata"]))
        result["queries"] = [queries._protect(policy, json.loads(r[0])) for r in db.execute(
            "SELECT details FROM sql_executions WHERE call_id=?", (origin["generation_call_id"],))]
        df = load(origin, policy, sessions)
        dims, cols = ev.get("row_selector", {}), ev.get("columns", [])
        if not cols or not set(cols).union(dims) <= set(df.columns):
            gaps.append("missing_columns")
        elif ev.get("evidence_type") == "candidates":
            result["candidate_count"] = len(df)
        elif not dims:
            gaps.append("missing_selector")
        else:
            for field, value in dims.items():
                df = df.loc[df[field].isna() if value is None else df[field] == value]
            result["matched_rows"] = len(df)
            if len(df) == 1:
                result["cells"] = {c: _cell(df[c].iloc[0], c, set()) for c in cols}
            else:
                gaps.append("ambiguous_row" if len(df) else "row_not_found")
    except SemanticEngineError as exc:
        gaps.append(exc.code)
    except (ValueError, OSError, TypeError, KeyError):
        gaps.append("frame_unavailable")
    return result


def same_value(left, right):
    try:
        return Decimal(str(left).replace(",", "")) == Decimal(str(right).replace(",", ""))
    except InvalidOperation:
        return left == right


def resolve_trace(db, tid, binding_id, claim_id, artifact_id=None):
    if artifact_id is not None:
        row = db.execute("SELECT trace_id FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
        if not row or not row[0] or tid not in (None, row[0]):
            raise StructuredQueryError("ARTIFACT_NOT_FOUND", "Artifact unavailable.")
        tid = row[0]
    for kind, key in (("bindings", binding_id), ("claims", claim_id)):
        if key is None:
            continue
        row = db.execute("SELECT trace_id FROM claim_items WHERE kind=? AND id=?", (kind, key)).fetchone()
        if not row or tid not in (None, row[0]):
            raise StructuredQueryError("CLAIM_NOT_FOUND", "Reference unavailable.")
        tid = row[0]
    require(tid, "Supply a claim, binding or trace ID.")
    return tid


def lookup(db, policy, sessions, summary, *, binding_id=None, claim_id=None, location=None,
           value=None, answer_event_id=None, artifact_id=None, artifact_version=None):
    tid = summary["trace_id"]
    attached = {}
    if artifact_id:
        info = artifacts.inspect(db, policy, tid, artifact_id)["artifacts"][0]
        if artifact_version is not None and artifact_version != info["version"]:
            raise StructuredQueryError("ARTIFACT_VERSION_MISMATCH", "Wrong file version.")
        attached[artifact_id] = info
    records = items(db, policy, tid)
    matches = [b for b in records["bindings"]
               if (not binding_id or b["binding_id"] == binding_id)
               and (not artifact_id or b.get("artifact_id") == artifact_id)
               and (not claim_id or b["claim_id"] == claim_id)
               and (not answer_event_id or b.get("answer_event_id") == answer_event_id)
               and (location is None or b.get("location") == location)
               and (value is None or any(same_value(value, b.get(k)) for k in ("display_value", "raw_value")))]
    for match in matches:
        aid = match.get("artifact_id")
        if aid and aid not in attached:
            attached[aid] = artifacts.inspect(db, policy, tid, aid)["artifacts"][0]
    invalid = [a for a in attached.values() if a["status"] != "available"]
    if invalid and (binding_id or artifact_id):
        return {"ok": True, "trace_id": tid, "artifacts": invalid,
                "gaps": ["artifact_" + a["status"] for a in invalid]}
    if binding_id or location is not None or value is not None or not claim_id:
        if len(matches) != 1:
            return {"ok": True, "trace_id": tid, "candidates": matches, "ambiguous": len(matches) > 1,
                    "gaps": ["ambiguous_binding" if matches else "binding_not_found"]}
        claim_id = matches[0]["claim_id"]
    claim = next((c for c in records["claims"] if c["claim_id"] == claim_id), None)
    require(claim, "Claim unavailable.")
    evidence = [e for e in records["evidence"] if e["claim_id"] == claim_id]
    gaps = [] if evidence else ["claim_evidence"]
    gaps.extend("artifact_" + a["status"] for a in invalid)
    sources = []
    for ev in evidence:
        if ev.get("frame_ref_id"):
            sources.append(source(db, policy, sessions, ev, gaps))
        else:
            sources.append(ev)
            if not ev.get("transform_id"):
                gaps.append("missing_frame_ref")
    graph = transforms.expand(db, policy, tid, [e["transform_id"] for e in evidence if e.get("transform_id")])
    gaps.extend(graph.pop("gaps"))
    extra_refs = transforms.frame_inputs(graph) - {e.get("frame_ref_id") for e in evidence}
    graph["input_warnings"] = transforms.availability(db, policy, sessions, extra_refs)
    gaps.extend(w["code"] for w in graph["input_warnings"])
    if gaps and claim["verification_status"] == "verified":
        claim["verification_status"] = "insufficient_evidence"
    context = []
    for row in db.execute("""SELECT event_id,event_type,payload,source FROM events WHERE trace_id=?
                             AND event_type IN ('agent.decision','agent.assumption','user.clarification',
                             'agent.clarification') ORDER BY sequence_no""", (tid,)):
        context.append({**dict(row), "payload": protected(policy, row["event_type"], json.loads(row["payload"]))})
    return {**graph, "artifacts": list(attached.values()), "ok": True, "trace_id": tid, "question": summary["question"], "context": context,
            "answers": summary["answers"], "claim": claim, "bindings": matches, "evidence": sources,
            "verification_status": claim["verification_status"], "gaps": list(dict.fromkeys(gaps))}
