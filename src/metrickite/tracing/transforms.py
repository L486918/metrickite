"""Structured reports of external processing. No evaluation of user expressions."""

from graphlib import CycleError, TopologicalSorter
import json

from metrickite.errors import StructuredQueryError

SCHEMA = """
CREATE TABLE IF NOT EXISTS transformations (
    trace_id TEXT REFERENCES traces(trace_id),
    transform_id TEXT NOT NULL,
    output_id TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY(trace_id,transform_id),
    UNIQUE(trace_id,output_id)
);
"""
OPS = {"concat", "join", "deduplicate", "filter", "sort", "rank", "select_top_n", "aggregate", "arithmetic",
       "ratio", "compare", "round", "format", "unit_convert", "custom"}
INPUTS = {"frame_ref_id", "batch_id", "transform_id", "output_id"}


def protect(policy, item):
    if policy.results == policy.arguments == policy.answer == "raw":
        return item
    return {k: item[k] for k in ("transform_id", "output_id", "operation", "inputs", "source")}


def register(db, policy, tid, data):
    def valid(v):
        return isinstance(v, str) and v.strip()

    key = data.get("transform_id")
    inputs, output = data.get("inputs"), data.get("output_id", key)
    if (not valid(key) or not valid(output) or not valid(data.get("operation")) or data["operation"] not in OPS
            or not isinstance(inputs, list) or not inputs or not isinstance(data.get("parameters", {}), dict)
            or any(not isinstance(i, dict) or len(i) != 1 or not set(i) <= INPUTS
                   or not valid(next(iter(i.values()))) for i in inputs)
            or set(data) - {"transform_id", "operation", "inputs", "output_id", "parameters", "precision",
                            "rounding", "null_policy", "duplicate_policy", "error_policy", "description",
                            "limitations", "replayable", "executor"}):
        raise StructuredQueryError("INVALID_TRANSFORM", "Provide a supported operation and typed input references.")
    item = dict(data, source="agent", output_id=output)
    if item["operation"] == "custom":
        item["replayable"] = False
        item.pop("parameters", None)
        item.setdefault("limitations", "External operation, replay disabled.")
    cursor = db.execute("INSERT OR IGNORE INTO transformations VALUES (?,?,?,?)",
                        (tid, key, output, json.dumps(protect(policy, item))))
    if not cursor.rowcount:
        raise StructuredQueryError("TRANSFORM_CONFLICT", "Transform or output ID already used.")
    expand(db, policy, tid, [key])
    return {"transform_id": key, "output_id": output}


def expand(db, policy, tid, roots=None):
    from metrickite.tracing.events import protected
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='transformations'").fetchone():
        return {"transformations": [], "batches": [], "gaps": []}
    nodes = {r[0]: protect(policy, json.loads(r[1])) for r in db.execute(
        "SELECT transform_id,details FROM transformations WHERE trace_id=? ORDER BY rowid", (tid,))}
    outputs = {v["output_id"]: k for k, v in nodes.items()}
    graph = TopologicalSorter()
    pending = list(nodes if roots is None else roots)
    seen, batches, gaps = set(), {}, []
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        if key not in nodes:
            gaps.append("missing_transform:" + key)
            continue
        graph.add(key)
        for part in nodes[key]["inputs"]:
            field, ref = next(iter(part.items()))
            if field == "batch_id":
                row = db.execute("""SELECT payload FROM events WHERE trace_id=? AND call_id=?
                                   AND event_type='result.delivered' AND source='metrickite'""", (tid, ref)).fetchone()
                if row:
                    batches[ref] = protected(policy, "result.delivered", json.loads(row[0]))
                else:
                    gaps.append("missing_batch:" + ref)
            elif field == "frame_ref_id":
                if not db.execute("SELECT 1 FROM frame_refs WHERE frame_ref_id=?", (ref,)).fetchone():
                    gaps.append("missing_frame:" + ref)
            else:
                if field == "output_id" and ref not in outputs:
                    gaps.append("missing_output:" + ref)
                    continue
                parent = outputs[ref] if field == "output_id" else ref
                graph.add(key, parent)
                pending.append(parent)
    try:
        steps = [nodes[key] for key in graph.static_order() if key in nodes]
    except CycleError as exc:
        raise StructuredQueryError("TRANSFORM_CYCLE", "Transformation references must be acyclic.") from exc
    return {"transformations": steps, "batches": list(batches.values()), "gaps": gaps}


def frame_inputs(graph):
    refs = {part["frame_ref_id"] for step in graph["transformations"]
            for part in step["inputs"] if "frame_ref_id" in part}
    return refs | {batch["frame_ref_id"] for batch in graph["batches"]}


def availability(db, policy, sessions, refs):
    from metrickite.errors import SemanticEngineError
    from metrickite.tracing import claims, frames
    warnings = []
    for ref in sorted(refs):
        try:
            claims.load(frames.resolve(db, ref), policy, sessions)
        except (SemanticEngineError, ValueError, TypeError, OSError) as exc:
            warnings.append({"frame_ref_id": ref, "code": getattr(exc, "code", "FRAME_UNAVAILABLE")})
    return warnings
