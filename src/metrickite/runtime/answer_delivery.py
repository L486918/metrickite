"""Structured number delivery with explicit source warnings."""

from __future__ import annotations

from typing import Any

from metrickite.errors import StructuredQueryError


LLM_WARNING = "该数字由大模型生成，MetricKite 未参与计算，不负责其数据准确性。"
_ALLOWED_SOURCES = {"metrickite", "python_transform", "llm"}
_MISSING_SOURCE_WARNING = "来源缺失，已按大模型生成处理。"


def _display_value(item: dict[str, Any]) -> str:
    value = item.get("display_value")
    if value is None:
        raw = item.get("raw_value")
        value = "" if raw is None else str(raw)
    return str(value)


def build_number_manifest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
) -> dict[str, Any]:
    """Render one answer from the same manifest for text and tables."""
    if mode not in {"normal", "strict"}:
        raise StructuredQueryError(
            code="INVALID_DELIVERY_MODE",
            message="Use normal or strict delivery mode.",
            repair_hint="Strict mode rejects evidence-free numbers before rendering.",
        )
    manifest = build_number_manifest(items)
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
    return {
        "ok": True,
        "mode": mode,
        "text": text,
        "numbers": manifest,
        "delivery_checks": {
            "total_count": len(manifest),
            "metrickite_count": sum(item["source"] == "metrickite" for item in manifest),
            "python_transform_count": sum(item["source"] == "python_transform" for item in manifest),
            "llm_count": sum(item["source"] == "llm" for item in manifest),
            "all_metrickite": not unverified,
            "warnings_complete": True,
        },
    }


def render_number_table(items: list[dict[str, Any]], *, mode: str = "normal") -> dict[str, Any]:
    """Render the table view from the same normalized number manifest."""
    answer = render_number_answer(items, template="", mode=mode)
    columns = ["display_value", "raw_value", "unit", "source", "evidence_id", "row_coordinate", "column", "warning"]
    rows = [
        {column: item.get(column) for column in columns}
        for item in answer["numbers"]
    ]
    return {**answer, "table": {"columns": columns, "rows": rows}}
