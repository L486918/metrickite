"""Build evidence-backed answer manifests directly from saved frames."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Any

from metrickite.errors import StructuredQueryError
from metrickite.runtime.answer_delivery import render_number_answer, render_number_table
from metrickite.runtime.answer_delivery import _same_saved_value
from metrickite.runtime.delivery import validate_frame_columns
from metrickite.runtime.evidence import cell_evidence
from metrickite.runtime.evidence_report import export_evidence_report
from metrickite.runtime.session import SessionStore


def _source(meta: dict[str, Any]) -> str:
    if meta.get("traceability") == "python_transform":
        return "python_transform"
    if meta.get("traceability") == "metrickite":
        return "metrickite"
    raise StructuredQueryError(
        "UNVERIFIED_FRAME_SOURCE", "Only saved MetricKite or controlled Python frames may be delivered as verified.",
    )


def _display(item: dict[str, Any], cell: dict[str, Any]) -> Any:
    if "display_value" in item:
        if item["display_value"] is None:
            raise StructuredQueryError("INVALID_DISPLAY_VALUE", "Omit display_value or provide formatted text.")
        return str(item["display_value"])
    display_format = item.get("display_format")
    if display_format is None:
        return None
    if display_format not in {"amount", "percent", "signed_amount", "signed_percent"}:
        raise StructuredQueryError(
            "INVALID_DISPLAY_FORMAT", "Use amount, percent, signed_amount or signed_percent.",
        )
    try:
        value = Decimal(str(cell["raw_value"]))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise StructuredQueryError(
            "INVALID_DISPLAY_VALUE", "Only numeric saved cells accept amount or percent formatting.",
        ) from exc
    if not value.is_finite():
        raise StructuredQueryError("INVALID_DISPLAY_VALUE", "Non-finite cells cannot be formatted for delivery.")
    if display_format.endswith("percent"):
        value *= 100
        suffix = "%"
    else:
        suffix = ""
    sign = "+" if display_format.startswith("signed") and value > 0 else ""
    return f"{sign}{value:,.2f}{suffix}"


format_cell_display = _display


def render_frame_delivery(
    store: SessionStore,
    *,
    session_id: str,
    frame_id: str,
    rows: list[int],
    numbers: list[dict[str, Any]],
    template: str,
    mode: str = "strict",
    output_format: str = "text",
) -> dict[str, Any]:
    """Resolve raw values and cell identities in the engine, then export and render together."""
    if output_format not in {"text", "table"}:
        raise StructuredQueryError("INVALID_OUTPUT_FORMAT", "Use text or table output format.")
    saved, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
    if not meta.get("evidence_complete"):
        raise StructuredQueryError(
            "FRAME_EVIDENCE_INCOMPLETE", "The frame must have complete verified evidence before delivery.",
        )
    if not numbers:
        raise StructuredQueryError("DELIVERY_NUMBERS_EMPTY", "At least one displayed number is required.")
    if not rows or any(isinstance(row, bool) or not isinstance(row, int) for row in rows):
        raise StructuredQueryError("INVALID_EVIDENCE_ROWS", "Rows must contain zero-based integer ordinals.")
    placeholders = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", template)
    if output_format == "text" and len(placeholders) != len(set(placeholders)):
        raise StructuredQueryError(
            "DUPLICATE_DELIVERY_TOKEN",
            "Each displayed cell needs a unique braced token in the template.",
            repair_hint=(
                'Use numbers=[{"token":"{brand_1}","row":0,"column":"item.i_brand"},'
                '{"token":"{amount_1}","row":0,"column":"receipts_current"}] '
                'and template="| {brand_1} | {amount_1} |". Never reuse {n}.'
            ),
        )
    validate_frame_columns(saved, [str(item.get("column") or "") for item in numbers])
    report = export_evidence_report(store, session_id, frame_id, rows)
    resolved = []
    delivery_tokens = []
    for item in numbers:
        token = item.get("token")
        if not isinstance(token, str) or not token:
            raise StructuredQueryError("INVALID_DELIVERY_TOKEN", "Every frame number needs a non-empty token.")
        if output_format == "text" and not re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", token):
            raise StructuredQueryError(
                "INVALID_DELIVERY_TOKEN",
                "In text mode, each token must be one unique braced placeholder such as {amount_1}.",
                repair_hint="Replace descriptive or repeated tokens with unique placeholders in both numbers and template.",
            )
        if output_format == "text" and token not in template:
            raise StructuredQueryError(
                "DELIVERY_TOKEN_NOT_IN_TEMPLATE", f"Token '{token}' does not occur in the answer template.",
                repair_hint="Use the exact same unique braced token in numbers and template.",
            )
        row = item.get("row")
        if isinstance(row, bool) or not isinstance(row, int) or row not in rows:
            raise StructuredQueryError(
                "DELIVERY_ROW_NOT_EXPORTED", "Every number must use an integer row included in report rows.",
            )
        try:
            cell = cell_evidence(meta, saved, row, str(item["column"]))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise StructuredQueryError(
                "INVALID_DELIVERY_CELL", "Frame number row and column must reference a saved cell.",
            ) from exc
        declared_raw = item.get("raw_value")
        if declared_raw is not None:
            if not _same_saved_value(declared_raw, cell["raw_value"]):
                raise StructuredQueryError(
                    "DELIVERY_RAW_VALUE_MISMATCH", "Use the raw value returned by the frame, or omit raw_value.",
                    repair_hint="Omit raw_value to let MetricKite bind the saved value automatically.",
                )
        display_value = _display(item, cell)
        delivery_tokens.append(token)
        resolved.append({
            "token": token,
            "raw_value": cell["raw_value"],
            **({"display_value": display_value} if display_value is not None else {}),
            "unit": item.get("unit"),
            "source": _source(meta),
            "evidence_id": cell["cell_evidence_id"],
            "session_id": session_id,
            "frame_id": frame_id,
            "frame_evidence_id": meta["evidence_id"],
            "row_coordinate": cell["row_coordinate"],
            "column": cell["column"],
        })
    if output_format == "text" and len(delivery_tokens) != len(set(delivery_tokens)):
        raise StructuredQueryError(
            "DUPLICATE_DELIVERY_TOKEN",
            "Each numbers entry needs its own unique token.",
            repair_hint="Use row-specific names such as {amount_1}, {amount_2} and {amount_3}.",
        )
    if output_format == "text" and set(delivery_tokens) != {
        "{" + placeholder + "}" for placeholder in placeholders
    }:
        raise StructuredQueryError(
            "DELIVERY_TOKEN_SET_MISMATCH",
            "Every braced placeholder must have exactly one matching numbers entry.",
            repair_hint="Add the missing cell or remove the unused placeholder, then retry.",
        )
    if output_format == "text":
        template += (
            f"\n\n[打开 HTML 证据报告]({report['report_path']}#top)\n\n"
            f"数据凭证：session={session_id} / frame={frame_id} / "
            f"evidence={report['evidence_id']}"
        )
    if output_format == "text":
        result = render_number_answer(resolved, template=template, mode=mode, store=store)
    else:
        result = render_number_table(resolved, mode=mode, store=store)
    result["report"] = report
    result["evidence"] = report["evidence"]
    result["delivery_review"]["langfuse_attributes"]["metrickite.delivery_verified"] = (
        result["delivery_checks"]["delivery_verified"]
    )
    if result["delivery_checks"]["delivery_verified"] is not True:
        return {
            "ok": False,
            "code": "FRAME_DELIVERY_NOT_VERIFIED",
            "message": "Every controlled number must have verified evidence and an HTML link.",
            "delivery_gaps": result["delivery_gaps"],
            "delivery_checks": result["delivery_checks"],
            "repair_hint": "Use saved frame cells, include all display rows and retry the export.",
        }
    result["report_file"] = report["report_file"]
    return result
