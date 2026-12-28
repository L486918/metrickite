"""Phase 2 acceptance tests for Apache Ossie v0.3.0 YAML, static validator, and catalog."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
import yaml

from metrickite.errors import SemanticValidationError
from metrickite.semantic.loader import load_catalog, load_catalog_from_yaml


def test_load_commerce_warehouse_catalog(model_yaml_path: Path) -> None:
    catalog = load_catalog(model_yaml_path, strict_ossie=True)

    assert catalog.version_hash.startswith("sha256:")
    assert len(catalog.version_hash) == len("sha256:") + 16
    assert catalog.dialect == "duckdb"
    assert catalog.model_version == "0.3.0"
    assert catalog.ossie_spec_version == "0.3.0"
    assert catalog.metrickite_ext_version == "1.0"

    # Frozen immutability checks
    with pytest.raises(FrozenInstanceError):
        catalog.dialect = "trino"  # type: ignore[misc]
    with pytest.raises(TypeError):
        catalog.metrics["fake"] = None  # type: ignore[index, assignment]

    # Required 13 metrics present
    expected_metrics = {
        "gross_sales",
        "total_orders",
        "fulfilled_orders",
        "fulfillment_rate",
        "avg_order_value",
        "dispatch_cnt",
        "ontime_dispatch_cnt",
        "delay_incident_cnt",
        "downtime_min",
        "ontime_dispatch_rate",
        "incident_per_100_orders",
        "monthly_active_stores",
        "ads_monthly_fulfillment_rate",
    }
    assert expected_metrics.issubset(set(catalog.metrics.keys()))

    # Adjacency list & path cache
    assert [r.name for r in catalog.join_graph["dws_orders"]] == ["dws_orders_to_dim_store"]
    assert [r.name for r in catalog.join_graph["dws_shipments"]] == ["dws_shipments_to_dim_store"]
    assert len(catalog.path_cache[("dws_orders", "dim_store")]) == 1
    assert len(catalog.path_cache[("dws_shipments", "dim_store")]) == 1

    # Derived & cross-DWS metric expansion
    assert catalog.resolved_base_metrics["incident_per_100_orders"] == (
        "delay_incident_cnt",
        "total_orders",
    )
    assert catalog.metric_root_datasets["incident_per_100_orders"] == (
        "dws_shipments",
        "dws_orders",
    )
    assert "dim_store.region" in catalog.metric_reachable_dimensions["incident_per_100_orders"]
    assert "dim_store.channel" in catalog.metric_reachable_dimensions["fulfillment_rate"]
    assert catalog.metric_reachable_dimensions["ads_monthly_fulfillment_rate"] == (
        "ads_region_sales_1m.region",
    )

    # Keyword / synonym search
    hits = catalog.search_metrics("履约成功率")
    assert hits and hits[0].name == "fulfillment_rate"


def _base_yaml_dict(model_yaml_path: Path) -> dict:
    return yaml.safe_load(model_yaml_path.read_text(encoding="utf-8"))


def test_reject_cyclic_metric_dependency(model_yaml_path: Path) -> None:
    data = _base_yaml_dict(model_yaml_path)
    data["metrics"].extend(
        [
            {
                "name": "metric_a",
                "description": "Cycle A",
                "expression": {"sql": "metric_b + 1"},
                "nonportable_extensions": [
                    {
                        "vendor_name": "METRICKITE",
                        "data": {
                            "v": "1.0",
                            "metric_type": "derived",
                            "additivity": "non_additive",
                        },
                    }
                ],
            },
            {
                "name": "metric_b",
                "description": "Cycle B",
                "expression": {"sql": "metric_a * 2"},
                "nonportable_extensions": [
                    {
                        "vendor_name": "METRICKITE",
                        "data": {
                            "v": "1.0",
                            "metric_type": "derived",
                            "additivity": "non_additive",
                        },
                    }
                ],
            },
        ]
    )

    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)

    assert exc_info.value.code == "METRIC_DEPENDENCY_CYCLE"
    assert "metric_a" in exc_info.value.message
    assert "metric_b" in exc_info.value.message


def test_reject_relationship_not_covering_dim_pk(model_yaml_path: Path) -> None:
    data = _base_yaml_dict(model_yaml_path)
    for ds in data["datasets"]:
        if ds["name"] == "dim_store":
            ds["primary_key"] = ["store_id", "region"]
            break

    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)

    assert exc_info.value.code == "PRIMARY_KEY_COVERAGE_FAILED"
    assert "region" in exc_info.value.message


def test_reject_base_metric_referencing_other_table_column(model_yaml_path: Path) -> None:
    data = _base_yaml_dict(model_yaml_path)
    data["metrics"].append(
        {
            "name": "bad_cross_table_base",
            "description": "Illegally references dim_store column in base metric",
            "expression": {"sql": "SUM(dim_store.floor_area_sqm)"},
            "nonportable_extensions": [
                {
                    "vendor_name": "METRICKITE",
                    "data": {
                        "v": "1.0",
                        "metric_type": "base",
                        "root_dataset": "dws_orders",
                        "additivity": "additive",
                    },
                }
            ],
        }
    )

    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)

    assert exc_info.value.code == "BASE_METRIC_INVALID_COLUMN_REF"


def test_reject_fact_to_fact_and_one_to_many(model_yaml_path: Path) -> None:
    data = _base_yaml_dict(model_yaml_path)
    data["relationships"].append(
        {
            "name": "bad_fact_join",
            "from": "dws_orders",
            "to": "dws_shipments",
            "from_columns": ["dt", "store_id"],
            "to_columns": ["dt", "store_id"],
            "cardinality": "OneToOne",
        }
    )
    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)
    assert exc_info.value.code == "FACT_TO_FACT_JOIN_FORBIDDEN"

    data = _base_yaml_dict(model_yaml_path)
    data["relationships"][0]["cardinality"] = "OneToMany"
    with pytest.raises(SemanticValidationError) as exc_info:
        load_catalog_from_yaml(yaml.safe_dump(data, allow_unicode=True), strict_ossie=True)
    assert exc_info.value.code == "UNSAFE_RELATIONSHIP_CARDINALITY"
