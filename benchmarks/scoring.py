"""Score observed CLI artifacts against held-out references, never modify them."""

from collections import Counter, defaultdict
from dataclasses import asdict
from decimal import Decimal, ROUND_HALF_UP
import re

from sqlglot import exp

from .references import Edge, Reference


def rate(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator, "denominator": denominator,
        "value": numerator / denominator if denominator else None,
        "status": "evaluated" if denominator else "not_evaluable",
    }


def candidate_edge(row: dict) -> Edge:
    def keys(side):
        if side + "_columns" in row:
            return tuple(row[side + "_columns"])
        return (row[side + "_column"],)

    return Edge(row["from_table"], keys("from"), row["to_table"], keys("to"))


def model_edge(rel) -> Edge:
    return Edge(rel.from_dataset, rel.from_columns, rel.to_dataset, rel.to_columns)


def _decision(matches: list[dict]) -> str:
    if not matches:
        return "missing"
    values = {m["adoption"] for m in matches}
    if not values <= {"verified", "proposed", "ambiguous", "rejected"}:
        return "unevaluated"
    if len(values) != 1 or len({m["role"] for m in matches}) != 1:
        return "conflict"
    return values.pop()


def score_relationships(reference: Reference, candidates: list[dict], relationships) -> dict:
    """Model membership comes from the draft. Roles come only from matching candidate evidence."""
    expected = {p.edge.identity: p for p in reference.probes}
    annotated_keys = {(p.edge.source, key) for p in reference.probes for key in p.edge.source_keys}

    def in_scope(edge):
        # In a partially labelled DB only these FK columns (including reversals)
        # have exhaustive labels. E.g. another FK into the same calendar is unknown.
        return reference.complete or any(
            (table, col) in annotated_keys
            for table, cols in ((edge.source, edge.source_keys), (edge.target, edge.target_keys))
            for col in cols
        )

    evidence = defaultdict(list)
    unevaluated = 0
    for row in candidates:
        edge = candidate_edge(row)
        unevaluated += not in_scope(edge)
        names = row.get("name_evidence") or {}
        verification = row.get("verification") or {}
        evidence[edge.identity].append({
            **{k: row.get(k) for k in ("status", "confidence", "adoption", "supporting_evidence",
                                       "counter_evidence", "next_step", "verification_status", "name_evidence")},
            "name_score": row.get("name_score"), "role": names.get("role") or None,
            "role_reported": "role" in names,
            "sample": {key: row.get(key) for key in (
                "sample_limit", "sampled_distinct", "matched_distinct", "source_distinct",
                "target_distinct", "sample_truncated", "reverse_coverage_kind",
                "reverse_coverage", "reverse_coverage_denominator", "containment_denominator",
            )},
            "verification": verification or None,
        })

    def active(identity):
        return [e for e in evidence.get(identity, [])
                if "rejected" not in (e["adoption"], e["status"], (e["verification"] or {}).get("adoption"))]

    accepted = []
    adopted_names, correct_keys = defaultdict(list), set()
    for rel in relationships:
        edge = model_edge(rel)
        key = edge.identity
        adopted_names[key].append(rel.name)
        # Ossie does not carry a portable relationship role. Conflicting
        # candidates cannot establish which role was adopted.
        roles = {e["role"] for e in evidence.get(key, [])}
        role = next(iter(roles)) if len(roles) == 1 else None
        correct = key in expected and len(roles) == 1 and role == expected[key].role and bool(active(key))
        if correct:
            correct_keys.add(key)
        accepted.append({
            **asdict(edge), "name": rel.name, "role": role,
            "verdict": "unevaluated" if not in_scope(edge) else "correct" if correct else "incorrect",
        })

    def observed(edge):
        key = edge.identity
        rows = evidence.get(key, [])
        decision = _decision(rows)
        outcome = decision
        if decision in ("verified", "proposed", "ambiguous"):
            outcome = "adopted" if key in adopted_names else "pending"
        return {
            **asdict(edge), "candidates": rows, "decision": decision, "outcome": outcome,
            "adopted": key in adopted_names, "model_relationships": adopted_names.get(key, []),
        }

    targets = []
    for key, probe in expected.items():
        matches = active(key)
        targets.append({
            **observed(probe.edge), "expected_role": probe.role,
            "key_hit": key in evidence, "strict_hit": any(e["role"] == probe.role for e in matches),
            "strict_adopted": key in correct_keys,
            "pending": bool(matches) and key not in adopted_names,
        })

    hazards = [{**observed(edge), "risk": risk, "expected_decision": decision}
               for risk, edge, decision in reference.hazards]
    verdicts = Counter(a["verdict"] for a in accepted)
    required = [t for t in targets if t["expected_role"] is not None]
    return {
        "scope": "all" if reference.complete else "listed source keys in either direction",
        "complete_labels": reference.complete,
        "targets": targets, "accepted": accepted, "hazards": hazards,
        "target_decisions": dict(Counter(t["decision"] for t in targets)),
        "target_outcomes": dict(Counter(t["outcome"] for t in targets)),
        "unevaluated_decisions": sum(t["decision"] == "unevaluated" for t in targets),
        "rejected_targets": sum(t["decision"] == "rejected" for t in targets),
        "candidates": len(candidates),
        "candidate_statuses": dict(Counter(c.get("status", "unknown") for c in candidates)),
        "unevaluated_candidates": unevaluated, "unevaluated_adoptions": verdicts["unevaluated"],
        "adopted": len(accepted), "incorrect_adoptions": verdicts["incorrect"],
        "adopted_targets": sum(t["adopted"] for t in targets),
        "pending_candidates": sum(len(active(k)) for k in evidence if k not in adopted_names),
        "pending_targets": sum(t["pending"] for t in targets),
        "candidate_key_recall": rate(sum(t["key_hit"] for t in targets), len(targets)),
        "candidate_recall": rate(sum(t["strict_hit"] for t in targets), len(targets)),
        "required_role_recall": rate(sum(t["strict_hit"] for t in required), len(required)),
        "adoption_precision": rate(verdicts["correct"], len(accepted) - verdicts["unevaluated"]),
        "adoption_coverage": rate(len(correct_keys), len(targets)),
    }


