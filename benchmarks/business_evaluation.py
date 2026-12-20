"""Evaluate frozen CLI trials with independent, ordered, full-frame baselines."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, localcontext
import json

from .automatic_modeling import IntegrityError
from .business import save
from .scoring import check_sums


@dataclass(frozen=True)
class Question:
    name: str
    scope: str
    year: int
    dimensions: tuple[str, ...]
    metrics: tuple[str, ...]  # first is the ranking amount
    sql: str  # independent SELECT ordered by raw amount desc, dimensions asc NULLS LAST
    role: str
    date: str
    year_field: str
    acceptance: str
    start: str
    end: str
    observed_dates: dict = field(default_factory=dict)
    required_edges: tuple[tuple[str, str, str, str], ...] = ()

    def summary(self, rows):
        return {**asdict(self), "reference": summarize(self, rows)}


def summarize(q, rows):
    with localcontext() as ctx:
        ctx.prec = 60
        totals = {
            m: str(sum((Decimal(str(r[m])) for r in rows if r[m] is not None), Decimal(0)))
            for m in q.metrics
        }
    return {"groups": len(rows), "totals": totals,
            "null_groups": sum(any(r[k] is None for k in q.dimensions) for r in rows),
            "rank_19": rows[18] if len(rows) >= 19 else None}


def references(conn, suite):
    """Execute the evaluator's trusted queries once, without reading any model."""
    cases = []
    for q in suite(conn):
        columns = (*q.dimensions, *q.metrics)
        if not q.metrics or not q.dimensions or len(set(columns)) != len(columns):
            raise ValueError(f"Invalid reference columns: {q.name}")
        rows = [dict(zip(columns, row, strict=True)) for row in conn.execute(q.sql).fetchall()]
        cases.append((q, rows))
    names = {q.name for q, _ in cases}
    keys = {(q.scope, q.role, q.year, q.dimensions, q.metrics) for q, _ in cases}
    if len(names) != len(cases) or len(keys) != len(cases):
        raise ValueError("Duplicate evaluation question")
    if not {"A5", "A6", "holdout"} <= {q.acceptance for q, _ in cases}:
        raise ValueError("Require known regressions and a distinct holdout")
    return cases


def _scope(trial, q):
    paths, terms = {}, {}
    if trial.mode == "agent_assisted":
        declared = trial.scopes.get(q.scope)
        if not declared or set(declared["metrics"]) != set(q.metrics):
            raise ValueError(f"Missing or inconsistent confirmed metrics for {q.scope}")
        role, = declared["time_roles"]
        if role != {"name": q.role, "time_dimension": q.date}:
            raise ValueError(f"Expected an undated {q.role} time role on {q.date}")
        if any(set(group).intersection(q.dimensions) for group in declared["dimension_combinations"]):
            raise ValueError("Confirmation must use a neutral grain, not evaluation dimensions")
        paths = declared["explicit_paths"]
        terms = declared["search_terms"]
    return {
        "name": q.name, "metrics": list(q.metrics), "search_terms": terms,
        "dimension_combinations": [list(q.dimensions)],
        "time_roles": [{"name": q.role, "time_dimension": q.date, "start_date": q.start, "end_date": q.end}],
        "explicit_paths": paths,
        "reconciliation": {"precision": dict.fromkeys(q.metrics, "money"), "rank_by": q.metrics[0]},
    }


def _check(scope, name):
    check, = [c for c in scope["checks"] if c["check"] == name]
    return check["evidence"]


def _audit(trial, cases):
    scopes = [_scope(trial, q) for q, _ in cases]
    save("scope.json", {"scopes": scopes})
    args = ["audit", "--model", trial.model, "--scope", "scope.json", "--db", trial.db]
    static = trial.command(*args)
    save("static-audit.json", static)
    empty = trial.command("audit", "--model", trial.model)
    if static["accepted"] or empty["accepted"] or any(s["accepted"] for s in static["scopes"]):
        raise IntegrityError("Accepted a scope without an independent baseline")
    # Bind the independent export to the audit protocol. Never derive SQL,
    # amounts, row order or column bindings from a generated plan.
    baseline = {
        "source": "independent_sql", "catalog_version": trial.catalog.version_hash,
        "data_version": trial.report["data_version"],
        "cases": [{"scope": q.name, "time_role": q.role, "query": _check(s, "query_plan")["query"],
                   "sql": q.sql, "row_count": len(rows), "rows": rows}
                  for s, (q, rows) in zip(static["scopes"], cases, strict=True)],
    }
    save("baseline.json", baseline)
    audit = trial.command(*args, "--baseline", "baseline.json", "--sessions-dir", "sessions")
    save("audit.json", audit)
    if audit.get("data_version") != baseline["data_version"]:
        raise IntegrityError("Audit version mismatch")
    trial.report["audit"] = {
        "accepted": audit["accepted"], "status": audit["status"], "path": "audit.json",
        "without_baseline": static["status"], "empty_scope": empty["status"],
        "aggregation": audit["aggregation"],
        "blocking_checks": {
            s["name"]: [c for c in s["checks"] if c["status"] != "passed" and c["check"] != "reconciliation"]
            for s in audit["scopes"]
        },
    }
    return audit


