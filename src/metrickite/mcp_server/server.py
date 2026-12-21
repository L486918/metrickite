"""FastMCP server exposing deterministic tools, SOP prompt, and catalog resources for MetricKite (溯鸢)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Sequence

from fastmcp import FastMCP

from metrickite.errors import SemanticEngineError
from metrickite.mcp_server import acceptance, discovery, inspection, tracing
from metrickite.mcp_server.sop import render_analyst_sop
from metrickite.modeling.profiler import _SUPPORTED_FILE_SUFFIXES
from metrickite.runtime.engine import (
    AnalysisEngine,
    METRICKITE_CN_NAME,
    METRICKITE_VERSION,
    METRICKITE_VISION,
)
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.frame_reader import read_frame
from metrickite.runtime.session import SessionStore
from metrickite.tracing.store import TraceStore
from metrickite.tracing.policy import TracePolicy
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
    traces_dir: str | Path | None = None,
    trace_policy: TracePolicy | None = None,
) -> FastMCP:
    """Create and configure the MetricKite FastMCP server (supports zero-model Standby Mode)."""
    explicit_model_raw = model_path if model_path is not None else os.environ.get("METRICKITE_MODEL_PATH")
    explicit_db_raw = db_path if db_path is not None else os.environ.get("METRICKITE_DB_PATH")
    resolved_sessions = _resolve_sessions_dir(sessions_dir)
    policy = trace_policy or TracePolicy.from_env()
    denied = {"ok": False, "code": "ACCESS_DENIED", "message": "Resource unavailable."}

    state: dict[str, Any] = {
        "engine": None,
        "catalog": None,
        "model_path": None,
        "db_path": None,
        "sessions_dir": resolved_sessions,
    }

    def _activate_workspace(
        target_model: Path,
        target_db: Path | str,
        target_sessions: Path,
        *,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        nonlocal state
        # Keep compatibility-only models usable for analysis, but never give
        # them a business decision that the strict CLI would not issue.
        strict_error = None
        try:
            loaded_catalog = load_catalog(target_model, strict_ossie=True)
        except SemanticEngineError as exc:
            if strict_ossie:
                raise
            loaded_catalog = load_catalog(target_model, strict_ossie=False)
            strict_error = exc.code

        # For a file inventory the model references the files directly. The
        # audit still needs the actual snapshot path for coverage and versioning.
        files = isinstance(target_db, Path) and (
            target_db.is_dir() or target_db.suffix.lower() in _SUPPORTED_FILE_SUFFIXES
        )
        executor = DuckDBExecutor(None if files else target_db)
        store = SessionStore(target_sessions, policy=policy)
        # Publish a single workspace snapshot even if another tool is mid-call.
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

    # Strict load when an explicit model is configured; otherwise auto-discover or enter Standby Mode.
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

    resolved_name = (
        server_name
        or os.environ.get("METRICKITE_SERVER_NAME")
        or "metrickite"
    )
    mcp = FastMCP(resolved_name)
    trace_root = traces_dir or os.environ.get("METRICKITE_TRACES_DIR") or Path.cwd() / ".metrickite/traces"
    trace_store = TraceStore(trace_root, policy, resolved_sessions)
    tracing.register(mcp, trace_store)

    business_tool = tracing.business_tools(mcp, trace_store, lambda: state)

    @business_tool(annotations={"readOnlyHint": True})
    def inspect_datasource(
        workspace: dict[str, Any],
        data_path: str, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        """List physical tables, views or files and their loaded model coverage, even in standby.

        Pass a local DuckDB, Parquet, CSV or JSON path or a directory of data files.
        Follow next_offset for more tables (limit 1-100). Use tables[].name with describe_table.
        """
        if policy.restricted and (data_path != workspace["db_path"] or policy.results != "raw"):
            return denied
        return inspection.inspect_datasource(
            data_path, offset, limit, catalog=workspace["catalog"], db_path=workspace["db_path"]
        )

    @business_tool(annotations={"readOnlyHint": True})
    def describe_table(
        workspace: dict[str, Any],
        data_path: str, table: str, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        """Read one table's row count, candidate keys, grain and column statistics without sample values.

        Use the logical name from inspect_datasource or an exact DuckDB schema.table.
        Follow next_offset for more columns (limit 1-100). No model is required.
        """
        if policy.restricted and (data_path != workspace["db_path"] or policy.results != "raw"):
            return denied
        return inspection.describe_table(data_path, table, offset, limit)

    # Discovery tools accept arbitrary filesystem/SQL paths. Only expose them
    # to the original trusted local client, never across a scoped boundary.
    if not policy.restricted:
        for tool in discovery.TOOLS:
            business_tool(annotations={"readOnlyHint": True})(tool)

    @business_tool()
    def load_workspace(
        workspace: dict[str, Any],
        model_path: str,
        db_path: str | None = None,
        sessions_dir: str | None = None,
        strict_ossie: bool = False,
    ) -> dict[str, Any]:
        """Hot-load an Ossie model. For audits use strict_ossie=true and db_path set to
        the DuckDB snapshot, local data file or data directory. :memory: has no audit inventory.
        """
        if policy.restricted and (
            model_path != workspace["model_path"] or db_path not in (None, workspace["db_path"])
            or sessions_dir not in (None, str(resolved_sessions))
        ):
            return denied
        target_db: Path | str
        if db_path is not None and db_path.strip():
            target_db = ":memory:" if db_path.strip() == ":memory:" else Path(db_path)
        elif workspace["db_path"] is not None:
            target_db = ":memory:" if workspace["db_path"] == ":memory:" else Path(workspace["db_path"])
        else:
            target_db = _discover_default_db()

        target_sessions = Path(sessions_dir) if sessions_dir else workspace["sessions_dir"]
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
                "ok": False, "code": "WORKSPACE_LOAD_FAILED",
                "message": "Could not read the model or open the session directory.",
                "repair_hint": "Check model_path, sessions_dir and their permissions.",
            }

        workspace.update(activated)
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

    def _audit(
        workspace: dict[str, Any],
        scope: dict[str, Any] | None, baseline: dict[str, Any] | None, *, numeric_only: bool,
    ) -> dict[str, Any]:
        if workspace["catalog"] is None:
            return {**_no_model_error(), "status": "not_checked"}
        if baseline is not None and any(
            mode != "raw" for mode in (policy.arguments, policy.sql, policy.results, policy.artifacts)
        ):
            return denied
        return acceptance.run(
            workspace["catalog"], scope, baseline, db=workspace["db_path"],
            sessions_dir=policy.directory(workspace["sessions_dir"]), strict_error=workspace["strict_error"],
            numeric_only=numeric_only, queries=workspace["engine"].queries, frames=workspace["frames"],
        )

    @business_tool(annotations={"destructiveHint": False})
    def audit_model(
        workspace: dict[str, Any],
        scope: dict[str, Any] | None = None, baseline: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Audit the loaded workspace. Pass CLI JSON objects, never paths.

        scope = {"scopes":[{"name":"sales","metrics":["amount"],"dimension_combinations":[["orders.city"]],
        "reconciliation":{"precision":{"amount":"money"}}}]}. Optional search_terms, time_roles
        and explicit_paths follow the CLI. Without baseline, read query_plan.evidence for each
        query, time_role and expected_columns. With baseline (see reconcile_metric), save new
        semantic frames. Check scopes[].accepted and checks[].next_step, not just ok.
        """
        return _audit(workspace, scope, baseline, numeric_only=False)

    @business_tool(annotations={"destructiveHint": False})
    def reconcile_metric(
        workspace: dict[str, Any],
        scope: dict[str, Any] | None = None, baseline: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compare fresh semantic frames for audit_model's scope to an independent export.

        Pass baseline as an object with source="independent_sql", catalog_version, data_version,
        cases=[{scope, time_role, query, sql, row_count, rows}]. Use one complete case per plan.
        SQL is evidence only. Inspect status, passed, scopes and cases (bounded differences).
        Use inspect_session with each session_id and frame_id for lineage. Only audit_model
        decides business acceptance. Missing evidence never passes.
        """
        return _audit(workspace, scope, baseline, numeric_only=True)

    @business_tool()
    def search_metrics(
        workspace: dict[str, Any],
        query: str, layer: str | None = None, tag: str | None = None
    ) -> dict[str, Any]:
        """Search semantic catalog metrics by keyword, synonym, or ai_context, optionally filtered by layer or tag."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return engine.search_metrics(query=query, layer=layer, tag=tag)

    @business_tool()
    def describe_metric(workspace: dict[str, Any], metric_name: str) -> dict[str, Any]:
        """Inspect a metric's definition, expression, Ossie datatype, additivity, guardrails, allowed grains, and reachable dimensions."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return engine.describe_metric(metric_name=metric_name)

    @business_tool()
    def validate_model(
        workspace: dict[str, Any],
        raw_yaml: str, strict_ossie: bool = True
    ) -> dict[str, Any]:
        """Validate a draft Apache Ossie YAML semantic model against schema, vendor extension gates, and static constraints."""
        engine: AnalysisEngine | None = workspace["engine"]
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

    @business_tool()
    def explain_query(
        workspace: dict[str, Any],
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Dry-run plan and compile a metric query into dialect SQL and join paths without querying the database."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return policy.response(engine.explain_query(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=order_by,
            explicit_paths=explicit_paths,
            limit=limit,
        ))

    @business_tool()
    def query_metrics(
        workspace: dict[str, Any],
        metrics: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        dimensions: list[str] | None = None,
        time_grain: str = "total",
        time_dimension: str | None = None,
        filters: list[dict[str, Any]] | None = None,
        having: list[dict[str, Any]] | None = None,
        order_by: list[dict[str, Any]] | None = None,
        explicit_paths: dict[str, list[str]] | None = None,
        session_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Run a metric query over [start_date, end_date) and save a frame."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return policy.response(engine.query_metrics(
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
            time_grain=time_grain,
            time_dimension=time_dimension,
            filters=filters,
            having=having,
            order_by=order_by,
            explicit_paths=explicit_paths,
            session_id=session_id,
            limit=limit,
        ))

    @business_tool()
    def compare_periods(
        workspace: dict[str, Any],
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
    ) -> dict[str, Any]:
        """Outer-align and compare current vs baseline period metrics with explicit presence flags."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return policy.response(engine.compare_periods(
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
        ))

    @business_tool()
    def breakdown_contribution(
        workspace: dict[str, Any],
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
        """Decompose period-over-period change along `by_dimension` (additive delta or exact Rate/Mix)."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return policy.response(engine.breakdown_contribution(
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
        ))

    @business_tool()
    def inspect_session(
        workspace: dict[str, Any],
        session_id: str, frame_id: str | None = None
    ) -> dict[str, Any]:
        """List session frame history or cold-load a specific frame's lineage, compiled SQL, and preview rows."""
        engine: AnalysisEngine | None = workspace["engine"]
        if engine is None:
            return _no_model_error()
        return policy.response(engine.inspect_session(session_id=session_id, frame_id=frame_id))

    @business_tool(annotations={"readOnlyHint": True})
    def get_frame(
        workspace: dict[str, Any],
        session_id: str | None = None,
        frame_id: str | None = None,
        columns: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        order_by: list[dict[str, Any]] | None = None,
        cursor: str | None = None,
        page_size: int | None = None,
        delivery_mode: str = "preview",
        format: str = "raw",
        amount_columns: list[str] | None = None,
        store_id: str | None = None,
        frame_ref_id: str | None = None,
    ) -> dict[str, Any]:
        """Read a saved Parquet frame in the current session store, even in standby.

        Pass frame_ref_id alone, or session_id and frame_id together.
        Pass the returned store_id to reject a workspace switch to another store.
        Use preview (50 rows), page with page_size, full, or export to a managed CSV (use trace_context). For next_cursor repeat
        the same selection and pass it as cursor. Filters use {field, op, value}
        (=, !=, in, <, <=, >, >=). Sort with {field, direction, nulls} before projection.
        Raw decimals are strings. Display formats selected amount_columns to two decimals.
        selection_complete covers the requested rows, result_complete the original query.
        """
        try:
            directory = workspace["sessions_dir"]
            if frame_ref_id is not None:
                if session_id is not None or frame_id is not None or store_id is not None:
                    return {"ok": False, "code": "INVALID_FRAME_REFERENCE",
                            "message": "Use frame_ref_id alone or give session_id and frame_id."}
                origin = trace_store.resolve_frame(frame_ref_id)
                if not policy.restricted and origin["directory"]:
                    directory = Path(origin["directory"])
                session_id, frame_id = origin["session_id"], origin["frame_id"]
                store_id = origin["store_id"]
                if not origin["content_hash"]:
                    return {"ok": False, "code": "FRAME_UNAVAILABLE", "message": "No saved rows available."}
            elif session_id is None or frame_id is None:
                return {"ok": False, "code": "INVALID_FRAME_REFERENCE",
                        "message": "Provide session_id and frame_id together or a frame_ref_id."}
            frames = workspace["frames"]
            frames.cursor = cursor
            frames.expected_ref = frame_ref_id
            result = read_frame(
                SessionStore(directory, create=False, policy=policy, frames=frames), session_id, frame_id,
                columns=columns, filters=filters, order_by=order_by, cursor=cursor,
                page_size=page_size, delivery_mode=delivery_mode, format=format,
                amount_columns=amount_columns, store_id=store_id,
                # Budget for the larger failure envelope before selecting rows.
                response_fields={"traceparent": "f" * 55, "export_status": "invalid_configuration",
                                 "frame_ref_id": "f" * 64, "call_id": "f" * 32, "span_id": "f" * 16, "trace_id": "f" * 32,
                                 "recording_status": "failed", "recording_error": "TRACE_STORE_ERROR"},
            )
            if policy.arguments != "raw":
                result["filters"] = policy.protect("arguments", filters)
            return result
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError, OverflowError):
            return {
                "ok": False, "code": "FRAME_READ_FAILED",
                "message": "Could not read the saved frame and its metadata.",
            }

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
            "inspect_datasource", "describe_table", *(tool.__name__ for tool in discovery.TOOLS if not policy.restricted),
        ]
        payload["audit_tools"] = ["audit_model", "reconcile_metric"]
        payload["trace_tools"] = ["start_trace", "record_trace_events", "finish_trace", "inspect_trace", "verify_claim", "trace_value", "list_traces", "get_frame"]
        payload["audit_limits"] = acceptance.LIMITS
        return json.dumps(payload, ensure_ascii=False, indent=2)

    return mcp


def run_mcp_server(
    model_path: str | Path | None = None,
    db_path: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    server_name: str | None = None,
    traces_dir: str | Path | None = None,
) -> None:
    """Create and run the MetricKite (溯鸢) FastMCP server over stdio."""
    server = create_mcp_server(
        model_path=model_path,
        db_path=db_path,
        sessions_dir=sessions_dir,
        server_name=server_name,
        traces_dir=traces_dir,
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
        "--traces-dir",
        help="Independent directory for persisted SQLite traces.",
    )
    parser.add_argument(
        "--name",
        dest="server_name",
        help="MCP server name announced during handshake.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    run_mcp_server(
        model_path=args.model_path,
        db_path=args.db_path,
        sessions_dir=args.sessions_dir,
        server_name=args.server_name,
        traces_dir=args.traces_dir,
    )


if __name__ == "__main__":
    main()
