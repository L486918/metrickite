"""MetricKite (溯鸢) — Apache Ossie-compliant deterministic semantic engine for AI Agents."""

from metrickite.compiler.planner import QueryPlanner
from metrickite.compiler.query import (
    FilterClause,
    HavingClause,
    MetricQuery,
    OrderClause,
)
from metrickite.compiler.sql_builder import SqlBuilder
from metrickite.errors import (
    ExecutionError,
    SemanticEngineError,
    SemanticValidationError,
    StructuredQueryError,
)
from metrickite.modeling import (
    map_duckdb_to_ossie_type,
    profile_datasource,
    scaffold_ossie_model,
    scaffold_ossie_yaml,
    verify_relationship,
)
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor, QueryExecutor
from metrickite.runtime.session import SessionStore
from metrickite.semantic.catalog import CompiledSemanticCatalog
from metrickite.semantic.loader import load_catalog, load_catalog_from_yaml
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
    SUPPORTED_EXTENSION_KEYS,
    validate_ossie_schema,
)

__version__ = "0.3.0"

__all__ = [
    "__version__",
    "AnalysisEngine",
    "CompiledSemanticCatalog",
    "DuckDBExecutor",
    "ExecutionError",
    "FilterClause",
    "HavingClause",
    "METRICKITE_EXT_VERSION",
    "METRICKITE_VENDOR_NAME",
    "MetricQuery",
    "OSSIE_SPEC_VERSION",
    "OrderClause",
    "QueryExecutor",
    "QueryPlanner",
    "SUPPORTED_EXTENSION_KEYS",
    "SemanticEngineError",
    "SemanticValidationError",
    "SessionStore",
    "SqlBuilder",
    "StructuredQueryError",
    "load_catalog",
    "load_catalog_from_yaml",
    "map_duckdb_to_ossie_type",
    "profile_datasource",
    "scaffold_ossie_model",
    "scaffold_ossie_yaml",
    "validate_ossie_schema",
    "verify_relationship",
]