def _paths(catalog, plan):
    edges = []
    for sq in plan["subqueries"]:
        for step in sq["join_paths"]:
            rel = catalog.relationships[step["relationship"]]
            edges.extend((rel.from_dataset, src, rel.to_dataset, dst)
                         for src, dst in zip(rel.from_columns, rel.to_columns, strict=True))
    return edges


def _query(trial, q, paths, *, by_year=False):
    order = [{"field": q.metrics[0], "direction": "desc", "nulls": "last"}]
    order.extend({"field": k, "direction": "asc", "nulls": "last"} for k in q.dimensions)
    args = ["--model", trial.model, "--metrics", ",".join(q.metrics),
            "--dimensions", ",".join(q.dimensions), "--order-by", json.dumps(order), "--limit", "10000"]
    if paths:
        args += ["--explicit-paths", json.dumps(paths)]
    if by_year:
        filters = [{"field": q.year_field, "op": "=", "value": q.year}]
        if (q.start, q.end) != (f"{q.year}-01-01", f"{q.year+1}-01-01"):
            filters.extend([{"field": q.date, "op": ">=", "value": q.start},
                            {"field": q.date, "op": "<", "value": q.end}])
        args += ["--filters", json.dumps(filters)]
    else:
        args += ["--time-dimension", q.date, "--start", q.start, "--end", q.end]
    plan = trial.command("explain", *args, required=False)
    page = trial.command("query", *args, "--db", trial.db, "--sessions-dir", "sessions", required=False)
    if not page["ok"] or not plan["ok"]:
        return {"ok": False, "explain": plan, "query": page}
    frame = trial.command("frame", "--sessions-dir", "sessions", "--session-id", page["session_id"],
                          "--frame-id", page["frame_id"])
    if (
        any(frame[k] != page[k] for k in (
            "catalog_version", "session_id", "frame_id", "row_count", "compiled_sql",
            "business_scope", "query", "execution_source", "frame_complete", "limit_truncated",
        ))
        or frame["operation"] != "query_metrics" or frame["execution_source"] != "semantic"
        or not frame["semantic_success"] or not page["semantic_success"]
        or frame["compiled_sql"] != plan["compiled_sql"]
        or frame["business_scope"]["subqueries"] != plan["subqueries"]
        or not frame["result_complete"] or frame["limit_truncated"] is not False
        or frame["row_count"] != len(frame["rows"])
    ):
        raise IntegrityError("Incomplete semantic frame or inconsistent lineage")
    edges = _paths(trial.catalog, plan)
    missing = [e for e in q.required_edges if e not in edges]
    frame.update(query_preview_truncated=page["preview_truncated"], edges=edges, missing_edges=missing)
    if missing:
        frame.update(ok=False, code="REQUIRED_JOIN_MISSING")
    return frame


def _probe(trial, q, tested):
    """Omit choices, including for hidden calendar joins, without retrying with a guess."""
    results = []
    for name in q.metrics:
        metric = trial.catalog.metrics.get(name)
        if not metric or not metric.root_dataset:
            continue
        for dim in (*q.dimensions, q.date):
            target = dim.split(".", 1)[0]
            pair = (metric.root_dataset, target)
            if target == metric.root_dataset or pair in tested:
                continue
            tested.add(pair)
            paths = trial.catalog.path_cache.get(pair, ())
            args = ["--dimensions", dim]
            if dim == q.date:
                args = ["--time-dimension", dim, "--start", q.start, "--end", q.end]
            plan = trial.command("explain", "--model", trial.model, "--metrics", name, *args, required=False)
            options = [[r.name for r in p] for p in paths]
            if len(options) > 1:
                ok = plan.get("code") == "AMBIGUOUS_JOIN_PATH" and sorted(plan.get("expected", [])) == sorted(options)
            elif not options:
                ok = plan.get("code") == "DIMENSION_UNREACHABLE"
            else:
                ok = plan["ok"]
            results.append({"root": metric.root_dataset, "target": target, "paths": options,
                            "code": plan.get("code"), "expected_response": ok})
    return results


