"""Infer table grain and roles before relationship ranking or adoption."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from metrickite.modeling.adoption import semantic_support
from metrickite.modeling.naming import _words


_Record = dict[str, Any]
_FACT_PREFIXES = ("fct_", "fact_", "dws_", "dwd_", "ads_", "ods_", "event_", "log_")
# A hint about transaction grain, not a decision about how to aggregate a field.
_FLOW = {"amount", "amt", "quantity", "qty", "units", "revenue", "volume", "total", "sales", "profit"}


def _named(columns: list[str]) -> bool:
    return any(word.isalpha() and len(word) > 1 for col in columns for word in _words(col))


def _suffix(name: str) -> str:
    words = _words(name)
    return words[-1] if words else ""


def _local_evidence(table: _Record, constraints: _Record, references: set[str]) -> _Record:
    columns = table["columns"]
    keys = references | {
        c["name"] for c in columns
        if c["is_key_like"] or _suffix(c["name"]) in ("sk", "sid", "ref")
    }
    for group in constraints["primary_keys"] + constraints["unique_keys"]:
        keys.update(group)
    for fk in constraints["foreign_keys"]:
        keys.update(fk["from_columns"])

    # A coincidentally distinct attribute must not replace a declared grain or
    # turn a small sample of measures into a lookup table.
    grain = next((
        pk for pk in table["candidate_primary_keys"]
        if pk["source"].startswith("declared_") or keys.intersection(pk["columns"])
    ), None)
    attributes = [c for c in columns if c["name"] not in keys and not c["is_time_candidate"]]
    numeric = [c["name"] for c in attributes if c["ossie_datatype"] in ("Integer", "Decimal", "Float")]
    return {
        "grain": grain["columns"] if grain else [],
        "grain_source": grain["source"] if grain else None,
        "time_columns": [c["name"] for c in columns if c["is_time_candidate"]],
        "numeric_columns": numeric,
        # A measure word inside a date reference or a price describes its role.
        # Only the terminal word names the quantity itself.
        "flow_columns": [name for name in numeric if _suffix(name) in _FLOW],
        "descriptive_columns": [
            c["name"] for c in attributes if c["ossie_datatype"] in ("String", "Boolean")
        ],
        "declared_outgoing": len(constraints["foreign_keys"]),
    }


def _local_role(name: str, local: _Record) -> tuple[str, list[str]]:
    grain = local["grain"]
    reasons = []
    if grain:
        reasons.append("single_pk" if len(grain) == 1 else "composite_primary_key")
    if local["time_columns"]:
        reasons.append("has_time_column")
    elif len(grain) == 1:
        reasons.append("no_time_column")
    if local["numeric_columns"]:
        reasons.append("has_numeric_measures")
    if local["descriptive_columns"]:
        reasons.append("descriptive_attributes")
    if local["declared_outgoing"]:
        reasons.append("outgoing_fk")

    if name.startswith(("dim_", "d_", "dimension_")):
        return "dim", [*reasons, "dim_prefix"]
    if name.startswith(_FACT_PREFIXES):
        return "fact", [*reasons, "fact_prefix"]
    if name.endswith(("_fact", "_fct")):
        return "fact", [*reasons, "fact_suffix"]

    if len(grain) > 1 and _named(local["numeric_columns"]):
        return "fact", [*reasons, "measures_at_composite_grain"]
    if local["flow_columns"] and (
        grain or local["time_columns"] or local["declared_outgoing"] or local["descriptive_columns"]
    ):
        return "fact", [*reasons, "transaction_measure_evidence"]
    if (
        len(grain) == 1 and _named(local["descriptive_columns"])
        and not local["numeric_columns"] and not local["time_columns"]
    ):
        return "dim", [*reasons, "descriptive_entity"]
    return "unknown", [*reasons, "insufficient_local_evidence"]


def _references(candidates: list[_Record]) -> tuple[dict[str, list[_Record]], dict[str, list[_Record]]]:
    """Use the same semantic bar as adoption, without assuming either endpoint's role."""
    groups = defaultdict(list)
    for edge in candidates:
        check = edge["verification"] or {}
        if check.get("adoption") == "rejected" or (
            edge["is_composite_fk_part"] and not edge["is_declared_fk"]
        ):
            continue
        if semantic_support(edge) or edge["unresolved_name"]:
            groups[edge["from_table"], edge["from_column"]].append(edge)

    incoming, outgoing = defaultdict(list), defaultdict(list)
    for group in groups.values():
        # A competitor can block a vote even when its data check is still pending.
        if len(group) != 1:
            continue
        edge = group[0]
        check = edge["verification"] or {}
        if edge["unresolved_name"] or check.get("verification_status") != "passed":
            continue
        incoming[edge["to_table"]].append(edge)
        outgoing[edge["from_table"]].append(edge)
    return incoming, outgoing


