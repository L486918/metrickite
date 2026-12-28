"""Datasource inspection and semantic discovery MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from metrickite.mcp_server import discovery, inspection
from metrickite.mcp_server.state import MCPWorkspaceState


def register_datasource_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    @tool(annotations={"readOnlyHint": True})
    def inspect_datasource(data_path: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """List physical tables, views or files and their loaded model coverage, even in standby.

        Pass a local DuckDB, Parquet, CSV or JSON path or a directory of data files.
        Follow next_offset for more tables (limit 1-100). Use tables[].name with describe_table.
        """
        return inspection.inspect_datasource(
            data_path, offset, limit, catalog=state.catalog, db_path=state.db_path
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
