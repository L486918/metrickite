"""Structured number delivery with explicit source warnings."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from metrickite.errors import ExecutionError, SemanticEngineError, StructuredQueryError
from metrickite.runtime.evidence import cell_evidence
from metrickite.runtime.session import SessionStore


LLM_WARNING = "该数字由大模型生成，MetricKite 未参与计算，不负责其数据准确性。"
_ALLOWED_SOURCES = {"metrickite", "python_transform", "llm"}
_MISSING_SOURCE_WARNING = "来源缺失，已按大模型生成处理。"


def _display_value(item: dict[str, Any]) -> str:
    value = item.get("display_value")
    if value is None:
        raw = item.get("raw_value")
        value = "" if raw is None else str(raw)
    return str(value)


def _row_number(item: dict[str, Any]) -> int | None:
    coordinate = item.get("row_coordinate")
    if isinstance(coordinate, dict):
        coordinate = coordinate.get("value")
    if isinstance(coordinate, int) and not isinstance(coordinate, bool):
        return coordinate
    return None


def _verified_evidence(
    item: dict[str, Any], store: SessionStore | None
) -> dict[str, Any]:
    """Check a declared cell against its saved evidence when binding fields exist."""
    evidence_id = item.get("evidence_id")
    session_id = item.get("session_id")
    frame_id = item.get("frame_id")
    row = _row_number(item)
    column = item.get("column")
    if store is None or not all(isinstance(value, str) and value for value in (session_id, frame_id, column)):
        return {"state": "not_checked", "gap": None}
    try:
        df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
        if not meta.get("evidence_complete"):
            return {"state": "failed", "gap": {"field": "evidence", "kind": "incomplete_evidence"}}
        if row is None:
            if evidence_id == meta.get("evidence_id"):
                return {"state": "verified", "gap": None}
            return {"state": "failed", "gap": {"field": "evidence_id", "kind": "evidence_mismatch"}}
        cell = cell_evidence(meta, df, row, column)
        if evidence_id == cell["cell_evidence_id"]:
            return {"state": "verified", "gap": None}
        return {"state": "failed", "gap": {"field": "evidence_id", "kind": "evidence_mismatch"}}
    except (ExecutionError, KeyError, OSError, ValueError, TypeError):
        return {"state": "failed", "gap": {"field": "evidence_binding", "kind": "unresolvable_evidence"}}


def build_number_manifest(
    items: list[dict[str, Any]], *, store: SessionStore | None = None
) -> list[dict[str, Any]]:
    """Normalize number items and attach conservative source delivery metadata."""
    result: list[dict[str, Any]] = []
    for index, raw_item in enumerate(items):
        item = dict(raw_item)
        source = item.get("source")
        if source not in _ALLOWED_SOURCES:
            item["source"] = "llm"
            item["source_gap"] = {
                "field": "source", "kind": "missing_field" if source is None else "invalid_source",
                "received": source,
            }
            item["warning"] = LLM_WARNING
            item["warning_detail"] = _MISSING_SOURCE_WARNING
        elif source == "llm":
            item["warning"] = LLM_WARNING
            item["warning_detail"] = "声明的来源为大模型，不属于 MetricKite 证据。"
        else:
            evidence_id = item.get("evidence_id")
            if not evidence_id:
                item["source"] = "llm"
                item["source_gap"] = {"field": "evidence_id", "kind": "missing_field"}
                item["warning"] = LLM_WARNING
                item["warning_detail"] = "缺少可校验证据标识，已按大模型生成处理。"
            else:
                item.setdefault("warning", None)
        if item.get("source") in {"metrickite", "python_transform"}:
            binding = _verified_evidence(item, store)
            item["evidence_binding"] = binding["state"]
            if binding["gap"]:
                item["source_gap"] = binding["gap"]
                item["source"] = "llm"
                item["warning"] = LLM_WARNING
                item["warning_detail"] = "证据绑定无法核实，已按大模型生成处理。"
        else:
            item["evidence_binding"] = "not_applicable"
        item.setdefault("raw_value", None)
        item.setdefault("unit", None)
        item.setdefault("row_coordinate", None)
        item.setdefault("column", None)
        item["manifest_index"] = index
        result.append(item)
    return result


def render_number_answer(
    items: list[dict[str, Any]],
    *,
    template: str,
    mode: str = "normal",
    store: SessionStore | None = None,
) -> dict[str, Any]:
    """Render one answer from the same manifest for text and tables."""
    if mode not in {"normal", "strict"}:
        raise StructuredQueryError(
            code="INVALID_DELIVERY_MODE",
            message="Use normal or strict delivery mode.",
            repair_hint="Strict mode rejects evidence-free numbers before rendering.",
        )
    manifest = build_number_manifest(items, store=store)
    unverified = [item for item in manifest if item["source"] != "metrickite"]
    if mode == "strict" and unverified:
        raise StructuredQueryError(
            code="UNVERIFIED_NUMBER_FORBIDDEN",
            message="Strict delivery rejected numbers without MetricKite evidence.",
            expected="metrickite evidence_id for every number",
            received=[
                {
                    "manifest_index": item["manifest_index"],
                    "source": item["source"],
                    "source_gap": item.get("source_gap"),
                }
                for item in unverified
            ],
            repair_hint="Remove the number, use MetricKite evidence, or deliver in normal mode.",
        )
    replacements: dict[str, str] = {}
    for item in manifest:
        token = item.get("token")
        if not token:
            continue
        rendered = _display_value(item)
        if item.get("warning"):
            rendered += f"（{item['warning']}）"
        replacements[token] = rendered
    text = template
    for token, rendered in replacements.items():
        text = text.replace(token, rendered)
    gaps: list[dict[str, Any]] = []
    for item in manifest:
        token = item.get("token")
        if item.get("warning"):
            expected = f"{_display_value(item)}（{item['warning']}）"
            if not token or token not in template or expected not in text:
                gaps.append({
                    "manifest_index": item["manifest_index"],
                    "field": "warning", "kind": "missing_adjacent_warning",
                })
        elif item.get("source_gap"):
            gaps.append({
                "manifest_index": item["manifest_index"],
                "field": item["source_gap"].get("field", "source"),
                "kind": item["source_gap"].get("kind", "invalid_source"),
            })
    answer_hash = "sha256:" + hashlib.sha256(json.dumps(
        {"text": text, "numbers": manifest}, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False, default=str,
    ).encode()).hexdigest()
    answer_id = "ans_" + answer_hash.removeprefix("sha256:")[:32]
    evidence_ids = [
        item["evidence_id"] for item in manifest
        if item.get("source") in {"metrickite", "python_transform"} and item.get("evidence_id")
    ]
    warnings_complete = not [gap for gap in gaps if gap["field"] == "warning"] or not template
    evidence_bound = all(
        item.get("evidence_binding") == "verified"
        for item in manifest if item.get("source") in {"metrickite", "python_transform"}
    )
    no_source_gaps = not [item for item in manifest if item.get("source_gap")]
    delivery_verified = bool(manifest) and warnings_complete and no_source_gaps and evidence_bound
    review = {
        "answer_id": answer_id,
        "answer_hash": answer_hash,
        "evidence_ids": evidence_ids,
        "langfuse_attributes": {
            "metrickite.answer_id": answer_id,
            "metrickite.answer_hash": answer_hash,
            "metrickite.evidence_ids": evidence_ids,
            "metrickite.has_llm_numbers": bool([item for item in manifest if item["source"] == "llm"]),
            "metrickite.warnings_complete": warnings_complete,
            "metrickite.delivery_verified": delivery_verified,
        },
        "lookup": {
            "by_answer_id": f"metrickite.answer_id={answer_id}",
            "by_evidence_ids": " OR ".join(f"metrickite.evidence_id={value}" for value in evidence_ids),
        },
    }
    return {
        "ok": True,
        "mode": mode,
        "text": text,
        "numbers": manifest,
        "delivery_gaps": gaps,
        "delivery_review": review,
        "delivery_checks": {
            "total_count": len(manifest),
            "metrickite_count": sum(item["source"] == "metrickite" for item in manifest),
            "python_transform_count": sum(item["source"] == "python_transform" for item in manifest),
            "llm_count": sum(item["source"] == "llm" for item in manifest),
            "all_metrickite": not unverified,
            "evidence_binding_complete": evidence_bound,
            "source_gaps_complete": no_source_gaps,
            "warnings_complete": warnings_complete,
            "delivery_verified": delivery_verified,
        },
    }


def render_number_table(
    items: list[dict[str, Any]], *, mode: str = "normal", store: SessionStore | None = None
) -> dict[str, Any]:
    """Render the table view from the same normalized number manifest."""
    answer = render_number_answer(items, template="", mode=mode, store=store)
    columns = ["display_value", "raw_value", "unit", "source", "evidence_id", "row_coordinate", "column", "warning"]
    rows = [
        {column: item.get(column) for column in columns}
        for item in answer["numbers"]
    ]
    return {**answer, "table": {"columns": columns, "rows": rows}}