def score_roles(reference: Reference, profile, catalog) -> dict:
    hints = {t["name"]: t.get("role_hint") for t in profile["tables"]}
    model = {name: ds.kind for name, ds in catalog.datasets.items()}
    return {
        "tables": {table: {"expected": role, "profile": hints.get(table), "model": model.get(table)}
                   for table, role in reference.roles.items()},
        "profile_accuracy": rate(sum(hints.get(t) == r for t, r in reference.roles.items()), len(reference.roles)),
        "accuracy": rate(sum(model.get(t) == r for t, r in reference.roles.items()), len(reference.roles)),
        "unevaluated_tables": sorted(model.keys() - reference.roles.keys()),
    }


def check_sums(catalog, declared_keys) -> dict:
    """Scope of the safety check is explicit, not an estimate of all bad metrics."""
    keys = set(declared_keys)
    for table, ds in getattr(catalog, "datasets", {}).items():
        for group in (ds.primary_key, *ds.unique_keys):
            keys.update((table, col) for col in group)
    for rel in getattr(catalog, "relationships", {}).values():
        keys.update((rel.from_dataset, col) for col in rel.from_columns)
        keys.update((rel.to_dataset, col) for col in rel.to_columns)
    keys = {(table, col.lower()) for table, col in keys}
    unsafe = {}
    for name, metric in catalog.metrics.items():
        for agg in metric.ast.find_all(exp.Sum):
            for col in agg.find_all(exp.Column):
                table = col.table or metric.root_dataset
                if (table, col.name.lower()) in keys or re.search(
                    r"(?:^|_)(?:id|uid|sk|pk|fk|key|year|yr)$", col.name, re.I
                ):
                    unsafe[name] = f"{table}.{col.name}"
    return {
        "scope": "SUM over declared/model/join keys or id/uid/sk/pk/fk/key/year/yr tokens at column end",
        "metrics": len(catalog.metrics), "unsafe_sums": unsafe,
        "unsafe_rate": rate(len(unsafe), len(catalog.metrics)),
    }


def compare_groups(expected: list, actual: list) -> dict:
    """One nullable grouping column, one amount per group, compared to cents."""
    def amounts(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise ValueError(f"Duplicate group {key!r}")
            result[key] = (None if value is None else
                           Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        return result

    control, semantic = amounts(expected), amounts(actual)
    missing = [k for k in control if k not in semantic]
    extra = [k for k in semantic if k not in control]
    differences = [
        {"group": k, "expected": str(v), "actual": str(semantic[k]),
         "delta": str(semantic[k] - v) if v is not None and semantic[k] is not None else None}
        for k, v in control.items() if k in semantic and semantic[k] != v
    ]
    return {
        "matched": bool(control) and not (missing or extra or differences),
        "expected_groups": len(control), "actual_groups": len(semantic),
        "missing": missing, "extra": extra, "differences": differences,
    }
