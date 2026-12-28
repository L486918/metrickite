"""CLI subcommand handlers dispatching to Core, Governance, MCP, and optional Studio."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
from typing import Any

from metrickite import __version__
from metrickite.cli.parser import (
    parse_csv_arg,
    parse_filters_arg,
    parse_limit,
    parse_query_json,
)
from metrickite.errors import SemanticEngineError
from metrickite.governance import audit_model, load_scope, reconcile_metric
from metrickite.mcp_server.server import run_mcp_server
from metrickite.modeling import profile_datasource, scaffold_ossie_yaml, verify_relationship
from metrickite.runtime.delivery import frame_payload
from metrickite.runtime.engine import METRICKITE_CN_NAME, METRICKITE_VISION, AnalysisEngine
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


def cmd_info() -> int:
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


def cmd_validate(model_path: str, compat: bool) -> int:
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


def cmd_audit(args: argparse.Namespace) -> int:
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


def cmd_profile(
    data_path: str,
    *,
    sql_dir: str | None,
    schemas_raw: str | None,
    sample_limit: int,
    output: str | None,
) -> int:
    schemas = parse_csv_arg(schemas_raw)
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


def cmd_verify_relationship(args: argparse.Namespace) -> int:
    try:
        # Keep empty components so a missing part of a composite key is an error.
        result = verify_relationship(
            args.path,
            from_table=args.from_table,
            from_columns=[c.strip() for c in args.from_columns.split(",")],
            to_table=args.to_table,
            to_columns=[c.strip() for c in args.to_columns.split(",")],
            schemas=parse_csv_arg(args.schemas),
        )
    except SemanticEngineError as exc:
        _print_json({**exc.to_dict(), "verification_status": "pending", "adoption": "proposed"})
        return 1
    _print_json(result)
    return 0


def cmd_scaffold(
    data_path: str,
    *,
    model_name: str | None,
    output: str | None,
    pure_ossie: bool,
    sql_dir: str | None,
    schemas_raw: str | None,
) -> int:
    schemas = parse_csv_arg(schemas_raw)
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


def cmd_explain_or_query(args: argparse.Namespace) -> int:
    blocked = (
        {"execution_source": "semantic", "semantic_success": False, "blocked": True}
        if args.command == "query"
        else {}
    )
    try:
        metrics = parse_csv_arg(args.metrics)
        if not metrics:
            raise ValueError("--metrics must include at least one metric.")
        params: dict[str, Any] = {
            "metrics": metrics,
            "dimensions": parse_csv_arg(args.dimensions),
            "start_date": args.start_date,
            "end_date": args.end_date,
            "time_grain": args.time_grain,
            "time_dimension": args.time_dimension,
            "filters": parse_filters_arg(args.filters),
            "explicit_paths": parse_query_json("--explicit-paths", args.explicit_paths),
            "order_by": parse_query_json("--order-by", args.order_by),
            "limit": parse_limit(args.limit),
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


def cmd_frame(args: argparse.Namespace) -> int:
    try:
        order_by = parse_query_json("--order-by", args.order_by)
        store = SessionStore(args.sessions_dir or ".metrickite/sessions")
        df, meta = store.load_frame(args.session_id, args.frame_id, preserve_decimal=True)
        result = frame_payload(
            df,
            meta,
            max_rows=None,
            order_by=order_by,
            amount_columns=parse_csv_arg(args.amount_columns),
        )
    except SemanticEngineError as exc:
        _print_json(exc.to_dict())
        return 1
    except (OSError, ValueError) as exc:
        _print_json({"ok": False, "code": "FRAME_READ_FAILED", "message": str(exc)})
        return 1
    _print_json(result)
    return 0


def cmd_mcp_config(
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


def dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.command == "info":
        return cmd_info()
    if args.command == "validate":
        return cmd_validate(args.path, compat=args.compat)
    if args.command in ("audit", "reconcile"):
        return cmd_audit(args)
    if args.command == "profile":
        return cmd_profile(
            args.path,
            sql_dir=args.sql_dir,
            schemas_raw=args.schemas,
            sample_limit=args.sample_limit,
            output=args.output,
        )
    if args.command == "verify-relationship":
        return cmd_verify_relationship(args)
    if args.command == "scaffold":
        return cmd_scaffold(
            args.path,
            model_name=args.name,
            output=args.output,
            pure_ossie=args.pure_ossie,
            sql_dir=args.sql_dir,
            schemas_raw=args.schemas,
        )
    if args.command in ("explain", "query"):
        return cmd_explain_or_query(args)
    if args.command == "frame":
        return cmd_frame(args)
    if args.command == "mcp-config":
        return cmd_mcp_config(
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
