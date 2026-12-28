"""Multi-signal candidate foreign-key discovery, scoring, and collision suppression."""

from __future__ import annotations

import re
from typing import Any

import duckdb

from metrickite.modeling.adoption import assess_relationships
from metrickite.modeling.naming import NamingPatterns
from metrickite.modeling.roles import infer_table_roles
from metrickite.modeling.sources import TableSpec, quote_ident, type_family
from metrickite.modeling.sql_hints import JoinHints


_ENTITY_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset({"user", "usr", "buyer", "member", "account", "acct"}),
    frozenset({"customer", "cust", "client"}),
    frozenset({"product", "prod", "item", "sku", "goods"}),
    frozenset({"order", "ord", "trade", "txn", "transaction"}),
    frozenset({"store", "shop", "branch", "site"}),
    frozenset({"device", "node", "asset", "endpoint"}),
)


def _strip_table_stem(table_name: str) -> str:
    stem = table_name.lower()
    for prefix in ("dim_", "d_", "fct_", "fact_", "dws_", "dwd_", "ads_", "ods_", "tbl_", "t_"):
        if stem.startswith(prefix):
            stem = stem[len(prefix) :]
            break
    if stem.endswith("ies") and len(stem) > 4:
        return stem[:-3] + "y"
    if stem.endswith("s") and not stem.endswith("ss") and len(stem) > 3:
        return stem[:-1]
    return stem


def _col_stem(col_name: str) -> tuple[str, bool]:
    lower = col_name.lower()
    if lower == "id":
        return "", True
    for suffix in ("_uid", "_id", "_key", "_code", "_no", "_pk", "_fk"):
        if lower.endswith(suffix):
            return lower[: -len(suffix)], True
    return lower, False


