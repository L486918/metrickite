"""MCP prompt and read-only resource registration."""

from __future__ import annotations

import json
from typing import Any

from fastmcp import FastMCP

from metrickite.mcp_server import acceptance, discovery
from metrickite.mcp_server.sop import render_analyst_sop
from metrickite.mcp_server.state import MCPWorkspaceState
from metrickite.runtime.engine import (
    METRICKITE_CN_NAME,
    METRICKITE_VERSION,
    METRICKITE_VISION,
    AnalysisEngine,
)
from metrickite.semantic.catalog import CompiledSemanticCatalog
from metrickite.semantic.ossie_validator import (
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
    SUPPORTED_EXTENSION_KEYS,
)


def register_prompts_and_resources(mcp: FastMCP, state: MCPWorkspaceState) -> None:
    @mcp.prompt()
    def metrickite_analyst_sop(question: str | None = None) -> str:
        """Built-in MetricKite (溯鸢) standard operating procedure for AI analyst agents."""
        return render_analyst_sop(state.catalog, question=question)

    @mcp.resource("metrickite://catalog/overview", mime_type="application/json")
    def catalog_overview() -> str:
        """Return a structured JSON overview of the loaded semantic catalog."""
        catalog: CompiledSemanticCatalog | None = state.catalog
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
        engine: AnalysisEngine | None = state.engine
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
            "inspect_datasource",
            "describe_table",
            *(discovery_fn.__name__ for discovery_fn in discovery.TOOLS),
        ]
        payload["audit_tools"] = ["audit_model", "reconcile_metric"]
        payload["frame_tools"] = ["get_frame", "inspect_session"]
        payload["audit_limits"] = acceptance.LIMITS
        return json.dumps(payload, ensure_ascii=False, indent=2)
