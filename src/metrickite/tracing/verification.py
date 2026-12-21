"""Deterministic checks on saved cells only. No model load, live SQL or external code."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_DOWN, localcontext
import json
from uuid import uuid4

from metrickite.errors import StructuredQueryError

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
    result = rounded(value * (100 if percent else 1), places, spec.get("rounding", "half_up"))
    return format(result, ("," if spec.get("grouping") else "") + f".{places}f") + ("%" if percent else "")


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
        if latest["verification_scope"] == "full" or latest["status"] != "verified":
            claim["verification_status"] = latest["status"]


def calculate(trace, checks, read):
    kind = trace["claim"].get("claim_type")
    if kind not in ("amount", "value", "number"):
        raise Unsupported("claim_type")
    if len(trace["evidence"]) != 1:
        raise Incomplete("expected_one_source")
    cells = trace["evidence"][0].get("cells", {})
    if len(cells) != 1:
        raise Incomplete("expected_one_cell")
    return number(next(iter(cells.values())))


def evaluate(trace, result, read):
    if trace["gaps"]:
        raise Incomplete(", ".join(trace["gaps"]))
    scope, checks = result["verification_scope"], result["checks"]
    actual = calculate(trace, checks, read)
    declared = number(result["declared_value"])
    result.update(computed_value=str(actual), difference=str(declared - actual))
    if scope != "display":
        checks.append({"check": "declared_value", "passed": declared == actual})
    if scope in {"display", "full"}:
        if not trace["bindings"] and scope == "display":
            raise Incomplete("no_display_binding")
        for binding in trace["bindings"]:
            if "display_value" not in binding:
                raise Incomplete("missing_display")
            if binding.get("raw_value") is not None:
                checks.append({"check": "raw_value", "binding_id": binding["binding_id"],
                               "passed": number(binding["raw_value"]) == actual})
            expected = display(actual, binding.get("format_spec", {}))
            checks.append({"check": "display", "binding_id": binding["binding_id"], "expected": expected,
                           "observed": binding["display_value"], "passed": expected == binding["display_value"]})
    passed = all(item["passed"] for item in checks)
    result.update(status="verified" if passed else "mismatch", reason="matched" if passed else "value_differs")


def verify(db, trace, scope, read):
    if scope not in ("full", "raw_value", "calculation", "display"):
        raise StructuredQueryError("INVALID_VERIFICATION_SCOPE", "Use full, raw_value, calculation or display.")
    claim = trace["claim"]
    result = {"run_id": uuid4().hex, "trace_id": trace["trace_id"], "claim_id": claim["claim_id"],
              "verified_at": datetime.now(timezone.utc).isoformat(), "rule_version": "1.0",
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