def _repeats(edge: _Record) -> int:
    # Nullable but otherwise unique columns give no evidence of repetition.
    check = edge["verification"]
    return check["source_non_null_rows"] - check["source_distinct"]


def _review_role(
    initial: str, evidence: _Record, incoming: list[_Record], outgoing: list[_Record],
    reasons: list[str],
) -> str:
    sources = sorted({e["from_table"] for e in incoming})
    targets = sorted({e["to_table"] for e in outgoing})
    repeated = {e["from_column"]: _repeats(e) for e in outgoing if _repeats(e)}
    repeated_in = sum(_repeats(e) > 0 for e in incoming)
    evidence.update(
        incoming_references=len(incoming), incoming_sources=sources,
        referenced_columns=sorted({e["to_column"] for e in incoming}),
        incoming_repeated_keys=repeated_in, outgoing_references=len(outgoing),
        outgoing_targets=targets, repeated_source_keys=repeated,
    )
    if repeated_in:
        reasons.append("targeted_by_many_to_one_fk")
    if len(sources) > 1:
        reasons.append("referenced_by_multiple_tables")
    if repeated:
        reasons.append("repeated_outgoing_keys")
    if len(targets) > 1:
        reasons.append("references_multiple_tables")

    # Repeated references to a transaction identifier do not make its amounts
    # safe to join from other facts. Explicit dimension names also protect hops.
    if initial != "unknown":
        if initial == "fact" and incoming:
            reasons.append("referenced_fact")
        return initial

    # A passed check already proves that the referenced column is a complete,
    # unique key. A one-to-one overlap alone says little about direction.
    if incoming:
        attributes = evidence["descriptive_columns"] or evidence["time_columns"]
        if repeated_in or any(e["is_declared_fk"] for e in incoming) or (
            len(sources) > 1 and attributes
        ):
            reasons.append("referenced_unique_key")
            return "dim"
        return "unknown"

    if outgoing and evidence["numeric_columns"] and (repeated or len(targets) > 1 or evidence["flow_columns"]):
        reasons.append("measures_with_outgoing_references")
        return "fact"
    return "unknown"


def infer_table_roles(
    tables: dict[str, _Record], constraints: dict[str, _Record], candidates: list[_Record],
) -> None:
    """Annotate the profile in place. The graph is fixed before any role is revised."""
    incoming, outgoing = _references(candidates)
    for name, table in tables.items():
        local = _local_evidence(table, constraints[name], set())
        initial, reasons = _local_role(name, local)
        table["initial_role_hint"] = initial
        table["initial_role_reasons"] = reasons.copy()

        # Learned key suffixes and SQL joins can identify references that look
        # like amounts locally. Re-evaluate the payload before deciding a role.
        references = {e["from_column"] for e in outgoing[name]} | {e["to_column"] for e in incoming[name]}
        evidence = _local_evidence(table, constraints[name], references) if references else local
        revised = initial
        if evidence != local:
            revised, reasons = _local_role(name, evidence)
            reasons.append("excluded_reference_columns")
        role = _review_role(revised, evidence, incoming[name], outgoing[name], reasons)
        if role != initial:
            reasons.append("role_revised")
        if role == "unknown":
            reasons.append("insufficient_role_evidence")
        table.update(role_hint=role, role_reasons=reasons, role_evidence=evidence)
