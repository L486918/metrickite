"""Read-only projection of a CompiledSemanticCatalog with Core audit status."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from metrickite.governance import audit_model
from metrickite.errors import SemanticEngineError
from metrickite.semantic.catalog import CompiledSemanticCatalog


def _acceptance(catalog: CompiledSemanticCatalog, source: Path | str) -> dict[str, Any]:
    empty: dict[str, Any] = {"status": "not_checked", "accepted": False, "scopes": []}
    if not catalog.metrics:
        return empty
    db_arg = source if source != ":memory:" else None
    try:
        report = audit_model(catalog, db=db_arg)
    except (SemanticEngineError, OSError, ValueError):
        return {**empty, "status": "source_unavailable"}
    scopes = [
        {
            "name": scope["name"],
            "metrics": scope["metrics"],
            "status": scope["status"],
            "accepted": bool(scope.get("accepted")),
        }
        for scope in report.get("scopes", [])
    ]
    return {
        "status": report.get("status", "not_checked"),
        "accepted": bool(report.get("accepted")),
        "scopes": scopes,
    }


def project(
    catalog: CompiledSemanticCatalog, source: Path | str, strict_error: dict[str, Any] | None
) -> dict[str, Any]:
    datasets = [
        {
            "name": d.name,
            "source": d.source,
            "role": d.kind,
            "description": d.description,
            "primary_key": d.primary_key,
            "unique_keys": d.unique_keys,
            "layer": d.layer,
            "time_policy": {
                "mode": d.time_policy_mode,
                "default_time": d.default_time,
                "column_type": d.time_column_type,
                "partition_key": d.partition_key,
                "partition_format": d.partition_format,
                "min_grain": d.min_grain,
                "allowed_grains": d.allowed_grains,
                "max_range_days": d.max_range_days,
            },
            "fields": [
                {
                    "name": f.name,
                    "expression": f.expression,
                    "datatype": f.ossie_datatype,
                    "dimension": f.is_dimension,
                    "is_time": f.is_time,
                    "description": f.description,
                }
                for f in d.fields.values()
            ],
        }
        for d in catalog.datasets.values()
    ]
    edges = [
        {
            "name": r.name,
            "from": r.from_dataset,
            "to": r.to_dataset,
            "from_columns": r.from_columns,
            "to_columns": r.to_columns,
            "cardinality": r.cardinality,
            "description": r.description,
        }
        for r in catalog.relationships.values()
    ]
    paths = [
        {"from": start, "to": end, "relationships": [r.name for r in path]}
        for (start, end), chains in catalog.path_cache.items()
        for path in chains
    ]
    metrics = [
        {
            "name": m.name,
            "type": m.metric_type,
            "expression": m.expression_raw,
            "description": m.description,
            "unit": m.unit,
            "additivity": m.additivity,
            "dependencies": m.direct_dependencies,
            "root_datasets": catalog.metric_root_datasets[m.name],
            "filters": [f.model_dump(mode="json") for f in m.filters],
            "guardrails": m.guardrails,
            "zero_division": m.zero_division,
        }
        for m in catalog.metrics.values()
    ]
    return {
        "model_name": catalog.model_name,
        "version": catalog.model_version,
        "version_hash": catalog.version_hash,
        "validation": {
            "status": "compatible" if strict_error else "passed",
            "strict_error": strict_error,
        },
        "acceptance": _acceptance(catalog, source),
        "datasets": datasets,
        "relationships": edges,
        "paths": paths,
        "metrics": metrics,
    }
