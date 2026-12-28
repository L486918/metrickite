"""Unified command-line interface for MetricKite (溯鸢)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from metrickite import __version__
from metrickite.audit import audit_model, load_scope
from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.mcp_server.server import run_mcp_server
from metrickite.modeling import profile_datasource, scaffold_ossie_yaml, verify_relationship
from metrickite.reconciliation import reconcile_metric
from metrickite.runtime.delivery import frame_payload
from metrickite.runtime.engine import AnalysisEngine, METRICKITE_CN_NAME, METRICKITE_VISION
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.session import SessionStore
from metrickite.semantic.loader import load_catalog, load_catalog_from_yaml
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
    SUPPORTED_EXTENSION_KEYS,
)


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _resolve_config_path(raw: str | None, directory: Path, default_rel: str) -> str:
    if raw is None:
        return str((directory / default_rel).resolve())
    if raw == ":memory:":
        return ":memory:"
    candidate = Path(raw)
    if candidate.is_absolute():
        return str(candidate.resolve())
    return str((directory / candidate).resolve())


def _parse_csv_arg(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items or None


def _parse_filters_arg(raw: str | None) -> list[dict[str, Any]] | None:
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("--filters must be a JSON array of filter objects.")
    return parsed


def _unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key!r}")
        result[key] = value
    return result


def _parse_query_json(
    option: str, values: list[str] | None
) -> dict[str, list[str]] | list[dict[str, Any]] | None:
    if values is None:
        return None
    try:
        if len(values) != 1:
            raise ValueError("Combine all entries into one JSON value instead of repeating the option.")
        value = json.loads(values[0], object_pairs_hook=_unique_json_keys)
        # Diagnostics echo rejected input. Reject non-finite numbers and lone
        # surrogates before they can break JSON output on stdout.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if option == "--explicit-paths":
            if not isinstance(value, dict) or any(
                not isinstance(path, list) or not all(isinstance(step, str) for step in path)
                for path in value.values()
            ):
                raise ValueError("Expected a JSON object mapping datasets to arrays of relationship names.")
        elif not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ValueError("Expected a JSON array of order clauses.")
        return value
    except (ValueError, RecursionError) as exc:
        raise StructuredQueryError(
            code="CLI_ARGUMENT_ERROR",
            message=f"Invalid {option}: {exc}",
            repair_hint=(
                'Use {"dataset":["relationship"]} or {"root->dataset":["relationship"]}.'
                if option == "--explicit-paths"
                else 'Use [{"field":"metric","direction":"desc"}].'
            ),
        ) from exc


def _parse_limit(raw: str) -> int:
    try:
        limit = int(raw)
    except ValueError as exc:
        raise ValueError("--limit must be an integer between 1 and 10000.") from exc
    if not 1 <= limit <= 10000:
        raise ValueError("--limit must be between 1 and 10000.")
    return limit


def _cmd_info() -> int:
    _print_json(
        {
            "engine": "metrickite",
            "cn_name": METRICKITE_CN_NAME,
            "vision": METRICKITE_VISION,
            "version": __version__,
            "ossie_spec_version": OSSIE_SPEC_VERSION,
            "vendor_name": METRICKITE_VENDOR_NAME,
            "extension_version": METRICKITE_EXT_VERSION,
            "supported_extension_keys": sorted(SUPPORTED_EXTENSION_KEYS),
        }
    )
    return 0


def _cmd_validate(model_path: str, compat: bool) -> int:
    strict_ossie = not compat
    try:
        catalog = load_catalog(Path(model_path), strict_ossie=strict_ossie)
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except (FileNotFoundError, OSError) as exc:
        _print_json(
            {
                "ok": False,
                "code": "MODEL_PATH_NOT_FOUND",
                "message": str(exc),
            }
        )
        return 1

    _print_json(
        {
            "ok": True,
            "strict_ossie": strict_ossie,
            "model_name": catalog.model_name,
            "model_version": catalog.model_version,
            "ossie_spec_version": catalog.ossie_spec_version,
            "catalog_version": catalog.version_hash,
            "dialect": catalog.dialect,
            "dataset_count": len(catalog.datasets),
            "metric_count": len(catalog.metrics),
            "relationship_count": len(catalog.relationships),
        }
    )
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    try:
        catalog = load_catalog(args.model, strict_ossie=True)
        scope = load_scope(args.scope) if args.scope else None
        run = reconcile_metric if args.command == "reconcile" else audit_model
        report = run(catalog, scope, db=args.db, baseline=args.baseline, sessions_dir=args.sessions_dir)
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except OSError as exc:
        _print_json({"ok": False, "code": "AUDIT_READ_FAILED", "message": str(exc)})
        return 1
    _print_json(report)
    return 0


def _cmd_profile(
    data_path: str,
    *,
    sql_dir: str | None,
    schemas_raw: str | None,
    sample_limit: int,
    output: str | None,
) -> int:
    schemas = _parse_csv_arg(schemas_raw)
    try:
        profile = profile_datasource(
            data_path,
            sample_limit=sample_limit,
            sql_dir=sql_dir,
            schemas=schemas,
        )
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except (FileNotFoundError, OSError, ValueError) as exc:
        _print_json({"ok": False, "code": "PROFILE_FAILED", "message": str(exc)})
        return 1

    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(profile, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _print_json(
            {
                "ok": True,
                "output": str(out_path.resolve()),
                "profiling_stats": profile["profiling_stats"],
            }
        )
    else:
        _print_json(profile)
    return 0


def _cmd_verify_relationship(args: argparse.Namespace) -> int:
    try:
        # Keep empty components so a missing part of a composite key is an error.
        result = verify_relationship(
            args.path,
            from_table=args.from_table,
            from_columns=[c.strip() for c in args.from_columns.split(",")],
            to_table=args.to_table,
            to_columns=[c.strip() for c in args.to_columns.split(",")],
            schemas=_parse_csv_arg(args.schemas),
        )
    except SemanticEngineError as exc:
        _print_json({**exc.to_dict(), "verification_status": "pending", "adoption": "proposed"})
        return 1
    _print_json(result)
    return 0


def _cmd_scaffold(
    data_path: str,
    *,
    model_name: str | None,
    output: str | None,
    pure_ossie: bool,
    sql_dir: str | None,
    schemas_raw: str | None,
) -> int:
    schemas = _parse_csv_arg(schemas_raw)
    try:
        profile = profile_datasource(data_path, sql_dir=sql_dir, schemas=schemas)
        yaml_text = scaffold_ossie_yaml(
            profile, model_name=model_name, pure_ossie=pure_ossie
        )
        catalog = load_catalog_from_yaml(yaml_text, strict_ossie=True)
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except (FileNotFoundError, OSError, ValueError) as exc:
        _print_json({"ok": False, "code": "SCAFFOLD_FAILED", "message": str(exc)})
        return 1

    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(yaml_text, encoding="utf-8")
        _print_json(
            {
                "ok": True,
                "output": str(out_path.resolve()),
                "model_name": catalog.model_name,
                "strict_ossie": True,
                "pure_ossie": pure_ossie,
                "dataset_count": len(catalog.datasets),
                "metric_count": len(catalog.metrics),
                "relationship_count": len(catalog.relationships),
                "clarification_questions": profile["clarification_questions"],
            }
        )
    else:
        print(yaml_text, end="")
    return 0


def _cmd_explain_or_query(args: argparse.Namespace) -> int:
    blocked = (
        {"execution_source": "semantic", "semantic_success": False, "blocked": True}
        if args.command == "query" else {}
    )
    try:
        metrics = _parse_csv_arg(args.metrics)
        if not metrics:
            raise ValueError("--metrics must include at least one metric.")
        params: dict[str, Any] = {
            "metrics": metrics,
            "dimensions": _parse_csv_arg(args.dimensions),
            "start_date": args.start_date,
            "end_date": args.end_date,
            "time_grain": args.time_grain,
            "time_dimension": args.time_dimension,
            "filters": _parse_filters_arg(args.filters),
            "explicit_paths": _parse_query_json("--explicit-paths", args.explicit_paths),
            "order_by": _parse_query_json("--order-by", args.order_by),
            "limit": _parse_limit(args.limit),
        }
        catalog = load_catalog(Path(args.model))
    except SemanticEngineError as exc:
        _print_json({**exc.to_dict(), **blocked})
        return 1
    except (OSError, ValueError) as exc:
        _print_json({"ok": False, "code": "CLI_ARGUMENT_ERROR", "message": str(exc), **blocked})
        return 1

    if args.command == "query":
        try:
            store = SessionStore(args.sessions_dir or ".metrickite/sessions")
            engine = AnalysisEngine(catalog, DuckDBExecutor(args.db), store)
            result = engine.query_metrics(**params)
        except OSError as exc:
            result = {"ok": False, "code": "FRAME_WRITE_FAILED", "message": str(exc), **blocked}
    else:
        with tempfile.TemporaryDirectory(prefix="metrickite_explain_") as tmp_dir:
            engine = AnalysisEngine(catalog, DuckDBExecutor(None), SessionStore(tmp_dir))
            result = engine.explain_query(**params)

    _print_json(result)
    return 0 if result.get("ok") else 1


def _cmd_frame(args: argparse.Namespace) -> int:
    try:
        order_by = _parse_query_json("--order-by", args.order_by)
        store = SessionStore(args.sessions_dir or ".metrickite/sessions")
        df, meta = store.load_frame(args.session_id, args.frame_id, preserve_decimal=True)
        result = frame_payload(
            df, meta, max_rows=None, order_by=order_by,
            amount_columns=_parse_csv_arg(args.amount_columns),
        )
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except (OSError, ValueError) as exc:
        _print_json({"ok": False, "code": "FRAME_READ_FAILED", "message": str(exc)})
        return 1
    _print_json(result)
    return 0


def _cmd_mcp_config(
    directory: str | None,
    model: str | None,
    db: str | None,
    sessions_dir: str | None,
    name: str,
) -> int:
    resolved_dir = Path(directory).resolve() if directory else Path.cwd().resolve()
    resolved_model = _resolve_config_path(model, resolved_dir, "metrickite/model.yaml")
    resolved_db = _resolve_config_path(db, resolved_dir, "warehouse.duckdb")
    resolved_sessions = _resolve_config_path(sessions_dir, resolved_dir, ".metrickite/sessions")

    _print_json(
        {
            "mcpServers": {
                name: {
                    "command": "uv",
                    "args": ["run", "--directory", str(resolved_dir), "metrickite-mcp"],
                    "env": {
                        "METRICKITE_MODEL_PATH": resolved_model,
                        "METRICKITE_DB_PATH": resolved_db,
                        "METRICKITE_SESSIONS_DIR": resolved_sessions,
                        "METRICKITE_SERVER_NAME": name,
                    },
                }
            }
        }
    )
    return 0


def _add_query_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--model", required=True, help="Path to Apache Ossie YAML file or model directory.")
    p.add_argument("--metrics", required=True, help="Comma-separated metric names.")
    p.add_argument("--dimensions", help="Comma-separated qualified dimensions (<dataset>.<field>).")
    p.add_argument("--start", dest="start_date", help="Inclusive start date/datetime (ISO format).")
    p.add_argument("--end", dest="end_date", help="Exclusive end date/datetime (ISO format).")
    p.add_argument("--time-grain", default="total", help="Time grain (total, day, month, PT15M, ...).")
    p.add_argument("--time-dimension", help="Optional qualified role-playing time dimension.")
    p.add_argument("--filters", help="Optional JSON array of {field, op, value} filter objects.")
    p.add_argument(
        "--explicit-paths", action="append",
        help='JSON object mapping "dataset" or "root->dataset" to an ordered array of relationship names.',
    )
    p.add_argument(
        "--order-by", action="append",
        help=(
            "JSON array of clauses in priority order. Each clause has an output field, "
            "optional direction (asc/desc, default asc) and nulls (first/last, default last)."
        ),
    )
    p.add_argument("--limit", default="1000", help="Row limit (1..10000, default: 1000).")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metrickite",
        description="MetricKite (溯鸢) — Apache Ossie-compliant deterministic semantic engine CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("info", help="Print engine version, Ossie spec, and extension capabilities.")

    val_parser = subparsers.add_parser("validate", help="Validate an Apache Ossie YAML model or directory.")
    val_parser.add_argument("path", help="Path to YAML file or semantic model directory.")
    val_parser.add_argument(
        "--compat",
        action="store_true",
        help="Allow legacy Ossie v0.2 / compact syntax instead of strict Ossie v0.3.0 schema.",
    )

    for command, help_text in (
        ("audit", "Check business scopes. Execute semantic queries only with --baseline."),
        ("reconcile", "Compare fresh full semantic frames with independent grouped results."),
    ):
        audit_parser = subparsers.add_parser(command, help=help_text)
        required = command == "reconcile"
        audit_parser.add_argument("--model", required=True, help="Apache Ossie YAML file or model directory.")
        audit_parser.add_argument("--scope", required=required, help="YAML or JSON business scopes.")
        audit_parser.add_argument("--db", required=required, help="Read-only DuckDB or files, as for profile.")
        audit_parser.add_argument(
            "--baseline", required=required, help="Independent JSON export. Its SQL is never executed.",
        )
        audit_parser.add_argument(
            "--sessions-dir", default=".metrickite/sessions", help="Persist reconciliation frames here.",
        )

    prof_parser = subparsers.add_parser(
        "profile",
        help="Deterministically inspect DuckDB or Parquet/CSV files and discover PKs/FKs.",
    )
    prof_parser.add_argument("path", help="Path to .duckdb file, data file, or directory of Parquet/CSV/JSON files.")
    prof_parser.add_argument("--sql-dir", help="Optional directory of SQL/dbt files for JOIN lineage hints.")
    prof_parser.add_argument("--schemas", help="Optional comma-separated DuckDB schema names to profile.")
    prof_parser.add_argument("--sample-limit", type=int, default=1000, help="Distinct key sample cap for containment.")
    prof_parser.add_argument("--output", help="Write full profile JSON to file and print summary.")

    verify_parser = subparsers.add_parser(
        "verify-relationship",
        help="Check a relationship against all source and target keys, read-only.",
    )
    verify_parser.add_argument("path", help="Same DuckDB or file datasource as profile.")
    verify_parser.add_argument("--from-table", required=True, help="Source table name from profile.")
    verify_parser.add_argument("--from-columns", required=True, help="Ordered, comma-separated source keys.")
    verify_parser.add_argument("--to-table", required=True, help="Target table name from profile.")
    verify_parser.add_argument("--to-columns", required=True, help="Target keys in the same order.")
    verify_parser.add_argument("--schemas", help="Optional comma-separated DuckDB schema names.")

    scaf_parser = subparsers.add_parser(
        "scaffold",
        help="Generate a strictly valid Apache Ossie v0.3.0 YAML draft from data profiling.",
    )
    scaf_parser.add_argument("path", help="Path to .duckdb file, data file, or directory of Parquet/CSV/JSON files.")
    scaf_parser.add_argument("--name", help="Override scaffolded semantic model name.")
    scaf_parser.add_argument("--output", help="Write generated YAML to file and print JSON summary.")
    scaf_parser.add_argument(
        "--pure-ossie",
        action="store_true",
        help="Emit zero-extension pure Apache Ossie v0.3.0 YAML without METRICKITE extensions.",
    )
    scaf_parser.add_argument("--sql-dir", help="Optional directory of SQL/dbt files for JOIN lineage hints.")
    scaf_parser.add_argument("--schemas", help="Optional comma-separated DuckDB schema names to profile.")

    explain_parser = subparsers.add_parser(
        "explain",
        help="Dry-run plan and compile a semantic query into SQL without touching the database.",
    )
    _add_query_common_args(explain_parser)

    query_parser = subparsers.add_parser(
        "query",
        help="Compile and execute a semantic query against DuckDB or :memory: Parquet/CSV sources.",
    )
    query_parser.add_argument("--db", default=":memory:", help="DuckDB path or ':memory:' (default: ':memory:').")
    query_parser.add_argument("--sessions-dir", help="Session persistence directory (default: .metrickite/sessions).")
    _add_query_common_args(query_parser)

    frame_parser = subparsers.add_parser(
        "frame", help="Read all saved rows and lineage without a model or database. Check limit_truncated."
    )
    frame_parser.add_argument("--sessions-dir", help="Session directory (default: .metrickite/sessions).")
    frame_parser.add_argument("--session-id", required=True, help="Session ID returned by query.")
    frame_parser.add_argument("--frame-id", required=True, help="Frame ID returned by query.")
    frame_parser.add_argument(
        "--order-by", action="append",
        help="Sort saved rows by raw values using the same JSON clauses as query.",
    )
    frame_parser.add_argument(
        "--amount-columns", help="Comma-separated numeric columns to display with separators and two decimals.",
    )

    cfg_parser = subparsers.add_parser(
        "mcp-config",
        help="Print a portable JSON mcpServers configuration snippet for MCP clients.",
    )
    cfg_parser.add_argument("--directory", help="Workspace directory for `uv run --directory`.")
    cfg_parser.add_argument("--model", help="Path to Apache Ossie YAML file or directory.")
    cfg_parser.add_argument("--db", help="DuckDB file path or ':memory:'.")
    cfg_parser.add_argument("--sessions-dir", help="Directory for persisted session frames.")
    cfg_parser.add_argument("--name", default="metrickite", help="MCP server name (default: metrickite).")

    serve_parser = subparsers.add_parser("serve", help="Start the MetricKite MCP server over stdio.")
    serve_parser.add_argument("--model", help="Path to Apache Ossie YAML file or directory.")
    serve_parser.add_argument("--db", help="DuckDB file path or ':memory:'.")
    serve_parser.add_argument("--sessions-dir", help="Directory for persisted session frames.")
    serve_parser.add_argument("--name", help="MCP server name announced during handshake.")

    studio = subparsers.add_parser("studio", help="Start the optional local Studio web app.")
    studio.add_argument("--model", help="Ossie YAML file or directory.")
    studio.add_argument("--db", help="DuckDB database or local data source.")
    studio.add_argument("--sessions-dir", help="Core session storage directory.")
    studio.add_argument("--port", type=int, default=8765)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the unified `metrickite` CLI."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "info":
        return _cmd_info()
    if args.command == "validate":
        return _cmd_validate(args.path, compat=args.compat)
    if args.command in ("audit", "reconcile"):
        return _cmd_audit(args)
    if args.command == "profile":
        return _cmd_profile(
            args.path,
            sql_dir=args.sql_dir,
            schemas_raw=args.schemas,
            sample_limit=args.sample_limit,
            output=args.output,
        )
    if args.command == "verify-relationship":
        return _cmd_verify_relationship(args)
    if args.command == "scaffold":
        return _cmd_scaffold(
            args.path,
            model_name=args.name,
            output=args.output,
            pure_ossie=args.pure_ossie,
            sql_dir=args.sql_dir,
            schemas_raw=args.schemas,
        )
    if args.command in ("explain", "query"):
        return _cmd_explain_or_query(args)
    if args.command == "frame":
        return _cmd_frame(args)
    if args.command == "mcp-config":
        return _cmd_mcp_config(
            directory=args.directory,
            model=args.model,
            db=args.db,
            sessions_dir=args.sessions_dir,
            name=args.name,
        )
    if args.command == "studio":
        try:
            from metrickite_studio.app import serve
        except ModuleNotFoundError as exc:
            parser.error(f"Studio requires metrickite[studio] (missing {exc.name}). Run uv sync --extra studio.")
        serve(args)
        return 0
    if args.command == "serve":
        run_mcp_server(
            model_path=args.model,
            db_path=args.db,
            sessions_dir=args.sessions_dir,
            server_name=args.name,
        )
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
