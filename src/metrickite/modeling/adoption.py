"""Decide relationship adoption from the entire candidate set, independently of ranking."""

from __future__ import annotations

from collections import defaultdict
from typing import Any


_Edge = dict[str, Any]
_Tables = dict[str, dict[str, Any]]
_Columns = dict[tuple[str, str], dict[str, Any]]


def semantic_support(edge: _Edge) -> list[str]:
    """Only concrete provenance or a resolved name can establish business meaning."""
    support = []
    if edge.get("is_declared_fk") is True:
        support.append("declared_foreign_key")
    for source in edge.get("lineage_sources") or []:
        if source in ("sql", "dbt"):
            support.append(f"{source}_lineage_join")

    name = edge.get("name_evidence") or {}
    evidence = name.get("evidence") or {}
    if (
        name.get("needs_review") is False
        and name.get("conflicts") == []
        and evidence.get("entity_match")
        and evidence.get("suffix_match")
        and evidence.get("suffix_basis")
    ):
        support.append("entity_and_key_match")
    elif name.get("literal_match") in ("entity_synonym", "shared_string_attribute"):
        support.append(name["literal_match"])
    return support


def _structural_issues(edge: _Edge, tables: _Tables, columns: _Columns) -> list[str]:
    source = tables.get(edge.get("from_table"))
    target = tables.get(edge.get("to_table"))
    left = columns.get((edge.get("from_table"), edge.get("from_column")))
    right = columns.get((edge.get("to_table"), edge.get("to_column")))
    if not source or not target or not left or not right:
        return ["unknown_relationship_endpoint"]

    issues = []
    if source is target:
        issues.append("dimension_cycle")
    if edge.get("is_composite_fk_part") and not edge.get("is_declared_fk"):
        issues.append("incomplete_foreign_key")
    if target.get("role_hint") == "fact":
        issues.append("target_not_dimension")
    if edge.get("cardinality") not in ("ManyToOne", "OneToOne"):
        issues.append("unsafe_cardinality")
    elif edge["cardinality"] == "OneToOne" and left.get("distinct_count") != source.get("row_count"):
        issues.append("source_not_unique")

    # A coincidentally unique part of a declared key cannot supersede that key.
    keys = target.get("candidate_primary_keys") or []
    declared = [k for k in keys if k.get("source") in ("declared_constraint", "declared_unique")]
    check = edge.get("verification") or {}
    if check.get("target_key_covered") is False or (
        declared and check.get("verification_status") == "passed" and check.get("target_key_covered") is not True
    ):
        issues.append("incomplete_target_key")
    if not any(k.get("columns") == [right["name"]] for k in (declared or keys)):
        issues.append("incomplete_target_key" if declared else "missing_unique_target_key")
    if right.get("non_null_count") != target.get("row_count") or check.get("target_null_rows"):
        issues.append("null_target_key")
    if right.get("distinct_count") != right.get("non_null_count") or check.get("target_duplicate_rows"):
        issues.append("duplicate_target_key")
    if check.get("row_count_delta") or check.get("rows_after_join") != check.get("rows_before_join"):
        issues.append("join_fanout")
    return issues


def _full_check_passed(edge: _Edge, tables: _Tables, columns: _Columns) -> bool:
    """Require complete counts for these exact endpoints, even for saved/edited profiles."""
    source = tables[edge["from_table"]]
    target = tables[edge["to_table"]]
    col = columns[edge["from_table"], edge["from_column"]]
    non_null = col.get("non_null_count")
    distinct = col.get("distinct_count")
    rows = source.get("row_count")
    target_rows = target.get("row_count")
    if not (non_null and distinct and rows and target_rows):
        return False
    check = edge.get("verification") or {}
    expected = {
        "from_table": edge["from_table"], "from_columns": [edge["from_column"]],
        "to_table": edge["to_table"], "to_columns": [edge["to_column"]],
        "verification_status": "passed", "reasons": [],
        "source_rows": rows, "source_non_null_rows": non_null,
        "source_null_rows": rows - non_null, "source_distinct": distinct,
        "matched_rows": non_null, "matched_distinct": distinct,
        "orphan_rows": 0, "orphan_distinct": 0,
        "match_rate": 1, "containment": 1,
        "target_rows": target_rows, "target_distinct": target_rows,
        "target_duplicate_rows": 0, "target_null_rows": 0,
        "rows_before_join": rows, "rows_after_join": rows, "row_count_delta": 0,
    }
    return (
        edge.get("verification_status") == "passed"
        and edge.get("gate3_compatible") is True
        and check.get("target_unique") is True
        and "target_key_covered" in check
        and all(check.get(field) == value for field, value in expected.items())
    )