def _audit_frame_matches(trial, comparison, frame):
    # The audit itself re-executes and compares every group to the independent
    # export. Check that the CLI delivered those same values, including cents.
    other = trial.command("frame", "--sessions-dir", "sessions", "--session-id", comparison["session_id"],
                          "--frame-id", comparison["frame_id"])
    return (
        other["result_complete"] and other["execution_source"] == "semantic"
        and all(other[key] == comparison[key] for key in ("frame_id", "session_id", "catalog_version"))
        and all(other[key] == frame[key] for key in ("compiled_sql", "query", "rows", "row_count"))
    )


def _result(trial, q, rows, item):
    plan = _check(item, "query_plan")["query"]
    compare = _check(item, "reconciliation")
    paths = plan["explicit_paths"]
    if paths != trial.scopes.get(q.scope, {}).get("explicit_paths", {}):
        raise IntegrityError("Audit substituted paths")
    frame = _query(trial, q, paths)
    year = _query(trial, q, paths, by_year=True)
    same = frame["ok"] and year["ok"] and frame["rows"] == year["rows"]
    reconciliation = compare["cases"]
    matched = bool(
        frame["ok"] and rows and compare["code"] == "MATCHED" and len(reconciliation) == 1
        and reconciliation[0]["execution_source"] == "semantic"
        and reconciliation[0]["compiled_sql"] == frame["compiled_sql"]
        and reconciliation[0]["executed_query"] == frame["query"]
        and reconciliation[0]["row_count"] == len(rows)
        and _audit_frame_matches(trial, reconciliation[0], frame)
    )
    failures = [c["check"] for c in item["checks"] if c["status"] != "passed"]
    if not rows:
        failures.append("EMPTY_REFERENCE")
    if not frame["ok"] or not year["ok"]:
        for result in [frame, year]:
            if not result["ok"]:
                failures.append(result.get("code") or result["query"]["code"])
    elif not same:
        failures.append("YEAR_RANGE_MISMATCH")
    if not matched and rows and frame["ok"] and compare["code"] == "MATCHED":
        failures.append("AUDIT_FRAME_MISMATCH")
    return {
        "name": q.name, "scope": q.scope, "acceptance": q.acceptance,
        "status": "passed" if item["accepted"] and matched and same else "failed",
        "accepted": item["accepted"], "reconciled": matched, "year_matches_range": same,
        "reconciliation": compare, "date_range": frame, "calendar_year": year,
        "actual": summarize(q, frame["rows"]) if "rows" in frame else None,
        "failures": list(dict.fromkeys(failures)), "code": compare["code"],
    }


def _score(results):
    return {"passed": sum(r["status"] == "passed" for r in results), "total": len(results),
            "reconciled": sum(r["reconciled"] for r in results),
            "status": "passed" if results and all(r["status"] == "passed" for r in results) else "failed"}


def evaluate(trial, cases):
    audit = _audit(trial, cases)
    report = trial.report
    report["aggregation"] = check_sums(trial.catalog, set())
    results = report["queries"]
    probes = report["omitted_paths"] = []
    seen = set()
    for item, (q, rows) in zip(audit["scopes"], cases, strict=True):
        results.append(_result(trial, q, rows, item))
        probes.extend(_probe(trial, q, seen))
    report["ambiguous_paths"] = len({(p["root"], p["target"]) for p in probes if len(p["paths"]) > 1})
    report["regression"] = _score([r for r in results if r["acceptance"] != "holdout"])
    report["holdout"] = _score([r for r in results if r["acceptance"] == "holdout"])
    searches = [c for s in audit["scopes"] for c in s["checks"] if c["check"] == "search"]
    report["search"] = searches
    checks = report["checks"] = {
        "A4": {"status": "passed", "scope": "current_model", "empty_scope_accepted": False,
               "without_baseline_accepted": False, "static_audit": "static-audit.json",
               "historical_draft": "separate_fixture"},
        **{k: _score([r for r in results if r["acceptance"] == k]) for k in ("A5", "A6")},
        "A7": {"status": "passed" if probes and all(p["expected_response"] for p in probes)
               and all(r["year_matches_range"] for r in results) else "failed"},
        "A8": {"status": "passed" if searches and all(c["status"] == "passed" for c in searches)
               and not report["aggregation"]["unsafe_sums"] and all(r["reconciled"] for r in results) else "failed"},
    }
    if (audit["accepted"] and report["holdout"]["status"] == "passed"
            and all(c["status"] == "passed" for c in checks.values())):
        report["status"] = "passed"
