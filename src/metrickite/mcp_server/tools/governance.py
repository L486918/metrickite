"""Business audit and independent reconciliation MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from metrickite.mcp_server import acceptance
from metrickite.mcp_server.state import MCPWorkspaceState, no_model_error


def register_governance_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    def _audit(
        scope: dict[str, Any] | None,
        baseline: dict[str, Any] | None,
        *,
        numeric_only: bool,
    ) -> dict[str, Any]:
        if state.catalog is None:
            return {**no_model_error(), "status": "not_checked"}
        return acceptance.run(
            state.catalog,
            scope,
            baseline,
            db=state.db_path,
            sessions_dir=state.sessions_dir,
            strict_error=state.strict_error,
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