def _stems_related(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
        return True
    for group in _ENTITY_SYNONYMS:
        if a in group and b in group:
            return True
    return False


def _compute_name_score(from_col: str, to_table: str, to_col: str) -> float:
    fc = from_col.lower()
    tc = to_col.lower()
    t_stem = _strip_table_stem(to_table)

    if fc == tc and fc != "id":
        return 1.0

    f_stem, f_is_key = _col_stem(fc)
    t_col_stem, t_is_key = _col_stem(tc)

    if tc == "id" and f_is_key and f_stem == t_stem and f_stem:
        return 0.95
    if tc != "id" and fc.endswith(f"_{tc}"):
        return 0.78
    if f_is_key and t_is_key:
        if t_col_stem and f_stem and f_stem.endswith(f"_{t_col_stem}"):
            return 0.78
        if _stems_related(f_stem, t_stem) or _stems_related(f_stem, t_col_stem):
            return 0.55
    if fc == "id" and tc == "id":
        return 0.10
    return 0.0


def _literal_match(fc: str, tc: str, family: str, to_table: str) -> str | None:
    """Narrow exceptions to the learned entity + suffix rule. No fuzzy prefix scores."""
    if family == "String" and fc == tc and len(fc) >= 3 and fc.isalpha() and not _col_stem(fc)[1]:
        return "shared_string_attribute"
    source, source_key = _col_stem(fc)
    target, target_key = _col_stem(tc)
    if source_key and target_key and source != target and target == _strip_table_stem(to_table):
        if any(source in group and target in group for group in _ENTITY_SYNONYMS):
            return "entity_synonym"
    return None


def discover_relationships(
    conn: duckdb.DuckDBPyConnection,
    specs_by_name: dict[str, TableSpec],
    tables_by_name: dict[str, dict[str, Any]],
    declared_constraints: dict[str, dict[str, Any]],
    sql_hints: JoinHints,
    sample_limit: int,
    exec_counter: list[int],
) -> tuple[list[dict[str, Any]], int]:
    """Run multi-signal candidate foreign-key discovery across all profiled tables."""
    from metrickite.modeling.verification import (
        compatible_key_types,
        covers_declared_key,
        verify_key_data,
    )

    # A column pair from a composite FK is a lead, never a single-column FK.
    declared_fk_lookup: set[tuple[str, str, str, str]] = set()
    composite_parts: set[tuple[str, str, str, str]] = set()
    for from_name, info in declared_constraints.items():
        for fk in info["foreign_keys"]:
            pairs = declared_fk_lookup if len(fk["from_columns"]) == 1 else composite_parts
            for source_col, target_col in zip(fk["from_columns"], fk["to_columns"]):
                pairs.add((from_name, source_col, fk["to_table"], target_col))

    patterns = NamingPatterns(tables_by_name, declared_constraints)
    # An unsafe target is still worth reporting when the pair has evidence.
    # Keep eligibility separate so we never probe arbitrary pairs of non-keys.
    target_keys: list[tuple[str, dict[str, Any], bool]] = []
    for t_name, tbl in tables_by_name.items():
        if tbl["row_count"] == 0:
            continue
        for col in tbl["columns"]:
            if col["ossie_datatype"] not in ("String", "Integer") or col["is_time_candidate"]:
                continue
            eligible = (
                col["non_null_count"] == col["distinct_count"] == tbl["row_count"]
                and covers_declared_key([col["name"]], declared_constraints[t_name]) is not False
            )
            target_keys.append((t_name, col, eligible))

    raw_candidates: list[dict[str, Any]] = []
    suppressed_collisions = 0
    samples: dict[tuple[str, str], set] = {}

    def sample_keys(spec: TableSpec, column: str) -> set:
        key = (spec.logical_name, column)
        if key not in samples:
            col = quote_ident(column)
            exec_counter[0] += 1
            samples[key] = {
                row[0]
                for row in conn.execute(
                    f"SELECT DISTINCT {col} FROM {spec.query_ref} WHERE {col} IS NOT NULL "
                    f"ORDER BY hash({col}), 1 LIMIT {sample_limit}"
                ).fetchall()
            }
        return samples[key]

    for from_name, from_tbl in tables_by_name.items():
        if from_tbl["row_count"] == 0:
            continue
        from_spec = specs_by_name[from_name]
        for from_col in from_tbl["columns"]:
            from_family = type_family(from_col["ossie_datatype"])
            if from_family is None or from_col["non_null_count"] == 0 or from_col["is_time_candidate"]:
                continue

            for to_name, to_col, eligible in target_keys:
                if from_name == to_name:
                    continue
                to_spec = specs_by_name[to_name]
                if not compatible_key_types(from_col["duckdb_type"], to_col["duckdb_type"]):
                    continue

                pair = (from_name, from_col["name"], to_name, to_col["name"])
                is_declared_fk = pair in declared_fk_lookup
                fc, tc = from_col["name"].lower(), to_col["name"].lower()
                lineage = set(sql_hints.get((from_name.lower(), fc, to_name.lower(), tc), ()))
                lineage.update(
                    sql_hints.get((from_spec.raw_name.lower(), fc, to_spec.raw_name.lower(), tc), ())
                )
                has_sql_hint = bool(lineage)

                name_evidence = patterns.match(from_name, from_col["name"], to_name, to_col["name"])
                legacy_score = _compute_name_score(from_col["name"], to_name, to_col["name"])
                # A shared anonymous field (e.g. "x") cannot identify an entity.
                # Keep synonyms like buyer_uid -> user_id without counting one
                # observation twice when the literal and learned matches agree.
                if fc == tc and not re.search(r"[^\W\d_]{2,}", fc):
                    legacy_score = 0.0
                name_evidence["literal_or_synonym_score"] = legacy_score
                name_evidence["literal_match"] = _literal_match(fc, tc, from_family, to_name)
                name_score = max(legacy_score, name_evidence["score"])
                # Stripping table prefixes can make unrelated keys identical.
                # Let a declaration or actual join disambiguate those names.
                unresolved_name = "ambiguous_target" in name_evidence["conflicts"] and not (
                    is_declared_fk or has_sql_hint
                )
                if unresolved_name:
                    name_score = 0.0

                names = name_evidence["evidence"]
                # A partial composite key can have a zero name score precisely
                # because the other part is missing. Keep its entity evidence.
                plausible = bool(
                    is_declared_fk
                    or has_sql_hint
                    or pair in composite_parts
                    or name_evidence["literal_match"]
                    or (
                        names.get("entity_match")
                        and names.get("suffix_match")
                        and names["target_key"] != "undeclared_alternative"
                    )
                    or (
                        fc == tc
                        and fc != "id"
                        and legacy_score
                        and (
                            from_col["is_key_like"]
                            or to_col["is_key_like"]
                            or names["target_key"] == "composite_part"
                        )
                    )
                )
                # Retain anonymous overlaps and integer-key collisions as sample
                # evidence, but do not run full checks on such pairs.
                if not plausible and not (
                    eligible and (fc == tc or (from_col["is_key_like"] and to_col["is_key_like"]))
                ):
                    continue

                # Range pruning for Integer keys
                if from_family == "Integer" and not plausible:
                    f_min, f_max = from_col["min"], from_col["max"]
                    t_min, t_max = to_col["min"], to_col["max"]
                    if f_min is not None and f_max is not None and t_min is not None and t_max is not None:
                        if f_max < t_min or f_min > t_max:
                            continue

                # Tiny cardinality string noise pruning
                if from_family == "String" and from_col["distinct_count"] <= 2 and not plausible:
                    continue

                # Reuse bounded distinct domains across collision probes. A
                # truncated target sample must never stand in for the full key set.
                if from_family == "Integer" and to_col["distinct_count"] <= sample_limit:
                    source_keys = sample_keys(from_spec, from_col["name"])
                    target_keys_sample = sample_keys(to_spec, to_col["name"])
                    sampled_distinct = len(source_keys)
                    matched_distinct = len(source_keys & target_keys_sample)
                else:
                    f_qcol = quote_ident(from_col["name"])
                    t_qcol = quote_ident(to_col["name"])
                    sql = (
                        f"WITH src AS ("
                        f"SELECT DISTINCT {f_qcol} AS k FROM {from_spec.query_ref} "
                        f"WHERE {f_qcol} IS NOT NULL ORDER BY hash({f_qcol}), 1 LIMIT {sample_limit}"
                        f"), dst AS ("
                        f"SELECT DISTINCT {t_qcol} AS k FROM {to_spec.query_ref} "
                        f"WHERE {t_qcol} IS NOT NULL"
                        f") SELECT COUNT(*) AS sampled_distinct, COUNT(dst.k) AS matched_distinct "
                        f"FROM src LEFT JOIN dst ON src.k = dst.k"
                    )
                    exec_counter[0] += 1
                    sampled_distinct, matched_distinct = conn.execute(sql).fetchone()
                if sampled_distinct == 0:
                    continue

                containment = matched_distinct / sampled_distinct
                orphan_sampled = sampled_distinct - matched_distinct
                source_distinct = from_col["distinct_count"]
                target_distinct = to_col["distinct_count"]
                truncated = sampled_distinct < source_distinct

                # Recheck plausible links before a biased sample can remove or
                # promote one. Keep sample statistics separate from full counts.
                verification = None
                if plausible:
                    exec_counter[0] += 1
                    try:
                        verification = verify_key_data(
                            conn,
                            from_spec,
                            to_spec,
                            [from_col["name"]],
                            [to_col["name"]],
                            declared_constraints[to_name],
                        )
                    except duckdb.Error:
                        verification = {
                            "verification_status": "pending",
                            "adoption": "proposed",
                            "reasons": ["verification_incomplete"],
                        }

                if containment < 0.80 and verification is None:
                    continue

                cardinality = (
                    "OneToOne"
                    if source_distinct == from_col["non_null_count"] == from_tbl["row_count"]
                    else "ManyToOne"
                )

                raw_candidates.append(
                    {
                        "from_table": from_name,
                        "from_column": from_col["name"],
                        "to_table": to_name,
                        "to_column": to_col["name"],
                        "type_family": from_family,
                        "cardinality": cardinality,
                        "sample_limit": sample_limit,
                        "sample_truncated": truncated,
                        "source_distinct": source_distinct,
                        "target_distinct": target_distinct,
                        "sampled_distinct": sampled_distinct,
                        "matched_distinct": matched_distinct,
                        "orphan_distinct_sampled": orphan_sampled,
                        "containment": containment,
                        "containment_denominator": sampled_distinct,
                        "reverse_coverage": matched_distinct / target_distinct if target_distinct else None,
                        "reverse_coverage_denominator": target_distinct,
                        "reverse_coverage_kind": (
                            "undefined" if not target_distinct else "lower_bound" if truncated else "exact"
                        ),
                        "verification": verification,
                        "name_score": round(name_score, 4),
                        "name_evidence": name_evidence,
                        "unresolved_name": unresolved_name,
                        "is_declared_fk": is_declared_fk,
                        "is_composite_fk_part": pair in composite_parts,
                        "has_sql_hint": has_sql_hint,
                        "lineage_sources": sorted(lineage),
                    }
                )

    infer_table_roles(tables_by_name, declared_constraints, raw_candidates)

    # Score every surviving candidate using updated table role hints
    scored: list[dict[str, Any]] = []
    for cand in raw_candidates:
        from_role = tables_by_name[cand["from_table"]]["role_hint"]
        to_role = tables_by_name[cand["to_table"]]["role_hint"]
        gate3_compatible = from_role in ("fact", "dim") and to_role == "dim"

        verification = cand["verification"] or {}
        full_containment = verification.get("containment")
        containment = full_containment if full_containment is not None else cand["containment"]
        signals: list[str] = [f"containment={cand['containment']:.4f}"]
        if cand["sample_truncated"]:
            signals.append("reverse_coverage_lower_bound")
        if full_containment is not None:
            signals.append(f"full_containment={full_containment:.4f}")
        if cand["is_declared_fk"]:
            signals.append("declared_foreign_key")
        if cand["name_score"] > 0:
            signals.append(f"name_match={cand['name_score']:.2f}")
        if cand["name_evidence"]["role"]:
            signals.append(f"role={cand['name_evidence']['role']}")
        if "ambiguous_target" in cand["name_evidence"]["conflicts"]:
            signals.append("competing_name_targets")
        if not (cand["is_declared_fk"] or cand["has_sql_hint"] or cand["name_score"]):
            signals.append("insufficient_semantic_evidence")
        if cand["has_sql_hint"]:
            signals.append("sql_lineage_join")
        if "dbt" in cand["lineage_sources"]:
            signals.append("dbt_lineage_join")
        if cand["orphan_distinct_sampled"] > 0:
            signals.append(f"orphan_keys_sampled={cand['orphan_distinct_sampled']}")
        if from_role == "unknown":
            signals.append("source_role_unknown")
        if to_role != "dim":
            signals.append("target_not_dim_gate3_incompatible")
        if full_containment is None or verification.get("adoption") == "rejected":
            gate3_compatible = False
        elif full_containment < 0.80:
            # Preserve the discovery floor even if a small sample matched in full.
            gate3_compatible = False
            signals.append("low_full_containment")
        signals.extend(verification.get("reasons", []))

        if cand["is_declared_fk"]:
            confidence = 1.0
        else:
            if from_role == "fact" and to_role == "dim":
                role_bonus = 1.0
            elif from_role == "dim" and to_role == "dim":
                role_bonus = 0.85
            else:
                role_bonus = 0.35

            score = 0.45 * containment + 0.35 * cand["name_score"] + 0.08 * role_bonus
            if cand["has_sql_hint"]:
                score = min(1.0, score + 0.25)

            # A small sample cannot establish low coverage. Even the *maximum*
            # possible coverage must be low, and semantic evidence weak.
            max_coverage = (
                cand["source_distinct"] / cand["target_distinct"] if cand["target_distinct"] else 0
            )
            if (
                cand["type_family"] == "Integer"
                and cand["name_score"] < 0.20
                and max_coverage < 0.25
                and not cand["has_sql_hint"]
            ):
                score -= 0.30
                signals.append("surrogate_key_collision_penalty")
            elif cand["name_score"] == 0.0 and max_coverage < 0.15 and not cand["has_sql_hint"]:
                score -= 0.15
                signals.append("low_coverage_name_mismatch_penalty")

            confidence = max(0.0, min(1.0, score))

        entry = {
            **cand,
            "confidence": round(confidence, 4),
            "verification_status": verification.get("verification_status", "pending"),
            "gate3_compatible": gate3_compatible,
            "signals": signals,
            "status": "low_confidence",
        }
        scored.append(entry)

    # Group by (from_table, from_column) to classify recommended / ambiguous / low_confidence
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in scored:
        grouped.setdefault((entry["from_table"], entry["from_column"]), []).append(entry)

    final_candidates: list[dict[str, Any]] = []
    for _, group in sorted(grouped.items()):
        group.sort(key=lambda e: (-e["confidence"], e["to_table"], e["to_column"]))
        eligible_dim = [e for e in group if e["gate3_compatible"]]
        top_dim = eligible_dim[0] if eligible_dim else None
        second_dim = eligible_dim[1] if len(eligible_dim) > 1 else None

        is_ambiguous = bool(
            top_dim is not None
            and second_dim is not None
            and top_dim["confidence"] >= 0.65
            and second_dim["confidence"] >= 0.55
            and (top_dim["confidence"] - second_dim["confidence"]) <= 0.12
        )

        for entry in group:
            if entry["unresolved_name"]:
                entry["status"] = "ambiguous"
                final_candidates.append(entry)
            elif entry is top_dim and entry["confidence"] >= 0.70 and not is_ambiguous:
                entry["status"] = "recommended"
                final_candidates.append(entry)
            elif is_ambiguous and entry in (top_dim, second_dim):
                entry["status"] = "ambiguous"
                final_candidates.append(entry)
            elif "surrogate_key_collision_penalty" in entry["signals"]:
                entry["status"] = "low_confidence"
                suppressed_collisions += 1
                final_candidates.append(entry)
            elif entry["verification"] or entry["confidence"] >= 0.35 or (
                entry["containment"] >= 0.80
                and "target_not_dim_gate3_incompatible" not in entry["signals"]
            ):
                if "low_coverage_name_mismatch_penalty" in entry["signals"]:
                    suppressed_collisions += 1
                entry["status"] = "low_confidence"
                final_candidates.append(entry)

    final_candidates.sort(
        key=lambda e: (
            0 if e["status"] == "recommended" else 1 if e["status"] == "ambiguous" else 2,
            -e["confidence"],
            e["from_table"],
            e["from_column"],
            e["to_table"],
        )
    )
    return assess_relationships(tables_by_name, final_candidates), suppressed_collisions
