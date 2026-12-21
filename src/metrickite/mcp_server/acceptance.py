"""Bounded MCP views of the CLI's business audit and full-frame reconciliation."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Any

import duckdb
from pydantic import ValidationError

from metrickite import audit, reconciliation
from metrickite.errors import SemanticEngineError
from metrickite.tracing.queries import QueryLog
from metrickite.tracing.frames import FrameLog
from metrickite.semantic.catalog import CompiledSemanticCatalog


_Record = dict[str, Any]
LIMITS = {
    "scope_bytes": 32 * 1024,
    "baseline_bytes": 4 * 1024 * 1024,
    "plans": 32,
    "differences_per_case": 20,
    "findings": 20,
    "report_bytes": 128 * 1024,
}
_REPAIRS = {
    "RECONCILIATION_NOT_RUN": "Supply a complete independent_sql baseline for the declared scope.",
    "NO_DATASOURCE": "Call load_workspace with db_path set to the frozen snapshot.",
    "CATALOG_VERSION_MISMATCH": "Check load_workspace's catalog_version and export for that model.",
    "DATA_VERSION_MISMATCH": "Use the same frozen snapshot for the export and workspace.",
    "DATASOURCE_CHANGED": "Freeze the snapshot and keep sessions outside the data directory.",
    "INVALID_RECONCILIATION_RULES": "Set precision for every metric and rank_by to a requested metric.",
    "INVALID_BASELINE_SQL": "Export all groups with one independent SELECT over the required sources.",
    "BASELINE_ROW_COUNT_MISMATCH": "Provide the entire independent result and its exact row_count.",
    "MISSING_BASELINE_CASE": "Export one full case for this scope, time_role and query from audit_model.",
    "RECONCILIATION_ERROR": "Check snapshot access, frame storage, export columns and finite numeric values.",
    "RECONCILIATION_FAILED": "Check each case's code and next_step against the matching audit plan.",
    "NO_QUERY_PLAN": "Declare metrics and resolve planning errors in audit_model before exporting.",
    "INCOMPLETE_SEMANTIC_FRAME": "The semantic query exceeds 10000 rows. Review the required grain.",
    "SOURCE_NOT_VERIFIED": "Check source_coverage in audit_model on the same snapshot.",
    "GROUP_MISMATCH": "Review grouping keys, nulls, precision and rank against the full CLI report.",
    "MATCHED": "Retain both versions and frame IDs. Check scopes[].accepted in audit_model.",
}


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _select(record: _Record, *keys: str) -> _Record:
    return {key: record[key] for key in keys if key in record}


def _diagnostic(record: _Record) -> None:
    # Pydantic, SQL parsers and DuckDB may echo entire inputs or offending rows.
    record.pop("message", None)
    if "error" in record:
        record["error"] = _select(record["error"], "code", "repair_hint", "candidates")
    record["next_step"] = _REPAIRS.get(record.get("code")) or (
        record.get("error", {}).get("repair_hint")
        or "Check the scope, time role and exact query against audit_model's plans and the independent export."
    )


def _case(case: _Record) -> None:
    _diagnostic(case)
    # SQL can contain private file paths and literal filters. The session retains it.
    case.pop("compiled_sql", None)
    if "differences" not in case:
        return

    differences = case["differences"]
    case["difference_count"] = len(differences)
    case["difference_counts"] = dict(Counter(d["kind"] for d in differences))
    # Group keys may themselves be identifying data. Use case-local ordinals
    # to relate rank and amount errors without sending labels or source rows.
    groups = {}
    shown = []
    for diff in differences[:LIMITS["differences_per_case"]]:
        # Include the scalar type so that a boolean key never aliases an integer.
        key = tuple((type(v), v) for v in diff["key"].values())
        group = groups.setdefault(key, len(groups) + 1)
        item = {"group": group, **_select(diff, "kind", "side", "metric", "delta")}
        if diff["kind"] in {"rank", "frame_order"}:
            item.update(_select(diff, "expected", "actual"))
        elif diff["kind"] == "value" and diff["delta"] is None:
            item["null_side"] = "baseline" if diff["expected"] is None else "semantic"
        shown.append(item)
    case["differences"] = shown
    case["differences_truncated"] = len(shown) < len(differences)


def _project(report: _Record, numeric_only: bool) -> None:
    """Reduce a fresh report only after the engine made the complete decision."""
    if numeric_only:
        for scope in report["scopes"]:
            _diagnostic(scope)
        for case in report["cases"]:
            _case(case)
        report["next_step"] = (
            "Declare a non-empty scope." if not report["scopes"] else
            _REPAIRS["MATCHED"] if report["passed"] else
            "Review scopes and cases for blocking codes and next steps."
        )
        return

    report.pop("model_instructions", None)
    inventory = report["inventory"]
    inventory["evidence"] = _select(
        inventory["evidence"], "code", "source_type", "table_count", "included_count",
        "missing_datasets", "unversioned_datasets",
    )
    aggregation = report["aggregation"]["evidence"]
    findings = aggregation["findings"]
    findings.sort(key=lambda finding: not finding["affected_scopes"])
    aggregation["finding_count"] = len(findings)
    aggregation["findings_truncated"] = len(findings) > LIMITS["findings"]
    aggregation["findings"] = [
        _select(f, "metric", "field", "column", "semantic_role", "basis", "affected_scopes", "next_step")
        for f in findings[:LIMITS["findings"]]
    ]

    for scope in report["scopes"]:
        for check in scope["checks"]:
            evidence = check["evidence"]
            if check["check"] == "definition":
                check["evidence"] = _select(evidence, "metric", "root_datasets", "additivity", "unit", "basis")
            elif check["check"] == "reconciliation":
                _diagnostic(evidence)
                check["next_step"] = evidence.pop("next_step")
                for case in evidence.get("cases", []):
                    _case(case)
            elif "error" in evidence:
                evidence["error"] = _select(evidence["error"], "code", "repair_hint", "candidates")


def run(
    catalog: CompiledSemanticCatalog, scope: _Record | None, baseline: _Record | None, *,
    db: str, sessions_dir: Path, strict_error: str | None, numeric_only: bool,
    queries: QueryLog | None = None, frames: FrameLog | None = None,
) -> _Record:
    """Run against one loaded workspace. Only the workspace can supply paths."""

    def failure(code: str, message: str, hint: str) -> _Record:
        return {
            "ok": False, "catalog_version": catalog.version_hash, "status": "failed",
            ("passed" if numeric_only else "accepted"): False,
            "code": code, "message": message, "repair_hint": hint,
        }

    if strict_error:
        return failure(
            strict_error, "The loaded model did not pass strict Ossie validation.",
            "Validate the draft and call load_workspace with strict_ossie=true.",
        )

    for name, value, code in (
        ("scope", scope, "INVALID_AUDIT_SCOPE"), ("baseline", baseline, "INVALID_BASELINE"),
    ):
        if value is None:
            continue
        try:
            if not isinstance(value, dict):
                raise ValueError
            size = _size(value)
        except (ValueError, TypeError, RecursionError):
            return failure(code, f"Invalid {name}.", f"Pass {name} as a JSON object, never a path.")
        if size > LIMITS[f"{name}_bytes"]:
            return failure(
                "AUDIT_REQUEST_TOO_LARGE", f"{name} exceeds the MCP byte budget.",
                "Run the complete export locally with metrickite audit or reconcile. Never trim rows.",
            )

    try:
        request = audit.AuditRequest.model_validate({} if scope is None else scope)
    except ValidationError:
        return failure(
            "INVALID_AUDIT_SCOPE", "Invalid business scope.",
            "Use a scopes list with unique names, metric lists, matching search_terms and distinct time roles.",
        )
    plans = sum(max(1, len(s.time_roles)) * max(1, len(s.dimension_combinations)) for s in request.scopes)
    if plans > LIMITS["plans"]:
        return failure(
            "AUDIT_REQUEST_TOO_LARGE", "Too many time role and dimension combinations.",
            f"Use at most {LIMITS['plans']} plans per request or run the full audit locally.",
        )
    try:
        operation = reconciliation.reconcile_metric if numeric_only else audit.audit_model
        report = operation(
            catalog, request, db=None if db == ":memory:" else db,
            baseline=baseline, sessions_dir=sessions_dir, queries=queries, frames=frames,
        )
        _project(report, numeric_only)
        if _size(report) > LIMITS["report_bytes"]:
            return failure(
                "AUDIT_REPORT_TOO_LARGE", "The complete report exceeds the MCP response budget.",
                "Request fewer scopes or use metrickite audit or reconcile locally for full evidence.",
            )
        return report
    except SemanticEngineError as exc:
        return failure(exc.code, "Could not complete the requested checks.", exc.repair_hint)
    except (duckdb.Error, OSError, ValueError, TypeError, OverflowError, RecursionError):
        return failure(
            "AUDIT_READ_FAILED", "Could not evaluate the workspace or independent export.",
            "Check the snapshot, session directory, scope and export format before retrying.",
        )
