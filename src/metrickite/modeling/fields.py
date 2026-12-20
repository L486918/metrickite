"""Classify physical columns before proposing any automatic aggregation."""

from __future__ import annotations

from collections import defaultdict

from metrickite.modeling.adoption import semantic_support
from metrickite.modeling.naming import _words


_KEYS = {"id", "uid", "uuid", "sk", "sid", "key", "pk", "fk", "ref", "no", "number", "identifier"}
_CALENDAR = {"date", "year", "yr", "month", "quarter", "week", "day", "yyyy", "yyyymm", "yyyymmdd"}
_CODES = {"code", "status", "state", "type", "flag", "tier", "grade", "rank", "category", "level"}
_RATIOS = {"ratio", "rate", "pct", "percent", "percentage", "share", "fraction", "margin"}
_SNAPSHOTS = {
    "snapshot", "snapshots", "balance", "balances", "stock", "inventory", "onhand", "asof",
    "opening", "closing", "ending", "outstanding",
}
_AGGREGATES = {
    "agg", "aggregate", "aggregated", "preagg", "preaggregated", "rollup", "summary",
    "avg", "average", "mean", "median", "min", "max", "sum", "total", "subtotal",
    "count", "cnt", "distinct", "unique", "uv", "dau", "wau", "mau",
    "running", "rolling", "cumulative", "ytd", "mtd", "qtd",
}
_QUANTITIES = {"quantity", "qty", "units"}
_AMOUNTS = {
    "amount", "amt", "sales", "revenue", "proceeds", "profit", "loss", "payment",
    "paid", "refund", "cash", "credit", "debit", "fee", "charge", "tax", "duty", "freight",
}
_EXTENDED = {"ext", "extended"}
_SHIPPING = {"ship", "shipping", "freight", "delivery", "postage"}
_INCLUSIONS = {"with", "without", "inc", "incl", "including", "excl", "excluding"}
_MONETARY = _AMOUNTS | {"price", "cost", "discount"}
_NEXT_STEP = {
    "unit_price": "确认计价单位和权重，可用行金额与数量分别汇总后计算加权单价。",
    "ratio": "确认分子、分母和零分母规则，再用基础指标定义派生比率。",
    "snapshot": "确认快照时点、实体粒度和可汇总的维度，避免跨时点累加。",
    "pre_aggregated": "核对原始分组、去重范围和可上卷维度，必要时改用明细。",
}


def _key_evidence(tables: list[dict], relationships: list[dict]) -> dict:
    keys = defaultdict(set)
    for table in tables:
        name = table["name"]
        for key in table.get("candidate_primary_keys") or []:
            # An integer measure can be distinct by accident in a small table.
            source = key.get("source", "candidate_primary_key")
            if not source.startswith("inferred_"):
                for column in key["columns"]:
                    keys[name, column.casefold()].add(source)
        constraints = table.get("declared_constraints") or {}
        for kind in ("primary_keys", "unique_keys"):
            for group in constraints.get(kind, []):
                for column in group:
                    keys[name, column.casefold()].add(kind)
        for fk in constraints.get("foreign_keys", []):
            for column in fk["from_columns"]:
                keys[name, column.casefold()].add("declared_foreign_key")

    for edge in relationships:
        # Unrelated integer domains can overlap. Only use actual key evidence,
        # including a declared FK whose relationship cannot be adopted.
        support = semantic_support(edge)
        if edge.get("is_composite_fk_part"):
            support.append("declared_composite_fk_part")
        if edge.get("adoption") in ("verified", "ambiguous"):
            support.append("relationship_key")
        if not support:
            continue
        keys[edge["from_table"], edge["from_column"].casefold()].update(support)
        keys[edge["to_table"], edge["to_column"].casefold()].add("referenced_key")
    return keys


