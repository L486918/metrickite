"""Verify FilterClause, HavingClause, and OrderClause contracts across Studio and MCP."""

import asyncio

import pytest
from fastmcp import Client
from pydantic import ValidationError

from metrickite.compiler.query import dump_clauses
from metrickite.mcp_server.server import create_mcp_server
from metrickite_studio.agent import studio_agent
from metrickite_studio.services.workspace import Workspace

from tests.fixtures.studio_helpers import QUERY, make_deps


def test_clause_contracts_across_studio_and_mcp(tmp_path, model_yaml_path, warehouse_db):
    valid_order = [{"field": "gross_sales", "direction": "desc"}]
    invalid_orders = [
        [{"metric": "gross_sales", "desc": True}],
        [{"field": "gross_sales", "direction": "down"}],
        [{"field": "gross_sales", "desc": True}],
        [{"field": "gross_sales", "nulls": "middle"}],
        [{"field": ""}],
    ]
    tools = studio_agent._function_toolset.tools
    query_tool = tools["query_metrics"]
    compare_tool = tools["compare_periods"]
    for name in ("FilterClause", "HavingClause", "OrderClause"):
        assert name in str(query_tool.function_schema.json_schema)
    assert "OrderClause" in str(compare_tool.function_schema.json_schema)
    assert "FilterClause" in str(compare_tool.function_schema.json_schema)

    validate = query_tool.function_schema.validator.validate_python
    args = {**QUERY, "dimensions": ["dim_store.region"]}
    parsed = validate(
        {
            **args,
            "filters": [{"field": "dim_store.region", "op": "!=", "value": "NONE"}],
            "having": [{"metric": "gross_sales", "op": ">", "value": 0}],
            "order_by": valid_order,
        }
    )
    expected_order = [{"field": "gross_sales", "direction": "desc", "nulls": "last"}]
    assert dump_clauses(parsed["order_by"]) == expected_order

    async def check():
        ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "studio")
        deps = await make_deps(ws, [])
        try:
            server = create_mcp_server(
                model_path=model_yaml_path, db_path=warehouse_db, sessions_dir=tmp_path / "mcp"
            )
            async with Client(server) as client:
                for bad in invalid_orders:
                    payload = {**args, "order_by": bad}
                    with pytest.raises(ValidationError):
                        validate(payload)
                    result = await client.call_tool("query_metrics", payload, raise_on_error=False)
                    assert result.is_error
                result = await client.call_tool("query_metrics", {**args, "order_by": valid_order})
                assert result.data["ok"] and result.data["query"]["order_by"] == expected_order
        finally:
            await deps.observer.db.close()

    asyncio.run(check())
