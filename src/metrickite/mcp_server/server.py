"""Slim FastMCP server entrypoint composing workspace state, tools, and resources."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from pathlib import Path

from fastmcp import FastMCP

from metrickite.mcp_server.resources import register_prompts_and_resources
from metrickite.mcp_server.state import MCPWorkspaceState
from metrickite.mcp_server.tools import register_all_tools
from metrickite.observability import observed_tool
from metrickite.workspace import (
    discover_default_db,
    discover_default_model,
    resolve_sessions_dir,
)


def create_mcp_server(
    model_path: str | Path | None = None,
    db_path: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    server_name: str | None = None,
) -> FastMCP:
    """Create and configure the MetricKite FastMCP server (supports zero-model Standby Mode)."""
    state = MCPWorkspaceState(
        model_path=model_path,
        db_path=db_path,
        sessions_dir=sessions_dir,
    )
    resolved_name = server_name or os.environ.get("METRICKITE_SERVER_NAME") or "metrickite"
    mcp = FastMCP(resolved_name)
    tool = observed_tool(mcp)

    register_all_tools(tool, state)
    register_prompts_and_resources(mcp, state)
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
            from metrickite.observability.otlp import configure_default_otlp_exporter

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


__all__ = [
    "create_mcp_server",
    "discover_default_db",
    "discover_default_model",
    "main",
    "resolve_sessions_dir",
    "run_mcp_server",
]


if __name__ == "__main__":
    main()
