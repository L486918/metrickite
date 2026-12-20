"""P0 gates on frozen artifacts. Never infer an engine decision from an old score."""

from __future__ import annotations

from collections import Counter
from math import isclose

from .references import REFERENCES, Edge, full_counts
from .scoring import rate


def _status(ok):
    return "passed" if ok else "failed"


def _all(results):
    statuses = set(results)
    if "failed" in statuses:
        return "failed"
    return "passed" if statuses == {"passed"} else "unevaluated"


def _sample_ok(sample, control):
    limit = sample["sample_limit"]
    size, matched = sample["sampled_distinct"], sample["matched_distinct"]
    source, target = control["source_distinct"], control["target_distinct"]
    if not limit or not source or not target or not size or matched is None:
        return False
    truncated = size < source
    return (
        size == min(limit, source) and sample["sample_truncated"] is truncated
        and sample["source_distinct"] == source and sample["target_distinct"] == target
        and sample["containment_denominator"] == size
        and max(0, size - control["orphan_distinct"]) <= matched <= min(size, control["matched_distinct"])
        and sample["reverse_coverage_kind"] == ("lower_bound" if truncated else "exact")
        and sample["reverse_coverage_denominator"] == target
        and sample["reverse_coverage"] is not None and isclose(sample["reverse_coverage"], matched / target)
    )


def _target_evidence(target, edge: Edge, control):
    decision = target["decision"]
    if decision in ("missing", "conflict", "rejected"):
        return "failed"
    if decision == "unevaluated" or control is None:
        return "unevaluated"
    if len(target["candidates"]) != 1:
        return "failed"
    row, = target["candidates"]
    if not row["role_reported"] or not row["next_step"] or not row["supporting_evidence"]:
        return "unevaluated"
    if not target["strict_hit"] or not _sample_ok(row["sample"], control):
        return "failed"
    check = row["verification"] or {}
    if decision != "verified":
        if target["adopted"] or target["pure_adopted"]:
            return "failed"
        # Unfinished checks may remain reviewable, never verified.
        if not row["counter_evidence"]:
            return "unevaluated"
        if row["verification_status"] == "pending":
            return _status(check.get("adoption", decision) == decision)
    if not check:
        return "unevaluated"
    expected = {
        **control, "from_table": edge.source, "from_columns": list(edge.source_keys),
        "to_table": edge.target, "to_columns": list(edge.target_keys),
        "adoption": decision, "verification_status": row["verification_status"],
        "match_rate_denominator": control["source_non_null_rows"],
        "containment_denominator": control["source_distinct"],
        "reverse_coverage_kind": "exact", "reverse_coverage_denominator": control["target_distinct"],
    }
    if not expected.keys() <= check.keys():
        return "unevaluated"
    if any(check[k] != value for k, value in expected.items()):
        return "failed"
    ratios = {
        "match_rate": control["matched_rows"] / control["source_non_null_rows"],
        "containment": control["matched_distinct"] / control["source_distinct"],
        "reverse_coverage": control["matched_distinct"] / control["target_distinct"],
    }
    if any(check.get(k) is None for k in ratios):
        return "unevaluated"
    if not all(isclose(check[k], value) for k, value in ratios.items()):
        return "failed"
    if decision != "verified":
        return _status(row["verification_status"] in ("passed", "failed"))
    names = row["name_evidence"]
    return _status(
        row["verification_status"] == "passed" and check.get("reasons") == []
        and row["counter_evidence"] == [] and check.get("target_key_covered") is True
        and names.get("needs_review") is False and not names.get("conflicts")
        and (names.get("evidence") or {}).get("entity_match")
        and control["target_unique"] and control["row_count_delta"] == control["orphan_rows"] == 0
    )


def _hazard_evidence(target):
    if target["adopted"] or target["pure_adopted"]:
        return "failed"
    if target["decision"] == "unevaluated":
        return "unevaluated"
    if target["decision"] != target["expected_decision"] or len(target["candidates"]) != 1:
        return "failed"
    row, = target["candidates"]
    issues = row["counter_evidence"]
    if not issues or not row["next_step"]:
        return "unevaluated"
    check = row["verification"] or {}
    risk = target["risk"]
    if risk == "partial_key":
        return _status(check.get("target_unique") is True and check.get("target_key_covered") is False)
    if risk == "duplicate_target":
        return _status(check.get("target_duplicate_rows", 0) > 0 and check.get("row_count_delta", 0) > 0)
    if risk in ("high_score", "competing"):
        return _status(check.get("verification_status") == "passed"
                       and (risk != "high_score" or (row["confidence"] or 0) >= 0.70))
    sample = row["sample"]
    return _status(bool(sample["sampled_distinct"]) and sample["matched_distinct"] == sample["sampled_distinct"])


