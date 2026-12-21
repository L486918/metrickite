"""Deterministic checks on saved cells only. No model load, live SQL or external code."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_DOWN, localcontext
import json
from uuid import uuid4

from metrickite.errors import StructuredQueryError
from metrickite.tracing.policy import fingerprint

SCHEMA = """
CREATE TABLE IF NOT EXISTS verification_runs (
    run_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL REFERENCES traces(trace_id),
    claim_id TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS verification_claim ON verification_runs(trace_id,claim_id);
"""
ROUNDING = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN, "down": ROUND_DOWN}


class Incomplete(Exception):
    pass


class Unsupported(Exception):
    pass


def number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise Incomplete("invalid_numeric_input") from exc
    if not result.is_finite() or abs(result.adjusted()) > 100:
        raise Incomplete("numeric_range")
    return result


def rounded(value, places, method):
    if type(places) is not int or not 0 <= places <= 38 or method not in ROUNDING:
        raise Unsupported("rounding_rule")
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUNDING[method])


def display(value, spec):
    if not isinstance(spec, dict) or set(spec) - {"decimals", "rounding", "grouping", "percent"}:
        raise Unsupported("display_rule")
    places = spec.get("decimals", 2)
    percent = spec.get("percent", False)
    result = rounded(value * (100 if percent else 1), places, spec.get("rounding", "half_even"))
    return format(result, ("," if spec.get("grouping") else "") + f".{places}f") + ("%" if percent else "")


def revision(db, tid, cid):
    return fingerprint([tuple(row) for row in db.execute(
        "SELECT kind,id,details FROM claim_items WHERE trace_id=? AND claim_id=? ORDER BY kind,id", (tid, cid))])


def current(db, policy, tid, claim):
    if (policy.answer != "raw" or policy.results != "raw" or policy.arguments != "raw"
            or not db.execute("SELECT 1 FROM sqlite_master WHERE name='verification_runs'").fetchone()):
        return
    runs = [json.loads(r[0]) for r in db.execute(
        "SELECT details FROM verification_runs WHERE trace_id=? AND claim_id=? ORDER BY rowid",
        (tid, claim["claim_id"]))]
    claim["verification_runs"] = runs
    if runs:
        latest = runs[-1]
        if latest.get("revision") != revision(db, tid, claim["claim_id"]):
            return
        if latest["verification_scope"] == "full" or latest["status"] != "verified":
            claim["verification_status"] = latest["status"]


def calculate(trace, checks, read):
    kind = trace["claim"].get("claim_type")
    if kind in {"aggregate", "sum", "arithmetic", "ratio", "growth", "yoy", "unit_convert", "derived"}:
        return derived(trace, checks)
    if kind not in ("amount", "value", "number"):
        raise Unsupported("claim_type")
    if len(trace["evidence"]) != 1:
        raise Incomplete("expected_one_source")
    cells = trace["evidence"][0].get("cells", {})
    if trace["evidence"][0].get("matched_rows") != 1 or len(cells) != 1:
        raise Incomplete("expected_one_cell")
    return number(next(iter(cells.values())))


def bound_text(trace, binding):
    """Resolve Unicode offsets or a 1-based data cell in a Markdown pipe table."""
    if binding.get("artifact_id"):
        # File coordinates are reported by the producer. Never parse or execute external content.
        return None
    answer = next((a.get("answer") for a in trace["answers"]
                   if a["event_id"] == binding.get("answer_event_id")), None)
    if not isinstance(answer, str):
        raise Incomplete("answer_unavailable")
    loc = binding.get("location", {})
    if "start" in loc or "end" in loc:
        start, end = loc.get("start"), loc.get("end")
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(answer):
            raise Incomplete("invalid_text_range")
        return answer[start:end]
    if answer.strip() == str(binding["display_value"]):
        return answer.strip()
    if binding.get("location_type") == "markdown":
        tables = []
        rows = []
        for line in answer.splitlines() + [""]:
            if "|" in line:
                rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
            elif rows:
                if len(rows) >= 2 and all(cell.strip(":- ") == "" for cell in rows[1]):
                    tables.append(rows[2:])
                rows = []
        index = loc.get("table_index", 0 if len(tables) == 1 else None)
        row, col = loc.get("row"), loc.get("column")
        if all(type(k) is int for k in (index, row, col)) and index >= 0 and row > 0 and col > 0:
            try:
                return tables[index][row-1][col-1]
            except IndexError:
                pass
    raise Incomplete("unresolved_answer_location")


def check_display(trace, result, actual, *, rank=False):
    if not trace["bindings"] and result["verification_scope"] == "display":
        raise Incomplete("no_display_binding")
    for binding in trace["bindings"]:
        if "display_value" not in binding:
            raise Incomplete("missing_display")
        bid = binding["binding_id"]
        if binding.get("raw_value") is not None and not isinstance(actual, list):
            result["checks"].append({"check": "raw_value", "binding_id": bid,
                                     "passed": number(binding["raw_value"]) == actual})
        rendered = bound_text(trace, binding)
        if rendered is not None:
            result["checks"].append({"check": "answer_text", "binding_id": bid,
                                     "observed": rendered, "passed": rendered == str(binding["display_value"])})
        expected = str(actual) if rank else display(actual, binding.get("format_spec", {}))
        result["checks"].append({"check": "display", "binding_id": bid, "expected": expected,
                                 "observed": binding["display_value"],
                                 "passed": expected == str(binding["display_value"])})


def evaluate(trace, result, read):
    blocking = [gap for gap in trace["gaps"] if not (
        result["verification_scope"] in {"raw_value", "calculation"} and gap.startswith("artifact_"))]
    if blocking:
        raise Incomplete(", ".join(blocking))
    scope, checks = result["verification_scope"], result["checks"]
    if trace["claim"].get("claim_type") in ("rank", "top_n"):
        ranking(trace, result, read)
        if scope in {"display", "full"}:
            check_display(trace, result, result["computed_value"], rank=True)
            if not all(check["passed"] for check in checks):
                result.update(status="mismatch", reason="ranking_or_display_differs")
        return
    actual = calculate(trace, checks, read)
    declared = number(result["declared_value"])
    result.update(computed_value=str(actual), difference=str(declared - actual))
    if scope != "display":
        checks.append({"check": "declared_value", "passed": declared == actual})
    if scope in {"display", "full"}:
        check_display(trace, result, actual)
    passed = all(item["passed"] for item in checks)
    result.update(status="verified" if passed else "mismatch", reason="matched" if passed else "value_differs")


def verify(db, trace, scope, read):
    if scope not in ("full", "raw_value", "calculation", "display"):
        raise StructuredQueryError("INVALID_VERIFICATION_SCOPE", "Use full, raw_value, calculation or display.")
    claim = trace["claim"]
    result = {"run_id": uuid4().hex, "trace_id": trace["trace_id"], "claim_id": claim["claim_id"],
              "verified_at": datetime.now(timezone.utc).isoformat(), "rule_version": "1.1",
              "revision": revision(db, trace["trace_id"], claim["claim_id"]),
              "verification_scope": scope, "declared_value": claim.get("value"), "computed_value": None,
              "difference": None, "checks": [], "evidence": [e["evidence_id"] for e in trace["evidence"]]}
    try:
        with localcontext() as ctx:
            ctx.prec = 128
            evaluate(trace, result, read)
    except Incomplete as exc:
        result.update(status="insufficient_evidence", reason=str(exc))
    except Unsupported as exc:
        result.update(status="unsupported", reason=str(exc))
    except Exception as exc:
        # Keep an audit record while excluding exception messages and user data.
        result.update(status="error", reason=type(exc).__name__)
    result["verification_status"] = result["status"]
    db.execute("INSERT INTO verification_runs VALUES (?,?,?,?)",
               (result["run_id"], result["trace_id"], result["claim_id"], json.dumps(result)))
    return {"ok": True, **result}


def derived(trace, checks):
    """Consume evidence in declared input order, checking the graph against the submitted formula."""
    from datetime import date
    import operator

    graph = trace["transformations"]
    if not graph:
        raise Incomplete("transformation_required")
    kind = trace["claim"]["claim_type"]
    operations = [step for step in graph if step["operation"] not in {"round", "format"}]
    final = (operations or graph)[-1]
    required = {"sum": "aggregate", "aggregate": "aggregate", "arithmetic": "arithmetic",
                "ratio": "ratio", "yoy": "compare", "growth": "compare", "unit_convert": "unit_convert"}
    if kind in required and final["operation"] != required[kind]:
        raise Incomplete("claim_operation_mismatch")
    if kind in {"yoy", "growth"} and final.get("parameters", {}).get("formula") != kind:
        raise Incomplete("period_formula_mismatch")
    values = {}
    evidence = trace["evidence"]
    used = set()
    for step in graph:
        op, params = step["operation"], step.get("parameters", {})
        if op == "custom":
            raise Unsupported("custom")
        ordered = []
        ids = params.get("evidence_ids")
        if ids is not None and (not isinstance(ids, list) or len(ids) != len(step["inputs"])):
            raise Incomplete("input_mapping")
        for index, part in enumerate(step["inputs"]):
            field, key = next(iter(part.items()))
            if field in {"transform_id", "output_id"}:
                if (field, key) not in values:
                    raise Incomplete("missing_intermediate")
                ordered.append(values[field, key])
                continue
            if field != "frame_ref_id":
                raise Unsupported("requires_cell_references")
            sources = [e for e in evidence if e.get("frame_ref_id") == key
                       and (ids is None or e["evidence_id"] == ids[index])]
            if len(sources) != 1 or len(sources[0].get("cells", {})) != 1:
                raise Incomplete("ambiguous_input")
            e = sources[0]
            if op == "compare":
                period = params.get("current_period" if index == 0 else "baseline_period")
                starts = [(q.get("query") or {}).get("start_date") for q in e.get("queries", [])
                          if isinstance(q.get("query"), dict)]
                if any(stamp and stamp != period for stamp in [e.get("period"), *starts]):
                    raise Incomplete("input_period_mismatch")
            unit = e.get("unit")
            if not unit:
                raise Incomplete("input_unit")
            used.add(e["evidence_id"])
            raw = next(iter(e["cells"].values()))
            if raw is None:
                if step.get("null_policy") == "zero":
                    raw = 0
                elif step.get("null_policy") == "exclude" and op == "aggregate":
                    continue
                else:
                    raise Incomplete("null_input")
            ordered.append((number(raw), unit))
        if not ordered or len({u for _, u in ordered}) != 1:
            raise Incomplete("missing_or_incompatible_units")
        args, unit = [x for x, _ in ordered], ordered[0][1]
        if op == "aggregate" and params.get("function") == "sum":
            result = sum(args)
        elif op in {"ratio", "compare", "arithmetic"}:
            if len(args) != 2:
                raise Incomplete("two_inputs_required")
            a, b = args
            formula = params.get("formula")
            if op == "arithmetic":
                functions = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}
                if formula not in functions:
                    raise Unsupported("arithmetic_formula")
                if formula == "*":
                    unit += "*" + unit
                if formula == "/":
                    if not b:
                        raise Incomplete("zero_denominator")
                    unit = "ratio"
                result = functions[formula](a, b)
            else:
                if not b:
                    raise Incomplete("zero_denominator")
                if op == "ratio" and formula == "numerator/denominator":
                    result = a / b
                elif op == "compare" and formula in ("yoy", "growth"):
                    try:
                        current_period = date.fromisoformat(params["current_period"])
                        baseline = date.fromisoformat(params["baseline_period"])
                    except (ValueError, TypeError, KeyError) as exc:
                        raise Incomplete("period_definition") from exc
                    if (current_period <= baseline or not params.get("grain") or
                            (formula == "yoy" and (current_period.year != baseline.year + 1 or
                             current_period.timetuple()[1:3] != baseline.timetuple()[1:3]))):
                        raise Incomplete("incompatible_periods")
                    result = (a - b) / b
                else:
                    raise Unsupported("ratio_or_comparison_rule")
                unit = "ratio"
        elif op == "unit_convert" and len(args) == 1:
            target = params.get("target_unit")
            scales = {"CNY": Decimal(1), "元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(10)**8}
            if unit not in scales or target not in scales:
                raise Unsupported("unit_conversion")
            factor = scales[unit] / scales[target]
            if "factor" in params and number(params["factor"]) != factor:
                checks.append({"check": "conversion_factor", "expected": str(factor), "passed": False})
            result, unit = args[0] * factor, target
        elif op == "round" and len(args) == 1:
            result = rounded(args[0], step.get("precision"), step.get("rounding"))
        else:
            raise Unsupported("operation")
        values["transform_id", step["transform_id"]] = values["output_id", step["output_id"]] = (result, unit)
        checks.append({"check": op, "transform_id": step["transform_id"], "inputs": list(map(str, args)),
                       "result": str(result), "unit": unit, "passed": True})
    if used != {e["evidence_id"] for e in evidence if e.get("frame_ref_id")}:
        raise Incomplete("unmapped_inputs")
    if trace["claim"].get("unit") != unit:
        checks.append({"check": "output_unit", "expected": unit, "passed": False})
    return result


def ranking(trace, result, read):
    import pandas as pd
    from metrickite.runtime.executor import to_json_scalar

    claim = trace["claim"]
    candidates = [e for e in trace["evidence"] if e.get("evidence_type") == "candidates"]
    if len(candidates) != 1 or candidates[0].get("scope") != "global":
        raise Incomplete("global_candidate_set")
    ev = candidates[0]
    df, meta = read(ev["frame_ref_id"])
    if (meta.get("frame_complete") is not True or meta.get("limit_truncated") is not False
            or len(df) < 2 or ev.get("row_selector")):
        raise Incomplete("incomplete_candidate_set")
    params = {}
    for step in trace["transformations"]:
        if step["operation"] not in {"rank", "sort", "select_top_n"}:
            raise Unsupported("ranking_input_operation")
        if any(p.get("frame_ref_id", ev["frame_ref_id"]) != ev["frame_ref_id"] or "batch_id" in p
               for p in step["inputs"]):
            raise Incomplete("candidate_source")
        params.update(step.get("parameters", {}))
    if not {"key", "metric", "direction", "ties", "null_keys", "null_values"} <= params.keys():
        raise Incomplete("ranking_rules")
    key, metric = params["key"], params["metric"]
    if not {key, metric} <= set(ev["columns"]):
        raise Incomplete("ranking_columns")
    if (params["direction"] not in ("asc", "desc") or params["ties"] not in ("dense", "competition", "ordinal")
            or params["null_keys"] not in ("include", "exclude")
            or params["null_values"] not in ("first", "last", "exclude")):
        raise Unsupported("ranking_policy")
    present, nulls, seen = [], [], set()
    for name, amount in df[[key, metric]].itertuples(index=False, name=None):
        name = None if pd.isna(name) else to_json_scalar(name)
        if name in (None, "") and params["null_keys"] == "exclude":
            continue
        if name in seen:
            raise Incomplete("ambiguous_candidate_key")
        seen.add(name)
        if pd.isna(amount):
            if params["null_values"] != "exclude":
                nulls.append((name, None))
        else:
            present.append((name, number(amount)))
    # Python's stable sort preserves persisted row order as the final tie breaker.
    present.sort(key=lambda pair: pair[1], reverse=params["direction"] == "desc")
    ordered = nulls + present if params["null_values"] == "first" else present + nulls
    if not ordered:
        raise Incomplete("empty_candidates")
    result["checks"].append({"check": "candidate_scope", "passed": True, "count": len(ordered), "rules": params})
    if claim["claim_type"] == "rank":
        if "target" not in claim:
            raise Incomplete("target")
        rank, dense, prior = 0, 0, object()
        for idx, (name, value) in enumerate(ordered, 1):
            if value != prior or params["ties"] == "ordinal":
                dense += 1
                rank = dense if params["ties"] == "dense" else idx
            prior = value
            if name == claim["target"]:
                break
        else:
            raise Incomplete("target_not_found")
        actual = rank
        result["difference"] = str(number(claim.get("value")) - rank)
        passed = number(claim["value"]) == rank
    else:
        n, boundary = params.get("n"), params.get("boundary")
        if type(n) is not int or n < 1 or boundary not in ("exact", "include_ties"):
            raise Incomplete("top_n_boundary")
        if not isinstance(claim.get("value"), list):
            raise Incomplete("ordered_members")
        if boundary == "include_ties":
            while n < len(ordered) and ordered[n][1] == ordered[n - 1][1]:
                n += 1
        actual = [x[0] for x in ordered[:n]]
        passed = claim["value"] == actual
        result["difference"] = {"missing": [x for x in actual if x not in claim["value"]],
                                "unexpected": [x for x in claim["value"] if x not in actual]}
    result.update(computed_value=actual, status="verified" if passed else "mismatch",
                  reason="matched" if passed else "ranking_differs")
    result["checks"].append({"check": claim["claim_type"], "passed": passed, "expected": actual})
