"""Phase 5 end-to-end acceptance tests through the real FastMCP protocol."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastmcp import Client

from metrickite.mcp_server.server import create_mcp_server


def test_mcp_closed_loop_investigation(
    model_yaml_path: Path,
    pure_ossie_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
) -> None:
    sessions_dir = tmp_path / "mcp_sessions"
    mcp = create_mcp_server(
        model_path=model_yaml_path,
        db_path=warehouse_db,
        sessions_dir=sessions_dir,
    )

    async def _run() -> None:
        async with Client(mcp) as client:
            # Existing analysis tools remain available alongside read-only modeling.
            tools = await client.list_tools()
            tool_names = {t.name for t in tools}
            assert tool_names == {
                "load_workspace",
                "inspect_datasource",
                "describe_table",
                "suggest_table_roles",
                "discover_relationships",
                "verify_relationship",
                "suggest_metrics",
                "audit_model",
                "reconcile_metric",
                "search_metrics",
                "describe_metric",
                "validate_model",
                "explain_query",
                "query_metrics",
                "compare_periods",
                "breakdown_contribution",
                "inspect_session",
                "get_frame",
                "get_cell_evidence",
                "export_cell_evidence",
                "deliver_frame_numbers",
                "render_number_delivery",
                "run_python_transform",
            }
            analysis_tools = {tool.name: tool for tool in tools}
            for name in (
                "explain_query", "query_metrics", "compare_periods", "breakdown_contribution",
                "get_cell_evidence", "export_cell_evidence", "deliver_frame_numbers",
            ):
                assert analysis_tools[name].annotations.read_only_hint is True

            # 1b. Verify built-in SOP prompt and catalog/capabilities resources
            prompts = await client.list_prompts()
            prompt_names = {p.name for p in prompts}
            assert "metrickite_analyst_sop" in prompt_names

            sop_prompt = await client.get_prompt(
                "metrickite_analyst_sop", {"question": "排查 APAC 履约成功率下降"}
            )
            sop_text = sop_prompt.messages[0].content.text
            assert "MetricKite" in sop_text
            assert "大盘定位" in sop_text
            assert "排查 APAC 履约成功率下降" in sop_text

            resources = await client.list_resources()
            resource_uris = {str(r.uri) for r in resources}
            assert "metrickite://catalog/overview" in resource_uris
            assert "metrickite://capabilities" in resource_uris

            overview_raw = await client.read_resource("metrickite://catalog/overview")
            overview = json.loads(overview_raw[0].text)
            assert overview["model_name"] == "commerce_ops_warehouse"
            assert overview["ossie_spec_version"] == "0.3.0"
            assert len(overview["playbook"]) >= 4
            assert any(m["name"] == "fulfillment_rate" for m in overview["metrics"])

            caps_raw = await client.read_resource("metrickite://capabilities")
            caps = json.loads(caps_raw[0].text)
            assert caps["engine"] == "metrickite"
            assert caps["ossie_spec_version"] == "0.3.0"

            # 2. search_metrics & describe_metric
            s_res = (await client.call_tool("search_metrics", {"query": "履约成功率"})).data
            assert s_res["ok"] is True
            assert s_res["ossie_version"] == "0.3.0"
            assert any(m["name"] == "fulfillment_rate" for m in s_res["metrics"])

            d_res = (
                await client.call_tool(
                    "describe_metric", {"metric_name": "fulfillment_rate"}
                )
            ).data
            assert d_res["ok"] is True
            assert d_res["datatype"] == "Decimal"
            assert "dim_store.channel" in d_res["reachable_dimensions"]
            assert d_res["ratio_components"] == {
                "numerator": "fulfilled_orders",
                "denominator": "total_orders",
                "scale": 1.0,
            }

            # 2b. explain_query & validate_model over real MCP
            exp_res = (
                await client.call_tool(
                    "explain_query",
                    {
                        "metrics": ["fulfillment_rate", "incident_per_100_orders"],
                        "dimensions": ["dim_store.region"],
                        "start_date": "2026-07-01",
                        "end_date": "2026-08-01",
                    },
                )
            ).data
            assert exp_res["ok"] is True
            assert "FULL OUTER JOIN" in exp_res["compiled_sql"].upper()
            assert exp_res["expected_columns"] == [
                "dim_store.region",
                "fulfillment_rate",
                "incident_per_100_orders",
            ]

            pure_yaml = pure_ossie_yaml_path.read_text(encoding="utf-8")
            val_ok = (
                await client.call_tool(
                    "validate_model", {"raw_yaml": pure_yaml, "strict_ossie": True}
                )
            ).data
            assert val_ok["ok"] is True
            assert val_ok["ossie_valid"] is True
            assert val_ok["model_name"] == "pure_ossie_retail"

            val_bad = (
                await client.call_tool(
                    "validate_model",
                    {"raw_yaml": "version: '0.3.0'\nname: bad\ndatasets: []\n", "strict_ossie": True},
                )
            ).data
            assert val_bad["ok"] is False
            assert val_bad["code"] == "OSSIE_SCHEMA_VALIDATION_FAILED"

            # 3. compare_periods across regions -> spot APAC drop
            cmp_res = (
                await client.call_tool(
                    "compare_periods",
                    {
                        "metrics": ["fulfillment_rate", "gross_sales"],
                        "dimensions": ["dim_store.region"],
                        "current_start": "2026-07-01",
                        "current_end": "2026-08-01",
                        "baseline_start": "2026-06-01",
                        "baseline_end": "2026-07-01",
                    },
                )
            ).data
            assert cmp_res["ok"] is True
            sid = cmp_res["session_id"]
            by_region = {r["dim_store.region"]: r for r in cmp_res["rows"]}
            assert by_region["APAC"]["fulfillment_rate_abs_change"] < -0.04
            assert by_region["EMEA"]["fulfillment_rate_abs_change"] > -0.01
            assert by_region["AMER"]["fulfillment_rate_abs_change"] > -0.01

            # 4. breakdown_contribution drill-down: city -> channel -> tier
            bd_city = (
                await client.call_tool(
                    "breakdown_contribution",
                    {
                        "metric": "fulfillment_rate",
                        "current_start": "2026-07-01",
                        "current_end": "2026-08-01",
                        "baseline_start": "2026-06-01",
                        "baseline_end": "2026-07-01",
                        "by_dimension": "dim_store.city",
                        "filters": [
                            {"field": "dim_store.region", "op": "=", "value": "APAC"}
                        ],
                        "session_id": sid,
                    },
                )
            ).data
            assert bd_city["ok"] is True
            assert bd_city["reconciliation_error"] < 1e-9
            assert bd_city["rows"][0]["dim_store.city"] == "Tokyo"

            bd_channel = (
                await client.call_tool(
                    "breakdown_contribution",
                    {
                        "metric": "fulfillment_rate",
                        "current_start": "2026-07-01",
                        "current_end": "2026-08-01",
                        "baseline_start": "2026-06-01",
                        "baseline_end": "2026-07-01",
                        "by_dimension": "dim_store.channel",
                        "filters": [
                            {"field": "dim_store.region", "op": "=", "value": "APAC"},
                            {"field": "dim_store.city", "op": "=", "value": "Tokyo"},
                        ],
                        "session_id": sid,
                    },
                )
            ).data
            assert bd_channel["ok"] is True
            assert bd_channel["reconciliation_error"] < 1e-9
            assert bd_channel["rows"][0]["dim_store.channel"] == "ONLINE"

            bd_tier = (
                await client.call_tool(
                    "breakdown_contribution",
                    {
                        "metric": "fulfillment_rate",
                        "current_start": "2026-07-01",
                        "current_end": "2026-08-01",
                        "baseline_start": "2026-06-01",
                        "baseline_end": "2026-07-01",
                        "by_dimension": "dim_store.tier",
                        "filters": [
                            {"field": "dim_store.region", "op": "=", "value": "APAC"},
                            {"field": "dim_store.city", "op": "=", "value": "Tokyo"},
                            {"field": "dim_store.channel", "op": "=", "value": "ONLINE"},
                        ],
                        "session_id": sid,
                    },
                )
            ).data
            assert bd_tier["ok"] is True
            assert bd_tier["reconciliation_error"] < 1e-9
            assert bd_tier["rows"][0]["dim_store.tier"] == "FLAGSHIP"

            # 5. Cross-DWS query_metrics for shipment dispatch rate & incident surge
            q_res = (
                await client.call_tool(
                    "query_metrics",
                    {
                        "metrics": [
                            "fulfillment_rate",
                            "ontime_dispatch_rate",
                            "dispatch_cnt",
                            "delay_incident_cnt",
                            "incident_per_100_orders",
                        ],
                        "dimensions": ["dim_store.channel", "dim_store.tier"],
                        "start_date": "2026-07-10",
                        "end_date": "2026-08-01",
                        "filters": [
                            {"field": "dim_store.region", "op": "=", "value": "APAC"},
                            {"field": "dim_store.city", "op": "=", "value": "Tokyo"},
                        ],
                        "session_id": sid,
                    },
                )
            ).data
            assert q_res["ok"] is True
            slice_map = {
                (r["dim_store.channel"], r["dim_store.tier"]): r
                for r in q_res["rows"]
            }
            target_slice = slice_map[("ONLINE", "FLAGSHIP")]
            assert 0.74 <= target_slice["fulfillment_rate"] <= 0.82
            assert 0.45 <= target_slice["ontime_dispatch_rate"] <= 0.65
            assert target_slice["delay_incident_cnt"] > 1000

            # 6. inspect_session lineage & SQL audit
            hist = (await client.call_tool("inspect_session", {"session_id": sid})).data
            assert hist["ok"] is True
            assert hist["frame_count"] >= 13

            frame_audit = (
                await client.call_tool(
                    "inspect_session",
                    {"session_id": sid, "frame_id": q_res["frame_id"]},
                )
            ).data
            assert frame_audit["ok"] is True
            assert "FULL OUTER JOIN" in frame_audit["compiled_sql"].upper()
            assert frame_audit["catalog_version"].startswith("sha256:")

            # 7. Structured error & agent self-repair test over MCP
            bad_ads = (
                await client.call_tool(
                    "query_metrics",
                    {
                        "metrics": ["ads_monthly_fulfillment_rate"],
                        "dimensions": ["ads_region_sales_1m.region"],
                        "start_date": "2026-07-01",
                        "end_date": "2026-08-01",
                        "time_grain": "day",
                        "session_id": sid,
                    },
                )
            ).data
            assert bad_ads["ok"] is False
            assert bad_ads["code"] == "UNSUPPORTED_TIME_GRAIN"
            assert "fulfillment_rate" in bad_ads["candidates"]
            assert bad_ads["repair_hint"]

    asyncio.run(_run())
