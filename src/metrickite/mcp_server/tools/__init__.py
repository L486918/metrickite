"""Registry binding all MetricKite MCP tool groups."""

from __future__ import annotations

from typing import Any, Callable

from metrickite.mcp_server.state import MCPWorkspaceState
from metrickite.mcp_server.tools.datasource import register_datasource_tools
from metrickite.mcp_server.tools.evidence import register_evidence_tools
from metrickite.mcp_server.tools.governance import register_governance_tools
from metrickite.mcp_server.tools.query import register_query_tools
from metrickite.mcp_server.tools.workspace import register_workspace_tools


def register_all_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    """Register every MetricKite MCP tool grouped by capability."""
    register_datasource_tools(tool, state)
    register_workspace_tools(tool, state)
    register_governance_tools(tool, state)
    register_query_tools(tool, state)
    register_evidence_tools(tool, state)
