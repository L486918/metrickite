"""Apache Ossie v0.3.0 YAML scaffold generator from deterministic data profiles."""

from __future__ import annotations

from collections import deque
import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
import yaml

from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
)


_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _safe_sql_ident(name: str) -> str:
    """Return unquoted identifier if sqlglot parses it as a column, else double-quoted."""
    if _IDENT_RE.match(name):
        try:
            parsed = sqlglot.parse_one(name, read="duckdb")
            if isinstance(parsed, exp.Column) and parsed.name == name and not parsed.table:
                return name
        except ParseError:
            pass
    return '"' + name.replace('"', '""') + '"'


def _creates_dim_cycle(
    adj: dict[str, set[str]],
    src: str,
    dst: str,
) -> bool:
    if src == dst:
        return True
    visited: set[str] = {dst}
    queue: deque[str] = deque([dst])
    while queue:
        cur = queue.popleft()
        if cur == src:
            return True
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _select_primary_time_column(columns: list[dict[str, Any]], *, pure_ossie: bool) -> dict[str, Any] | None:
    if pure_ossie:
        # Pure Ossie (zero nonportable_extensions) natively treats Date/DateTime/DateTimeTz as temporal.
        native = [
            c
            for c in columns
            if c.get("is_time_candidate") and c.get("ossie_datatype") in ("Date", "DateTime", "DateTimeTz")
        ]
        if not native:
            return None
        native.sort(key=lambda c: (0 if c["ossie_datatype"] == "Date" else 1, c["name"]))
        return native[0]

    candidates = [c for c in columns if c.get("is_time_candidate")]
    if not candidates:
        return None
    candidates.sort(
        key=lambda c: (
            0
            if c.get("partition_format")
            else 1
            if c["ossie_datatype"] == "Date"
            else 2,
            c["name"],
        )
    )
    return candidates[0]


def _pick_metric_name(
    base_name: str, dataset_name: str, used_names: set[str], duplicate_bases: set[str]
) -> str:
    candidate = f"{dataset_name}_{base_name}" if base_name in duplicate_bases else base_name
    if candidate in used_names:
        candidate = f"{dataset_name}_{base_name}"
    idx = 2
    while candidate in used_names:
        candidate = f"{dataset_name}_{base_name}_{idx}"
        idx += 1
    used_names.add(candidate)
    return candidate


def _mk_ext(payload: dict[str, Any], *, requires: list[str] | None = None) -> list[dict[str, Any]]:
    data: dict[str, Any] = {"v": METRICKITE_EXT_VERSION}
    if requires:
        data["requires"] = requires
    data.update(payload)
    return [{"vendor_name": METRICKITE_VENDOR_NAME, "data": data}]