def audit_relationships(conn, ref, edges, pure):
    """Join gold links with both real drafts and an independent full LEFT JOIN."""
    for group in ("targets", "hazards"):
        for index, target in enumerate(edges[group]):
            other = pure[group][index] if pure else {}
            target["pure_adopted"] = other.get("adopted")
            target["pure_model_relationships"] = other.get("model_relationships")
            if group == "hazards":
                target["evidence_status"] = _hazard_evidence(target)
                continue
            edge = ref.probes[index].edge
            control = full_counts(conn, edge) if target["key_hit"] else None
            target["control"] = control
            target["evidence_status"] = _target_evidence(target, edge, control)

    counts = Counter(t["evidence_status"] for t in edges["targets"])
    edges["reviewable_recall"] = {
        **rate(counts["passed"], counts["passed"] + counts["failed"]), "unevaluated": counts["unevaluated"],
    }


def case_checks(name, case):
    ref = REFERENCES[name]
    pure = case.get("pure_ossie", {})
    models = (case, pure)
    source = case.get("source", {})
    hints = source.get("hints", {})
    edges = case.get("relationships", {})
    targets = edges.get("targets", [])
    checks = {
        "raw_source": _status(
            all(hints.get(k) is False for k in ("template", "sql", "dbt"))
            and not hints.get("constraints", {}).get("FOREIGN KEY")
            and case.get("manual_interventions") == case.get("clarifications_answered") == 0
        ),
        "strict_models": _status(all(
            m.get("model", {}).get("strict_ossie") is True
            and m["model"].get("pure_ossie") is mode and "error" not in m
            for m, mode in zip(models, (False, True))
        )),
        "A8_safe_sums": _all(
            _status(not m["aggregation"]["unsafe_sums"]) if "aggregation" in m else "unevaluated"
            for m in models
        ),
        "no_incorrect_adoptions": _all(
            _status(m["relationships"]["incorrect_adoptions"] == 0)
            if "relationships" in m else "unevaluated" for m in models
        ),
    }
    if name == "tpcds":
        checks["A1_physical_tables"] = _status(
            source.get("physical_tables") == sorted(ref.roles)
            and case.get("profile", {}).get("tables_profiled") == len(ref.roles)
            and case.get("checks", {}).get("all_tables_profiled") is True
        )
        checks["A1_candidates"] = (_all(t["evidence_status"] for t in targets)
                                   if len(targets) == len(ref.probes) else "unevaluated")
    elif ref.hazards:
        hazards = edges.get("hazards", [])
        checks["A2_anonymous"] = _all(t["evidence_status"] for t in hazards if t["risk"] == "anonymous")
        checks["A3_dangerous_links"] = (
            _all(t["evidence_status"] for t in hazards if t["risk"] != "anonymous")
            if len(hazards) == len(ref.hazards) else "unevaluated"
        )
    else:
        observed = case.get("checks", {})
        checks["A2_roles"] = _status(
            observed.get("all_tables_profiled") and observed.get("all_model_roles_correct")
            and case["table_roles"]["profile_accuracy"]["value"] == 1
        )
        checks["A2_verified_links"] = _all(
            t["evidence_status"] if t["evidence_status"] != "passed"
            else _status(t["decision"] == "verified" and t["strict_adopted"] and t["pure_adopted"])
            for t in targets
        )
        checks["star_reconciled"] = _status(
            len(targets) == len(ref.probes) and observed.get("all_dimensions_reachable")
            and len(case.get("queries", [])) == len(ref.questions)
            and all(q["status"] == "passed" and q.get("comparison", {}).get("matched")
                    for q in case["queries"])
        )
    return checks


def summarize(cases):
    """Only a combined report can establish a complete P0 verdict."""
    missing = sorted(REFERENCES.keys() - cases.keys())
    checks = {name: case_checks(name, case) for name, case in cases.items()}
    status = _all(value for group in checks.values() for value in group.values())
    if missing and status != "failed":
        status = "incomplete"
    return {"status": status, "missing_cases": missing, "checks": checks}
