"""Deterministic data profiling and Apache Ossie semantic model scaffolding."""

from metrickite.modeling.profiler import profile_datasource
from metrickite.modeling.scaffold import scaffold_ossie_model, scaffold_ossie_yaml
from metrickite.modeling.sources import (
    SUPPORTED_FILE_SUFFIXES,
    TableSpec,
    discover_sources,
    map_duckdb_to_ossie_type,
)
from metrickite.modeling.verification import verify_relationship

__all__ = [
    "SUPPORTED_FILE_SUFFIXES",
    "TableSpec",
    "discover_sources",
    "map_duckdb_to_ossie_type",
    "profile_datasource",
    "scaffold_ossie_model",
    "scaffold_ossie_yaml",
    "verify_relationship",
]