def scaffold_ossie_model(
    profile: dict[str, Any],
    *,
    model_name: str | None = None,
    pure_ossie: bool = False,
    min_rel_confidence: float = 0.70,
) -> dict[str, Any]:
    """Build an Apache Ossie v0.3.0 dictionary from a `profile_datasource` payload."""
    tables: list[dict[str, Any]] = list(profile.get("tables") or [])
    if not tables:
        raise ValueError("Cannot scaffold model from an empty profile (0 tables).")

    tables_by_name = {t["name"]: t for t in tables}

    # 1. Select conflict-free, cycle-free recommended relationships
    raw_rels = [
        r
        for r in (profile.get("candidate_relationships") or [])
        if r.get("gate3_compatible", False)
        and (r.get("status") == "recommended" or float(r.get("confidence", 0.0)) >= min_rel_confidence)
    ]
    raw_rels.sort(
        key=lambda r: (
            0 if r.get("status") == "recommended" else 1,
            -float(r.get("confidence", 0.0)),
            r["from_table"],
            r["from_column"],
            r["to_table"],
        )
    )

    chosen_rels: list[dict[str, Any]] = []
    seen_from_col: set[tuple[str, str]] = set()
    dim_adj: dict[str, set[str]] = {}
    pair_counts: dict[tuple[str, str], int] = {}

    for rel in raw_rels:
        f_col_key = (rel["from_table"], rel["from_column"])
        if f_col_key in seen_from_col:
            continue
        from_t = rel["from_table"]
        to_t = rel["to_table"]
        if from_t not in tables_by_name or to_t not in tables_by_name or from_t == to_t:
            continue
        if tables_by_name[from_t].get("role_hint") == "dim" and tables_by_name[to_t].get("role_hint") == "dim":
            if _creates_dim_cycle(dim_adj, from_t, to_t):
                continue
            dim_adj.setdefault(from_t, set()).add(to_t)
        seen_from_col.add(f_col_key)
        chosen_rels.append(rel)
        pair_counts[(from_t, to_t)] = pair_counts.get((from_t, to_t), 0) + 1

    # 2. Finalize dataset kinds (`fact` vs `dim`) obeying Gate 2 & Gate 3
    dim_targets = {r["to_table"] for r in chosen_rels}
    dim_ref_cols: dict[str, list[str]] = {}
    for rel in chosen_rels:
        dim_ref_cols.setdefault(rel["to_table"], []).append(rel["to_column"])

    dataset_kinds: dict[str, str] = {}
    for tbl in tables:
        name = tbl["name"]
        if name in dim_targets:
            dataset_kinds[name] = "dim"
        else:
            dataset_kinds[name] = "fact" if tbl.get("role_hint") == "fact" else "dim"

    if not any(kind == "fact" for kind in dataset_kinds.values()):
        non_targets = [t for t in tables if t["name"] not in dim_targets]
        pool = non_targets or tables
        chosen_fact = max(pool, key=lambda t: (t.get("row_count", 0), t["name"]))
        dataset_kinds[chosen_fact["name"]] = "fact"

    # 3. Assign unique names to relationships
    used_rel_names: set[str] = set()
    ossie_relationships: list[dict[str, Any]] = []
    for rel in chosen_rels:
        pair = (rel["from_table"], rel["to_table"])
        if pair_counts[pair] > 1:
            base_name = f"{rel['from_table']}_{rel['from_column']}_to_{rel['to_table']}"
        else:
            base_name = f"{rel['from_table']}_to_{rel['to_table']}"
        r_name = base_name
        idx = 2
        while r_name in used_rel_names:
            r_name = f"{base_name}_{idx}"
            idx += 1
        used_rel_names.add(r_name)

        rel_obj: dict[str, Any] = {
            "name": r_name,
            "from": rel["from_table"],
            "to": rel["to_table"],
            "from_columns": [rel["from_column"]],
            "to_columns": [rel["to_column"]],
            "cardinality": rel.get("cardinality") or "ManyToOne",
            "description": (
                f"Auto-discovered link (containment={rel.get('containment')}, "
                f"confidence={rel.get('confidence')})."
            ),
        }
        ossie_relationships.append(rel_obj)

    # Identify duplicate base metric names across fact tables so every metric name is globally unique
    fact_tables = [t for t in tables if dataset_kinds[t["name"]] == "fact"]
    measure_cols_per_fact: dict[str, list[dict[str, Any]]] = {}
    base_name_counts: dict[str, int] = {}
    for tbl in fact_tables:
        pk_cols = set(tbl["candidate_primary_keys"][0]["columns"]) if tbl.get("candidate_primary_keys") else set()
        fk_cols = {r["from_column"] for r in chosen_rels if r["from_table"] == tbl["name"]}
        measures: list[dict[str, Any]] = []
        for col in tbl["columns"]:
            if (
                col["ossie_datatype"] in ("Integer", "Decimal", "Float")
                and not col.get("is_key_like")
                and not col.get("is_time_candidate")
                and col["name"] not in pk_cols
                and col["name"] not in fk_cols
            ):
                measures.append(col)
                m_base = (
                    col["name"]
                    if col.get("suspected_non_additive")
                    else f"total_{col['name']}"
                )
                base_name_counts[m_base] = base_name_counts.get(m_base, 0) + 1
        measure_cols_per_fact[tbl["name"]] = measures

    duplicate_bases = {k for k, cnt in base_name_counts.items() if cnt > 1}
    used_metric_names: set[str] = set()
    root_metrics: list[dict[str, Any]] = []
    ossie_datasets: list[dict[str, Any]] = []

    for tbl in tables:
        t_name = tbl["name"]
        kind = dataset_kinds[t_name]
        columns = tbl["columns"]
        primary_time = _select_primary_time_column(columns, pure_ossie=pure_ossie) if kind == "fact" else None
        primary_time_name = primary_time["name"] if primary_time else None

        # Primary key & unique keys
        cand_pks = tbl.get("candidate_primary_keys") or []
        pk_cols: list[str] = list(cand_pks[0]["columns"]) if cand_pks else []
        unique_keys: list[list[str]] = [list(pk["columns"]) for pk in cand_pks[1:]]
        if t_name in dim_ref_cols:
            first_ref = [dim_ref_cols[t_name][0]]
            if not pk_cols:
                pk_cols = first_ref
            elif len(first_ref) == 1 and first_ref != pk_cols and first_ref not in unique_keys:
                unique_keys.append(first_ref)
            for ref_col in dim_ref_cols[t_name]:
                ref_list = [ref_col]
                if ref_list != pk_cols and ref_list not in unique_keys:
                    unique_keys.append(ref_list)

        fields_out: list[dict[str, Any]] = []
        for col in columns:
            c_name = col["name"]
            sql_ident = _safe_sql_ident(c_name)
            f_obj: dict[str, Any] = {
                "name": c_name,
                "expression": {"sql": sql_ident},
                "datatype": col["ossie_datatype"],
            }
            if kind == "fact":
                if c_name == primary_time_name:
                    f_obj["dimension"] = {"is_time": True}
                elif not pure_ossie and col.get("is_time_candidate"):
                    f_obj["dimension"] = {"is_time": True}
                else:
                    f_obj["dimension"] = {"is_time": False}
            elif col["ossie_datatype"] in ("Date", "DateTime", "DateTimeTz"):
                f_obj["dimension"] = {"is_time": True}
            else:
                f_obj["dimension"] = {"is_time": False}

            if col.get("top_values"):
                preview_vals = ", ".join(str(v["value"]) for v in col["top_values"][:5])
                f_obj["description"] = f"Sample values: {preview_vals}"
            fields_out.append(f_obj)

        ds_obj: dict[str, Any] = {
            "name": t_name,
            "source": tbl["source"],
            "description": f"Auto-profiled {kind} dataset ({tbl.get('row_count', 0)} rows).",
        }
        if pk_cols:
            ds_obj["primary_key"] = pk_cols
        if unique_keys:
            ds_obj["unique_keys"] = unique_keys
        ds_obj["fields"] = fields_out

        if not pure_ossie:
            ds_ext: dict[str, Any] = {"kind": kind}
            if kind == "dim":
                ds_ext["allowed_grains"] = []
                ds_ext["time_policy"] = {"mode": "none"}
            else:
                if primary_time is not None:
                    ds_ext["default_time"] = primary_time["name"]
                    ds_ext["time_column_type"] = primary_time.get("time_column_type") or "date"
                    if primary_time.get("partition_format"):
                        ds_ext["partition_key"] = primary_time["name"]
                        ds_ext["partition_format"] = primary_time["partition_format"]
                    grain = primary_time.get("suggested_min_grain") or "day"
                    ds_ext["min_grain"] = grain
                    if grain == "month":
                        ds_ext["allowed_grains"] = ["month"]
                    ds_ext["time_policy"] = {"mode": "optional"}
                else:
                    ds_ext["time_policy"] = {"mode": "none"}
            ds_obj["nonportable_extensions"] = _mk_ext(ds_ext)

        # Starter metrics on fact datasets
        if kind == "fact":
            ds_metrics: list[dict[str, Any]] = []
            for m_col in measure_cols_per_fact.get(t_name, []):
                c_name = m_col["name"]
                sql_ident = _safe_sql_ident(c_name)
                is_non_add = bool(m_col.get("suspected_non_additive"))
                raw_base = c_name if is_non_add else f"total_{c_name}"
                m_name = _pick_metric_name(raw_base, t_name, used_metric_names, duplicate_bases)

                if pure_ossie:
                    expr = f"AVG({sql_ident})" if is_non_add else f"SUM({sql_ident})"
                    dt = "Float" if is_non_add else m_col["ossie_datatype"]
                    m_obj: dict[str, Any] = {
                        "name": m_name,
                        "expression": {"sql": expr},
                        "datatype": dt,
                        "description": (
                            f"Starter average over {t_name}.{c_name} (suspected non-additive)."
                            if is_non_add
                            else f"Starter sum of {t_name}.{c_name}."
                        ),
                    }
                    ds_metrics.append(m_obj)
                else:
                    m_obj = {
                        "name": m_name,
                        "expression": {"sql": f"SUM({sql_ident})"},
                        "datatype": m_col["ossie_datatype"],
                        "description": (
                            f"Pre-aggregated/non-additive metric from {t_name}.{c_name}."
                            if is_non_add
                            else f"Total {c_name} from {t_name}."
                        ),
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": t_name,
                                "additivity": "non_additive" if is_non_add else "additive",
                                **(
                                    {
                                        "guardrails": [
                                            f"Suspected non-additive column '{c_name}'; keep native primary-key grain and avoid rollup."
                                        ]
                                    }
                                    if is_non_add
                                    else {}
                                ),
                            },
                            requires=["additivity"] if is_non_add else None,
                        ),
                    }
                    root_metrics.append(m_obj)

            # Always provide row count metric per fact table so every fact has >= 1 metric
            cnt_name = _pick_metric_name(f"{t_name}_row_cnt", t_name, used_metric_names, set())
            if pure_ossie:
                ds_metrics.append(
                    {
                        "name": cnt_name,
                        "expression": {"sql": "COUNT(*)"},
                        "datatype": "Integer",
                        "description": f"Row count of {t_name}.",
                    }
                )
            else:
                root_metrics.append(
                    {
                        "name": cnt_name,
                        "expression": {"sql": "COUNT(*)"},
                        "datatype": "Integer",
                        "description": f"Row count of {t_name}.",
                        "nonportable_extensions": _mk_ext(
                            {
                                "metric_type": "base",
                                "root_dataset": t_name,
                                "additivity": "additive",
                            }
                        ),
                    }
                )

            if pure_ossie and ds_metrics:
                ds_obj["metrics"] = ds_metrics

        ossie_datasets.append(ds_obj)

    if not model_name:
        ds_path = profile.get("datasource", "semantic_model")
        from pathlib import Path

        stem = Path(str(ds_path)).stem or "semantic_model"
        cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", stem.lower()).strip("_") or "semantic_model"
        model_name = cleaned

    clarifications = profile.get("clarification_questions") or []
    ai_note = (
        f"Auto-scaffolded Apache Ossie v{OSSIE_SPEC_VERSION} semantic model with "
        f"{len(ossie_datasets)} datasets and {len(ossie_relationships)} relationships. "
        f"Pending business clarifications: {len(clarifications)}."
    )

    doc: dict[str, Any] = {
        "version": OSSIE_SPEC_VERSION,
        "name": model_name,
        "description": (
            f"Auto-scaffolded semantic model for '{model_name}' "
            f"({'pure Ossie' if pure_ossie else 'MetricKite superset'})."
        ),
        "ai_context": {
            "instructions": ai_note,
        },
        "datasets": ossie_datasets,
    }
    if ossie_relationships:
        doc["relationships"] = ossie_relationships
    if root_metrics:
        doc["metrics"] = root_metrics
    if not pure_ossie:
        doc["nonportable_extensions"] = _mk_ext(
            {
                "dialect": "duckdb",
                "playbook": [
                    "1. Review auto-discovered relationships and status filters before promoting to production.",
                    "2. Use compare_periods across top dimensions first, then run breakdown_contribution for Rate/Mix or additive attribution.",
                ],
            }
        )

    return doc


def scaffold_ossie_yaml(
    profile: dict[str, Any],
    *,
    model_name: str | None = None,
    pure_ossie: bool = False,
    min_rel_confidence: float = 0.70,
) -> str:
    """Serialize a scaffolded Apache Ossie v0.3.0 semantic model to YAML."""
    doc = scaffold_ossie_model(
        profile,
        model_name=model_name,
        pure_ossie=pure_ossie,
        min_rel_confidence=min_rel_confidence,
    )
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
