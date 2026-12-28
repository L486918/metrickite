"""FastMCP server exposing deterministic tools, SOP prompt, and catalog resources for MetricKite (溯鸢)."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd
from fastmcp import FastMCP

from metrickite.compiler.query import OrderClause, dump_order
from metrickite.errors import SemanticEngineError
from metrickite.mcp_server import acceptance, discovery, inspection
from metrickite.mcp_server.sop import render_analyst_sop
from metrickite.modeling.profiler import _SUPPORTED_FILE_SUFFIXES
from metrickite.observability import observed_tool
from metrickite.runtime.answer_delivery import render_number_answer, render_number_table
from metrickite.runtime.delivery import frame_payload
from metrickite.runtime.derived_lineage import python_transform_cell_calculations
from metrickite.runtime.engine import (
    METRICKITE_CN_NAME,
    METRICKITE_VERSION,
    METRICKITE_VISION,
    AnalysisEngine,
)
from metrickite.runtime.evidence import cell_evidence, evidence_gaps, metadata_payload
from metrickite.runtime.evidence_report import export_evidence_report
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.frame_delivery import render_frame_delivery
from metrickite.runtime.frame_reader import read_frame
from metrickite.runtime.python_transform import AUTHORIZATION_TOKEN, execute_transform
from metrickite.runtime.session import SessionStore
from metrickite.semantic.catalog import CompiledSemanticCatalog
from metrickite.semantic.loader import load_catalog, load_catalog_from_yaml
from metrickite.semantic.ossie_validator import (
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
    SUPPORTED_EXTENSION_KEYS,
)


def _discover_default_model() -> Path | None:
    cwd = Path.cwd().resolve()
    for rel in ("metrickite/model.yaml", "models/model.yaml", "model.yaml"):
        candidate = cwd / rel
        if candidate.is_file():
            return candidate
    return None


def _discover_default_db() -> Path | str:
    cwd = Path.cwd().resolve()
    cwd_warehouse = cwd / "warehouse.duckdb"
    if cwd_warehouse.is_file():
        return cwd_warehouse
    duckdb_files = sorted(p for p in cwd.iterdir() if p.is_file() and p.suffix.lower() == ".duckdb")
    if len(duckdb_files) == 1:
        return duckdb_files[0]
    return ":memory:"


def _resolve_sessions_dir(explicit: str | Path | None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env_val = os.environ.get("METRICKITE_SESSIONS_DIR")
    if env_val:
        return Path(env_val)
    return Path.cwd().resolve() / ".metrickite" / "sessions"


discover_default_model = _discover_default_model
discover_default_db = _discover_default_db
resolve_sessions_dir = _resolve_sessions_dir


def _no_model_error() -> dict[str, Any]:
    return {
        "ok": False,
        "error_type": "WorkspaceNotConfiguredError",
        "code": "NO_MODEL_LOADED",
        "message": "No Apache Ossie semantic model is loaded in this MetricKite MCP session.",
        "repair_hint": (
            "Run `metrickite profile <data_path>` and `metrickite scaffold <data_path> --output metrickite/model.yaml` "
            "(or use the $metrickite-model skill), then call `load_workspace(model_path=..., db_path=...)`."
        ),
    }


def create_mcp_server(
    model_path: str | Path | None = None,
    db_path: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    server_name: str | None = None,
) -> FastMCP:
    """Create and configure the MetricKite FastMCP server (supports zero-model Standby Mode)."""
    explicit_model_raw = model_path if model_path is not None else os.environ.get("METRICKITE_MODEL_PATH")
    explicit_db_raw = db_path if db_path is not None else os.environ.get("METRICKITE_DB_PATH")
    resolved_sessions = _resolve_sessions_dir(sessions_dir)

    state: dict[str, Any] = {
        "engine": None,
        "catalog": None,
        "model_path": None,
        "db_path": None,
        "sessions_dir": resolved_sessions,
        "strict_error": None,
    }

    def _activate_workspace(
        target_model: Path,
        target_db: Path | str,
        target_sessions: Path,
        *,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        nonlocal state
        strict_error = None
        try:
            loaded_catalog = load_catalog(target_model, strict_ossie=True)
        except SemanticEngineError as exc:
            if strict_ossie:
                raise
            loaded_catalog = load_catalog(target_model, strict_ossie=False)
            strict_error = exc.code

        files = isinstance(target_db, Path) and (
            target_db.is_dir() or target_db.suffix.lower() in _SUPPORTED_FILE_SUFFIXES
        )
        executor = DuckDBExecutor(None if files else target_db, source_path=target_db if files else None)
        store = SessionStore(target_sessions)
        activated = {
            "catalog": loaded_catalog,
            "engine": AnalysisEngine(catalog=loaded_catalog, executor=executor, session_store=store),
            "model_path": str(target_model),
            "db_path": str(target_db),
            "sessions_dir": target_sessions,
            "strict_error": strict_error,
        }
        state = activated
        return activated

    def _normalize_db(raw: str | Path | None) -> Path | str:
        if raw is None or not str(raw).strip():
            return _discover_default_db()
        return ":memory:" if str(raw).strip() == ":memory:" else Path(raw)

    if explicit_model_raw:
        _activate_workspace(
            Path(explicit_model_raw),
            _normalize_db(explicit_db_raw),
            resolved_sessions,
        )
    else:
        discovered_model = _discover_default_model()
        if discovered_model is not None:
            _activate_workspace(
                discovered_model,
                _normalize_db(explicit_db_raw),
                resolved_sessions,
            )

    resolved_name = server_name or os.environ.get("METRICKITE_SERVER_NAME") or "metrickite"
    mcp = FastMCP(resolved_name)
    tool = observed_tool(mcp)

    @tool(annotations={"readOnlyHint": True})
    def inspect_datasource(data_path: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """List physical tables, views or files and their loaded model coverage, even in standby.

        Pass a local DuckDB, Parquet, CSV or JSON path or a directory of data files.
        Follow next_offset for more tables (limit 1-100). Use tables[].name with describe_table.
        """
        return inspection.inspect_datasource(
            data_path, offset, limit, catalog=state["catalog"], db_path=state["db_path"]
        )

    @tool(annotations={"readOnlyHint": True})
    def describe_table(data_path: str, table: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Read one table's row count, candidate keys, grain and column statistics without sample values.

        Use the logical name from inspect_datasource or an exact DuckDB schema.table.
        Follow next_offset for more columns (limit 1-100). No model is required.
        """
        return inspection.describe_table(data_path, table, offset, limit)

    for discovery_fn in discovery.TOOLS:
        tool(annotations={"readOnlyHint": True})(discovery_fn)

    @tool()
    def load_workspace(
        model_path: str,
        db_path: str | None = None,
        sessions_dir: str | None = None,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        """Hot-load an Ossie model. For audits use strict_ossie=true and db_path set to
        the DuckDB snapshot, local data file or data directory. :memory: has no audit inventory.
        Omit sessions_dir to keep the workspace's persistent sessions directory.
        """
        target_db: Path | str
        if db_path is not None and db_path.strip():
            target_db = ":memory:" if db_path.strip() == ":memory:" else Path(db_path)
        elif state["db_path"] is not None:
            target_db = ":memory:" if state["db_path"] == ":memory:" else Path(state["db_path"])
        else:
            target_db = _discover_default_db()

        target_sessions = Path(sessions_dir) if sessions_dir else state["sessions_dir"]
        try:
            activated = _activate_workspace(
                Path(model_path),
                target_db,
                target_sessions,
                strict_ossie=strict_ossie,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError):
            return {
                "ok": False,
                "code": "WORKSPACE_LOAD_FAILED",
                "message": "Could not read the model or open the session directory.",
                "repair_hint": "Check model_path, sessions_dir and their permissions.",
            }

        loaded_catalog = activated["catalog"]
        return {
            "ok": True,
            "model_name": loaded_catalog.model_name,
            "ossie_spec_version": loaded_catalog.ossie_spec_version,
            "catalog_version": loaded_catalog.version_hash,
            "db_path": str(target_db),
            "dataset_count": len(loaded_catalog.datasets),
            "metric_count": len(loaded_catalog.metrics),
            "relationship_count": len(loaded_catalog.relationships),
        }

    def _audit(scope: dict[str, Any] | None, baseline: dict[str, Any] | None, *, numeric_only: bool) -> dict[str, Any]:
        if state["catalog"] is None:
            return {**_no_model_error(), "status": "not_checked"}
        return acceptance.run(
            state["catalog"],
            scope,
            baseline,
            db=state["db_path"],
            sessions_dir=state["sessions_dir"],
            strict_error=state["strict_error"],
            numeric_only=numeric_only,
        )

    @tool(annotations={"destructiveHint": False})
    def audit_model(
        scope: dict[str, Any] | None = None,
        baseline: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Audit the loaded workspace. Pass CLI JSON objects, never paths.

        scope = {"scopes":[{"name":"sales","metrics":["amount"],"dimension_combinations":[["orders.city"]],
        "reconciliation":{"precision":{"amount":"money"}}}]}. Optional search_terms, time_roles
        and explicit_paths follow the CLI. Without baseline, read query_plan.evidence for each
        query, time_role and expected_columns. With baseline (see reconcile_metric), save new
        semantic frames. Check scopes[].accepted and checks[].next_step, not just ok.
        """
        return _audit(scope, baseline, numeric_only=False)

    @tool(annotations={"destructiveHint": False})
    def reconcile_metric(
        scope: dict[str, Any] | None = None,
        baseline: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compare fresh semantic frames for audit_model's scope to an independent export.

        Pass baseline as an object with source="independent_sql", catalog_version, data_version,
        cases=[{scope, time_role, query, sql, row_count, rows}]. Use one complete case per plan.
        SQL is evidence only. Inspect status, passed, scopes and cases (bounded differences).
        Use inspect_session with each session_id and frame_id for lineage. Only audit_model
        decides business acceptance. Missing evidence never passes.
        """
        return _audit(scope, baseline, numeric_only=True)

    @tool()
    def search_metrics(query: str, layer: str | None = None, tag: str | None = None) -> dict[str, Any]:
        """Search semantic catalog metrics by keyword, synonym, or ai_context, optionally filtered by layer or tag."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.search_metrics(query=query, layer=layer, tag=tag)

    @tool()
    def describe_metric(metric_name: str) -> dict[str, Any]:
        """Inspect a metric's definition, expression, Ossie datatype, additivity, guardrails, allowed grains, and reachable dimensions."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.describe_metric(metric_name=metric_name)

    @tool()
    def validate_model(raw_yaml: str, strict_ossie: bool = True) -> dict[str, Any]:
        """Validate a draft Apache Ossie YAML semantic model against schema, vendor extension gates, and static constraints."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is not None:
            return engine.validate_model(raw_yaml=raw_yaml, strict_ossie=strict_ossie)
        try:
            compiled = load_catalog_from_yaml(raw_yaml, strict_ossie=strict_ossie)
            return {
                "ok": True,
                "ossie_valid": strict_ossie,
                "model_name": compiled.model_name,
                "model_version": compiled.model_version,
                "catalog_version": compiled.version_hash,
                "dialect": compiled.dialect,
                "dataset_count": len(compiled.datasets),
                "metric_count": len(compiled.metrics),
                "relationship_count": len(compiled.relationships),
            }
        except SemanticEngineError as exc:
            return exc.to_dict()

    @tool(annotations={"readOnlyHint": True})
    def explain_query(
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Dry-run plan and compile a metric query into dialect SQL and join paths without querying the database."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.explain_query(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=dump_order(order_by),
            explicit_paths=explicit_paths,
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def query_metrics(
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Run a metric query over [start_date, end_date) and save a frame. Prefer this MCP tool over shell CLI; cite the returned citation in user-facing answers."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.query_metrics(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=dump_order(order_by),
            explicit_paths=explicit_paths,
            session_id=session_id,
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def compare_periods(
        metrics: list[str],
        current_start: str,
        current_end: str,
        baseline_start: str,
        baseline_end: str,
        dimensions: list[str] | None = None,
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        order_by: list[OrderClause] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Outer-align and compare current vs baseline metrics with cell-level calculation lineage.

        Use order_by on <metric>_abs_change or <metric>_rel_change and limit for deterministic
        Top-N. The relative change is a decimal ratio, so display 0.117 as 11.7%. Never replace
        this calculation with shell SQL, Python or mental arithmetic. Cite the returned citation.
        """
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.compare_periods(
            metrics=metrics,
            dimensions=dimensions,
            current_start=current_start,
            current_end=current_end,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
            time_dimension=time_dimension,
            filters=filters,
            explicit_paths=explicit_paths,
            session_id=session_id,
            order_by=dump_order(order_by),
            limit=limit,
        )

    @tool(annotations={"readOnlyHint": True})
    def breakdown_contribution(
        metric: str,
        current_start: str,
        current_end: str,
        baseline_start: str,
        baseline_end: str,
        by_dimension: str,
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Decompose period-over-period change along `by_dimension` (additive delta or exact Rate/Mix). Prefer this MCP tool over manual Python; cite the returned citation in user-facing answers."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is None:
            return _no_model_error()
        return engine.breakdown_contribution(
            metric=metric,
            current_start=current_start,
            current_end=current_end,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
            by_dimension=by_dimension,
            time_dimension=time_dimension,
            filters=filters,
            explicit_paths=explicit_paths,
            session_id=session_id,
        )

    @tool(annotations={"readOnlyHint": True})
    def inspect_session(session_id: str, frame_id: str | None = None) -> dict[str, Any]:
        """List saved frames or inspect a frame's frozen SQL, metric definitions, and truncation flags offline."""
        try:
            store = SessionStore(state["sessions_dir"], create=False)
            if frame_id is None:
                frames = store.list_frames(session_id)
                return {
                    "ok": True,
                    "session_id": session_id,
                    "frame_count": len(frames),
                    "frames": [
                        {
                            "frame_id": f["frame_id"],
                            "operation": f["operation"],
                            "catalog_version": f["catalog_version"],
                            "execution_source": f.get("execution_source", "unknown"),
                            "evidence_id": f.get("evidence_id"),
                            "data_version": f.get("data_version", "unknown"),
                            "evidence_complete": not evidence_gaps(f),
                            "frame_complete": f.get("frame_complete"),
                            "limit_truncated": f.get("limit_truncated"),
                            "row_count": f["row_count"],
                            "executed_at": f["executed_at"],
                            "parent_frame_ids": f.get("parent_frame_ids", []),
                        }
                        for f in frames
                    ],
                }
            df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
            return frame_payload(df, meta)
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {
                "ok": False,
                "code": "FRAME_READ_FAILED",
                "message": "Could not read the saved frame and its metadata.",
            }

    @tool(annotations={"readOnlyHint": True})
    def get_frame(
        session_id: str,
        frame_id: str,
        columns: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        cursor: str | None = None,
        page_size: int | None = None,
        delivery_mode: str = "preview",
        format: str = "raw",
        amount_columns: list[str] | None = None,
        store_id: str | None = None,
    ) -> dict[str, Any]:
        """Read a saved Parquet frame in the current session store, even offline/standby.

        Pass the returned store_id to reject a workspace switch to another store.
        Use preview (50 rows), page with page_size, full, or export to a local CSV file.
        For next_cursor repeat the same selection and pass it as cursor. Filters use
        {field, op, value} (=, !=, in, <, <=, >, >=). Sort with {field, direction, nulls}
        before projection. Raw decimals are strings. Display formats selected amount_columns
        to two decimals. selection_complete covers the requested rows, result_complete the
        original query. Cite the returned citation in user-facing answers.
        """
        try:
            return read_frame(
                SessionStore(state["sessions_dir"], create=False),
                session_id,
                frame_id,
                columns=columns,
                filters=filters,
                order_by=dump_order(order_by),
                cursor=cursor,
                page_size=page_size,
                delivery_mode=delivery_mode,
                format=format,
                amount_columns=amount_columns,
                store_id=store_id,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError, OverflowError):
            return {
                "ok": False,
                "code": "FRAME_READ_FAILED",
                "message": "Could not read the saved frame and its metadata.",
            }

    @tool(annotations={"readOnlyHint": True})
    def export_cell_evidence(
        session_id: str,
        frame_id: str,
        rows: list[int] | None = None,
    ) -> dict[str, Any]:
        """Export an offline HTML lineage report for saved cells.

        Pass zero-based saved row ordinals in rows, or omit rows for the full saved frame.
        render_number_delivery links verified numbers to this report's matching cell anchors.
        The report is local and includes query definitions, SQL and values.
        """
        try:
            return export_evidence_report(
                SessionStore(state["sessions_dir"], create=False), session_id, frame_id, rows,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "EVIDENCE_REPORT_FAILED", "message": "Could not export cell evidence."}

    @tool(annotations={"readOnlyHint": True})
    def deliver_frame_numbers(
        session_id: str,
        frame_id: str,
        rows: list[int],
        numbers: list[dict[str, Any]],
        template: str,
        mode: str = "strict",
        output_format: str = "text",
    ) -> dict[str, Any]:
        """Generate an HTML evidence report and clickable answer numbers in one mandatory delivery step.

        Use rows for zero-based saved row ordinals. Each number needs token, row, column and
        optional display_format (amount, percent, signed_amount, signed_percent). Prefer
        display_format over model-written display_value. Raw values and cell evidence IDs are
        resolved by MetricKite. Text tokens must be unique ASCII braced placeholders such as
        {amount_1}; never reuse {n}. Include every displayed cell in rows. The returned text
        already contains the HTML report link and data citation. Return it unchanged.
        """
        try:
            return render_frame_delivery(
                SessionStore(state["sessions_dir"], create=False),
                session_id=session_id, frame_id=frame_id, rows=rows,
                numbers=numbers, template=template, mode=mode, output_format=output_format,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "FRAME_DELIVERY_FAILED", "message": "Could not deliver saved frame numbers."}

    @tool(annotations={"readOnlyHint": True})
    def render_number_delivery(
        numbers: list[dict[str, Any]],
        template: str,
        mode: str = "normal",
        output_format: str = "text",
    ) -> dict[str, Any]:
        """Render a structured number manifest as text or table with adjacent source warnings.

        Call export_cell_evidence first to turn verified cell values into Markdown evidence links.
        Each number needs token, raw_value/display_value, source, evidence_id, session_id,
        frame_id, row_coordinate (zero-based saved row) and column for verification and linking.
        """
        try:
            if output_format not in {"text", "table"}:
                return {
                    "ok": False,
                    "code": "INVALID_OUTPUT_FORMAT",
                    "message": "Use text or table output format.",
                }
            renderer = render_number_answer if output_format == "text" else render_number_table
            return renderer(
                numbers,
                template=template,
                mode=mode,
                store=SessionStore(state["sessions_dir"], create=False),
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (TypeError, ValueError):
            return {"ok": False, "code": "DELIVERY_RENDER_FAILED", "message": "Could not render number delivery."}

    @tool(annotations={"destructiveHint": True})
    def run_python_transform(
        session_id: str,
        inputs: list[dict[str, Any]],
        code: str,
        params: dict[str, Any] | None = None,
        authorization: str = "",
        output_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Run an explicitly authorized local Python transform over complete saved frames.

        Each input needs {alias, session_id, frame_id, delivery_mode="full"}. Inputs are reloaded and
        hash-verified before execution. Code must assign a non-empty pandas DataFrame named result.
        Authorization must be exactly local-python. Outputs are saved as python_transform evidence.
        """
        if authorization != AUTHORIZATION_TOKEN:
            return {
                "ok": False,
                "code": "TRANSFORM_NOT_AUTHORIZED",
                "message": "Local Python execution requires explicit authorization.",
                "repair_hint": "Pass authorization exactly as local-python after host approval.",
            }
        if not inputs:
            return {
                "ok": False,
                "code": "TRANSFORM_INPUT_EMPTY",
                "message": "At least one complete saved frame is required.",
            }
        try:
            store = SessionStore(state["sessions_dir"])
            loaded: dict[str, pd.DataFrame] = {}
            input_records: list[dict[str, Any]] = []
            for item in inputs:
                alias = str(item.get("alias") or "").strip()
                frame_id = str(item.get("frame_id") or "").strip()
                input_session = str(item.get("session_id") or session_id)
                if not alias or not frame_id or alias in loaded:
                    return {
                        "ok": False,
                        "code": "INVALID_TRANSFORM_INPUT",
                        "message": "Each input needs a unique alias and frame_id.",
                        "received": item,
                    }
                if item.get("delivery_mode") != "full":
                    return {
                        "ok": False,
                        "code": "TRANSFORM_PREVIEW_REJECTED",
                        "message": "Only delivery_mode=full may be used as transform input.",
                        "received": {"alias": alias, "delivery_mode": item.get("delivery_mode")},
                    }
                df, meta = store.load_frame(input_session, frame_id, preserve_decimal=True)
                if not meta.get("evidence_complete"):
                    return {
                        "ok": False,
                        "code": "TRANSFORM_INPUT_EVIDENCE_INCOMPLETE",
                        "message": "Transform input evidence is incomplete or unverified.",
                        "received": {"alias": alias, "evidence": meta.get("evidence")},
                    }
                loaded[alias] = df
                input_records.append({
                    "alias": alias,
                    "session_id": input_session,
                    "frame_id": frame_id,
                    "evidence_id": meta.get("evidence_id"),
                    "content_hash": meta.get("content_hash"),
                    "row_count": len(df),
                    "columns": meta.get("columns"),
                    "_meta": meta,
                })
            output, execution = execute_transform(
                inputs=loaded, code=code, params=params or {},
            )
            cell_calculations = python_transform_cell_calculations(
                output, loaded, input_records, code,
            )
            for record in input_records:
                record.pop("_meta")
            output_meta = store.save_frame(
                output_session_id or session_id,
                output,
                operation="python_transform",
                catalog_version=f"python:{execution['code_hash']}",
                compiled_sql=None,
                execution_source="python_transform",
                query={
                    "transform": "python_transform",
                    "params": params or {},
                    "inputs": input_records,
                },
                business_scope={
                    "inputs": input_records,
                    "code_hash": execution["code_hash"],
                    "execution_environment": execution["execution_environment"],
                },
                summary={
                    "status": execution["status"],
                    "input_count": len(input_records),
                    "output_row_count": len(output),
                    "output_columns": [str(column) for column in output.columns],
                },
                parent_frame_ids=[item["frame_id"] for item in input_records],
                engine_version=METRICKITE_VERSION,
                cell_calculations=cell_calculations,
            )
            return {
                "ok": True,
                "session_id": output_meta["session_id"],
                "frame_id": output_meta["frame_id"],
                "evidence": metadata_payload(output_meta),
                "execution": execution,
                "inputs": input_records,
                "row_count": len(output),
                "columns": output_meta["columns"],
            }
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError) as exc:
            return {
                "ok": False,
                "code": "TRANSFORM_FAILED",
                "message": str(exc),
                "repair_hint": "Check input frames, code and params.",
            }

    @tool(annotations={"readOnlyHint": True})
    def get_cell_evidence(
        session_id: str,
        frame_id: str,
        evidence_id: str,
        row: int,
        column: str,
    ) -> dict[str, Any]:
        """Read one saved cell by its stable saved-row coordinate and verify cell evidence id."""
        try:
            store = SessionStore(state["sessions_dir"], create=False)
            df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
            if not evidence_id.startswith("ev_") or len(evidence_id) != 35:
                return {"ok": False, "code": "INVALID_EVIDENCE_ID", "message": "Evidence id is invalid."}
            if row < 0 or row >= len(df) or column not in df.columns:
                return {
                    "ok": False,
                    "code": "EVIDENCE_CELL_NOT_FOUND",
                    "message": "Saved row or column does not exist.",
                    "received": {"row": row, "column": column},
                }
            cell = cell_evidence(meta, df, row, column)
            if evidence_id != cell["cell_evidence_id"]:
                return {
                    "ok": False,
                    "code": "EVIDENCE_ID_MISMATCH",
                    "message": "Evidence id does not match this saved cell.",
                    "received": evidence_id,
                }
            return {"ok": True, **cell}
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "EVIDENCE_READ_FAILED", "message": "Could not read cell evidence."}

    @mcp.prompt()
    def metrickite_analyst_sop(question: str | None = None) -> str:
        """Built-in MetricKite (溯鸢) standard operating procedure for AI analyst agents."""
        return render_analyst_sop(state["catalog"], question=question)

    @mcp.resource("metrickite://catalog/overview", mime_type="application/json")
    def catalog_overview() -> str:
        """Return a structured JSON overview of the loaded semantic catalog."""
        catalog: CompiledSemanticCatalog | None = state["catalog"]
        if catalog is None:
            return json.dumps(
                {
                    "loaded": False,
                    "message": (
                        "No semantic model loaded yet. Call load_workspace(model_path=..., db_path=...) "
                        "or set METRICKITE_MODEL_PATH."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )

        payload: dict[str, Any] = {
            "loaded": True,
            "model_name": catalog.model_name,
            "ossie_spec_version": catalog.ossie_spec_version,
            "version_hash": catalog.version_hash,
            "dialect": catalog.dialect,
        }
        ai_obj: dict[str, Any] = {}
        if catalog.ai_context.instructions:
            ai_obj["instructions"] = catalog.ai_context.instructions
        if catalog.ai_context.synonyms:
            ai_obj["synonyms"] = list(catalog.ai_context.synonyms)
        if catalog.ai_context.examples:
            ai_obj["examples"] = list(catalog.ai_context.examples)
        if ai_obj:
            payload["ai_context"] = ai_obj

        payload["playbook"] = list(catalog.playbook)
        payload["datasets"] = [
            {
                "name": ds.name,
                "kind": ds.kind,
                "source": ds.source,
                "layer": ds.layer,
                "default_time": ds.default_time,
                "time_policy_mode": ds.time_policy_mode,
                "min_grain": ds.min_grain,
            }
            for ds in catalog.datasets.values()
        ]
        payload["metrics"] = [
            {
                "name": m.name,
                "description": m.description,
                "metric_type": m.metric_type,
                "datatype": m.ossie_datatype,
                "additivity": m.additivity,
                "enforce_pk_grain": m.enforce_pk_grain,
                "root_datasets": list(catalog.metric_root_datasets[m.name]),
                "allowed_grains": list(catalog.metric_allowed_grains(m.name)),
            }
            for m in catalog.metrics.values()
        ]
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @mcp.resource("metrickite://capabilities", mime_type="application/json")
    def capabilities() -> str:
        """Return MetricKite engine metadata, Ossie spec version, and supported extension keys."""
        engine: AnalysisEngine | None = state["engine"]
        if engine is not None:
            payload = engine.get_capabilities()
        else:
            payload = {
                "ok": True,
                "engine": "metrickite",
                "cn_name": METRICKITE_CN_NAME,
                "vision": METRICKITE_VISION,
                "version": METRICKITE_VERSION,
                "ossie_spec_version": OSSIE_SPEC_VERSION,
                "vendor_name": METRICKITE_VENDOR_NAME,
                "supported_extension_keys": sorted(SUPPORTED_EXTENSION_KEYS),
            }
        payload["loaded"] = engine is not None
        payload["datasource_tools"] = [
            "inspect_datasource",
            "describe_table",
            *(discovery_fn.__name__ for discovery_fn in discovery.TOOLS),
        ]
        payload["audit_tools"] = ["audit_model", "reconcile_metric"]
        payload["frame_tools"] = ["get_frame", "inspect_session"]
        payload["audit_limits"] = acceptance.LIMITS
        return json.dumps(payload, ensure_ascii=False, indent=2)

    return mcp


def run_mcp_server(
    model_path: str | Path | None = None,
    db_path: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    server_name: str | None = None,
) -> None:
    """Create and run the MetricKite (溯鸢) FastMCP server over stdio."""
    server = create_mcp_server(
        model_path=model_path,
        db_path=db_path,
        sessions_dir=sessions_dir,
        server_name=server_name,
    )
    server.run(transport="stdio")


def main(argv: Sequence[str] | None = None) -> None:
    """Run the MetricKite (溯鸢) MCP server over stdio."""
    parser = argparse.ArgumentParser(
        prog="metrickite-mcp",
        description="Run the MetricKite (溯鸢) FastMCP server over stdio.",
    )
    parser.add_argument(
        "--model",
        dest="model_path",
        help="Path to Apache Ossie YAML file or model directory.",
    )
    parser.add_argument(
        "--db",
        dest="db_path",
        help="Path to DuckDB database file or ':memory:'.",
    )
    parser.add_argument(
        "--sessions-dir",
        dest="sessions_dir",
        help="Directory for persisted Parquet/JSON session frames.",
    )
    parser.add_argument(
        "--name",
        dest="server_name",
        help="MCP server name announced during handshake.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if os.environ.get("METRICKITE_OTEL_EXPORT_OTLP", "1") != "0":
        try:
            from metrickite.otel_bootstrap import configure_default_otlp_exporter

            configure_default_otlp_exporter()
        except ImportError:
            # API-only installations remain valid and stay at No-Op.
            pass
    run_mcp_server(
        model_path=args.model_path,
        db_path=args.db_path,
        sessions_dir=args.sessions_dir,
        server_name=args.server_name,
    )


if __name__ == "__main__":
    main()