def _on_cycle(adj: dict[str, set[str]], source: str, target: str) -> bool:
    seen = set()
    pending = [target]
    while pending:
        node = pending.pop()
        if node == source:
            return True
        if node not in seen:
            seen.add(node)
            pending.extend(adj.get(node, ()))
    return False


def _next_step(edge: _Edge) -> str:
    issues = edge["counter_evidence"]
    if edge["adoption"] == "verified":
        return "可写入草稿，加载后核对查询路径和业务口径。"
    if "dimension_cycle" in issues:
        return "核对维表引用方向，消除循环后重新探查。"
    if "duplicate_target_key" in issues or "join_fanout" in issues:
        return "核对目标表粒度和重复键，补全连接条件后复核行数。"
    if "incomplete_target_key" in issues or "incomplete_foreign_key" in issues:
        return "补全目标主键或唯一键的所有列，按完整键复核。"
    if "target_not_dimension" in issues:
        return "复核表角色，事实表之间应通过共享维度对齐。"
    if edge["adoption"] == "ambiguous":
        return "核对各目标的业务含义及关联依据，消除互斥解释后重新探查。"
    if "target_role_unknown" in issues or "source_role_unknown" in issues:
        return "核对两端的一行代表什么，补充键声明或实际关联 SQL 后复核表角色。"
    if "unmatched_source_keys" in issues:
        return "核查非空孤儿键并修复缺失映射，再做全量复核。"
    if "insufficient_semantic_evidence" in issues or "entity_mismatch" in issues:
        return "核对两列是否指向同一实体，补充外键声明或实际关联 SQL 后复核。"
    return "核对连接列、键约束及数据，重新执行全量复核。"


def assess_relationships(tables: _Tables, candidates: list[_Edge]) -> list[_Edge]:
    """Return annotated copies. Neither scores nor a previous decision authorize a join."""
    columns = {(t, c["name"]): c for t, table in tables.items() for c in table["columns"]}
    groups = defaultdict(list)
    results = []
    for candidate in candidates:
        edge = dict(candidate)
        check = edge.get("verification") or {}
        support = semantic_support(edge)
        grounded = bool(support)
        if edge.get("is_composite_fk_part"):
            support.append("declared_composite_fk_part")
        conflicts = (edge.get("name_evidence") or {}).get("conflicts") or []
        unresolved = "ambiguous_target" in conflicts and not grounded
        issues = _structural_issues(edge, tables, columns)
        rejected = bool(issues)
        # Missing role evidence warrants review, not a structural rejection.
        if not rejected:
            if tables[edge["from_table"]].get("role_hint") not in ("fact", "dim"):
                issues.append("source_role_unknown")
            if tables[edge["to_table"]].get("role_hint") != "dim":
                issues.append("target_role_unknown")
        issues.extend(check.get("reasons") or [])
        if edge.get("matched_distinct"):
            support.append("sample_overlap")
        if not rejected and _full_check_passed(edge, tables, columns):
            support.extend(["full_non_null_match", "unique_target_key", "no_join_fanout"])
        elif not issues:
            issues.append("verification_incomplete")

        if unresolved:
            issues.append("ambiguous_target")
        elif not grounded:
            issues.append("insufficient_semantic_evidence")
            issues.extend(conflicts)
            if edge.get("type_family") == "Integer" and "entity_mismatch" in conflicts:
                rejected = True

        edge["supporting_evidence"] = support
        edge["counter_evidence"] = list(dict.fromkeys(issues))
        edge["adoption"] = "rejected" if rejected else "proposed" if issues else "verified"
        if not rejected and (grounded or unresolved):
            groups[edge["from_table"], edge["from_column"]].append(edge)
        results.append(edge)

    # Compare all plausible targets before any threshold or graph filtering.
    # Separate source columns are separate roles, even on the same table pair.
    adj = defaultdict(set)
    for group in groups.values():
        targets = {(e["to_table"], e["to_column"]) for e in group}
        for edge in group:
            if len(targets) > 1:
                edge["counter_evidence"].append("competing_targets")
                edge["adoption"] = "ambiguous"
            elif "ambiguous_target" in edge["counter_evidence"]:
                edge["adoption"] = "ambiguous"
            elif edge["adoption"] == "verified" and tables[edge["from_table"]]["role_hint"] == "dim":
                adj[edge["from_table"]].add(edge["to_table"])

    # Reject every edge on a cycle. Traversal order must not choose a direction.
    for edge in results:
        if edge["adoption"] == "verified" and _on_cycle(adj, edge["from_table"], edge["to_table"]):
            edge["adoption"] = "rejected"
            edge["counter_evidence"].append("dimension_cycle")
        edge["next_step"] = _next_step(edge)
        if edge.get("verification"):
            # Keep the legacy nested field as a mirror of the single final decision.
            edge["verification"] = {**edge["verification"], "adoption": edge["adoption"]}
    return results
