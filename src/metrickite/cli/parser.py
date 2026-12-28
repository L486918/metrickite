"""CLI argument parser definitions and strict JSON/CSV option decoders."""

from __future__ import annotations

import argparse
import json
from typing import Any

from metrickite.errors import StructuredQueryError


def parse_csv_arg(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items or None


def parse_filters_arg(raw: str | None) -> list[dict[str, Any]] | None:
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


def parse_query_json(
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


def parse_limit(raw: str) -> int:
    try:
        limit = int(raw)
    except ValueError as exc:
        raise ValueError("--limit must be an integer between 1 and 10000.") from exc
    if not 1 <= limit <= 10000:
        raise ValueError("--limit must be between 1 and 10000.")
    return limit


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
        "--explicit-paths",
        action="append",
        help='JSON object mapping "dataset" or "root->dataset" to an ordered array of relationship names.',
    )
    p.add_argument(
        "--order-by",
        action="append",
        help=(
            "JSON array of clauses in priority order. Each clause has an output field, "
            "optional direction (asc/desc, default asc) and nulls (first/last, default last)."
        ),
    )
    p.add_argument("--limit", default="1000", help="Row limit (1..10000, default: 1000).")


def build_parser() -> argparse.ArgumentParser:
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
            "--baseline",
            required=required,
            help="Independent JSON export. Its SQL is never executed.",
        )
        audit_parser.add_argument(
            "--sessions-dir",
            default=".metrickite/sessions",
            help="Persist reconciliation frames here.",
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
        "frame",
        help="Read all saved rows and lineage without a model or database. Check limit_truncated.",
    )
    frame_parser.add_argument("--sessions-dir", help="Session directory (default: .metrickite/sessions).")
    frame_parser.add_argument("--session-id", required=True, help="Session ID returned by query.")
    frame_parser.add_argument("--frame-id", required=True, help="Frame ID returned by query.")
    frame_parser.add_argument(
        "--order-by",
        action="append",
        help="Sort saved rows by raw values using the same JSON clauses as query.",
    )
    frame_parser.add_argument(
        "--amount-columns",
        help="Comma-separated numeric columns to display with separators and two decimals.",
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