def _classify(column: dict, table_words: set[str], keys: list[str]) -> tuple[str, str]:
    """Strong exclusions and non-additive meanings take precedence over amount words."""
    words = _words(column["name"])
    last = words[-1] if words else ""
    tokens = set(words)
    datatype = column["ossie_datatype"]
    if column.get("is_time_candidate") or datatype in ("Date", "DateTime", "DateTimeTz"):
        return "date", "temporal_type_or_partition"
    if keys:
        return "identifier", "key_column"
    if last in _CODES or column.get("is_status_like") or tokens & {"is", "has"}:
        return "attribute", "categorical"
    if last in _KEYS or column.get("is_key_like"):
        return "identifier", "key_name"
    if last in _CALENDAR:
        return "date", f"calendar:{last}"
    if datatype not in ("Integer", "Decimal", "Float"):
        return "attribute", "non_numeric"

    if tokens & _RATIOS:
        return "ratio", "ratio_name"
    if "per" in tokens:
        return ("unit_price", "per_unit") if tokens & {"unit", "item"} else ("ratio", "per_denominator")
    if tokens & _SNAPSHOTS or {"on", "hand"} <= tokens or {"as", "of"} <= tokens:
        return "snapshot", "snapshot_name"
    if table_words & _SNAPSHOTS:
        return "snapshot", "snapshot_table"
    if tokens & _AGGREGATES or table_words & _AGGREGATES:
        return "pre_aggregated", "aggregate_name" if tokens & _AGGREGATES else "aggregate_table"
    if "unit" in tokens and tokens & _MONETARY:
        return "unit_price", "unit_value"
    if "price" in tokens and not tokens & _EXTENDED:
        return "unit_price", "price_without_extension"
    if "cost" in tokens and not tokens & (_EXTENDED | _SHIPPING):
        return "unit_price", "cost_without_extension"
    if column.get("suspected_non_additive"):
        return "pre_aggregated", "suspected_non_additive"
    if last in _QUANTITIES or (tokens & _QUANTITIES and last in ("sold", "shipped", "returned")):
        return "quantity", "quantity_name"
    if tokens & _EXTENDED and last in _MONETARY:
        return "amount", "extended_line_value"
    if last == "cost" and tokens & _SHIPPING:
        return "amount", "shipping_expense"
    if tokens & _INCLUSIONS and tokens & _AMOUNTS and last in (_SHIPPING | {"tax", "duty"}):
        return "amount", "amount_with_components"
    if last in _AMOUNTS:
        return "amount", f"monetary_term:{last}"
    if tokens & _MONETARY:
        return "amount", "uncertain_monetary_meaning"
    return "attribute", "no_additive_evidence"


def annotate_fields(tables: list[dict], relationships: list[dict]) -> dict:
    """Annotate columns in place and return explainable, JSON-safe metric proposals."""
    key_evidence = _key_evidence(tables, relationships)
    candidates, pending = [], []
    for table in tables:
        name = table["name"]
        table_words = set(_words(name))
        # A billing date is an event. An explicit as-of axis, even on a
        # generically named table, is evidence of repeated point-in-time values.
        for col in table["columns"]:
            words = set(_words(col["name"]))
            if words & {"snapshot", "asof"} or {"as", "of"} <= words:
                if col.get("is_time_candidate") or words & _CALENDAR:
                    table_words.add("snapshot")
        table_role = table.get("role_hint")
        for column in table["columns"]:
            keys = sorted(key_evidence.get((name, column["name"].casefold()), ()))
            role, reason = _classify(column, table_words, keys)
            evidence = [f"type:{column['ossie_datatype']}", f"table_role:{table_role}", *keys, reason]
            column["semantic_role"] = role
            column["semantic_evidence"] = evidence
            column["default_aggregation"] = None
            entry = {"table": name, "column": column["name"], "semantic_role": role, "evidence": evidence}
            if role in _NEXT_STEP:
                column["suspected_non_additive"] = True
                pending.append({**entry, "aggregation": None, "next_step": _NEXT_STEP[role]})
            elif role in ("amount", "quantity"):
                if table_role != "fact":
                    step = "确认事实表角色和明细粒度后再决定聚合规则。"
                elif column.get("non_null_count") == 0:
                    evidence.append("no_observed_values")
                    step = "补充非空数据后复核字段用途和可加性。"
                elif reason == "uncertain_monetary_meaning":
                    step = "确认该字段是逐行金额，并核对单位、币种和可加性。"
                else:
                    column["default_aggregation"] = "SUM"
                    candidates.append({**entry, "aggregation": "SUM", "metric_type": "base", "additivity": "additive"})
                    continue
                pending.append({**entry, "aggregation": None, "next_step": step})
    return {"metric_candidates": candidates, "pending_metrics": pending}
