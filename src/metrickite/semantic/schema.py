"""Apache Ossie v0.3.0 Pydantic schemas, METRICKITE extension payloads, and compatibility normalizer."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from metrickite.errors import SemanticValidationError
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    validate_ossie_schema,
)


CanonicalOssieDatatype = Literal[
    "String",
    "Integer",
    "Decimal",
    "Float",
    "Boolean",
    "Date",
    "Time",
    "DateTime",
    "DateTimeTz",
    "Opaque",
]

SqlColumnType = Literal["string", "integer", "number", "boolean", "date", "time", "timestamp"]

_DATATYPE_MAP: dict[str, tuple[CanonicalOssieDatatype, SqlColumnType]] = {
    "string": ("String", "string"),
    "varchar": ("String", "string"),
    "text": ("String", "string"),
    "char": ("String", "string"),
    "integer": ("Integer", "integer"),
    "int": ("Integer", "integer"),
    "bigint": ("Integer", "integer"),
    "smallint": ("Integer", "integer"),
    "tinyint": ("Integer", "integer"),
    "decimal": ("Decimal", "number"),
    "numeric": ("Decimal", "number"),
    "number": ("Decimal", "number"),
    "float": ("Float", "number"),
    "double": ("Float", "number"),
    "real": ("Float", "number"),
    "boolean": ("Boolean", "boolean"),
    "bool": ("Boolean", "boolean"),
    "date": ("Date", "date"),
    "time": ("Time", "time"),
    "datetime": ("DateTime", "timestamp"),
    "timestamp": ("DateTime", "timestamp"),
    "datetimetz": ("DateTimeTz", "timestamp"),
    "timestamptz": ("DateTimeTz", "timestamp"),
    "opaque": ("Opaque", "string"),
}

_CARDINALITY_MAP: dict[
    str, Literal["many_to_one", "one_to_one", "one_to_many", "many_to_many"]
] = {
    "manytoone": "many_to_one",
    "many_to_one": "many_to_one",
    "onetoone": "one_to_one",
    "one_to_one": "one_to_one",
    "onetomany": "one_to_many",
    "one_to_many": "one_to_many",
    "manytomany": "many_to_many",
    "many_to_many": "many_to_many",
}


@dataclass(frozen=True)
class AiContextInfo:
    """Normalized immutable representation of Ossie ai_context metadata."""

    instructions: str = ""
    synonyms: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


class AiContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str = ""
    synonyms: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)


def normalize_ai_context(val: str | AiContext | None) -> AiContextInfo:
    """Convert raw string or AiContext object into frozen AiContextInfo."""
    if val is None:
        return AiContextInfo()
    if isinstance(val, str):
        return AiContextInfo(instructions=val.strip())
    return AiContextInfo(
        instructions=val.instructions.strip(),
        synonyms=tuple(dict.fromkeys(s.strip() for s in val.synonyms if s.strip())),
        examples=tuple(dict.fromkeys(e.strip() for e in val.examples if e.strip())),
    )


def normalize_ossie_datatype(
    raw: str | None,
) -> tuple[CanonicalOssieDatatype, SqlColumnType]:
    """Normalize Apache Ossie and legacy SQL type labels to (OssieDatatype, sql_type)."""
    if raw is None:
        return "String", "string"
    key = raw.strip().lower()
    if key in _DATATYPE_MAP:
        return _DATATYPE_MAP[key]
    raise SemanticValidationError(
        code="INVALID_DATATYPE",
        message=f"Unsupported datatype '{raw}'.",
        expected=[
            "String",
            "Integer",
            "Decimal",
            "Float",
            "Boolean",
            "Date",
            "Time",
            "DateTime",
            "DateTimeTz",
            "Opaque",
        ],
        received=raw,
        repair_hint="Use one of the standard Apache Ossie datatype names.",
    )


def normalize_cardinality(
    raw: str | None,
) -> Literal["many_to_one", "one_to_one", "one_to_many", "many_to_many"]:
    """Normalize Ossie PascalCase or snake_case cardinality (defaults to many_to_one)."""
    if raw is None:
        return "many_to_one"
    key = raw.strip().lower()
    if key in _CARDINALITY_MAP:
        return _CARDINALITY_MAP[key]
    raise SemanticValidationError(
        code="INVALID_CARDINALITY",
        message=f"Unsupported relationship cardinality '{raw}'.",
        expected=["ManyToOne", "OneToOne", "OneToMany", "ManyToMany"],
        received=raw,
        repair_hint="Set cardinality to ManyToOne or OneToOne.",
    )


class DialectExpression(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dialect: str = Field(min_length=1)
    expression: str = Field(min_length=1)


class OssieExpression(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sql: str | None = None
    nonportable_dialects: list[DialectExpression] = Field(default_factory=list)
    dialects: list[DialectExpression] = Field(default_factory=list)

    @model_validator(mode="after")
    def _ensure_expression_present(self) -> "OssieExpression":
        has_sql = isinstance(self.sql, str) and bool(self.sql.strip())
        if not has_sql and not self.nonportable_dialects and not self.dialects:
            raise ValueError(
                "OssieExpression must define non-empty 'sql' or at least one dialect entry."
            )
        return self


class OssieDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_time: bool | None = None


class VendorExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_name: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)


class FieldDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    expression: str | OssieExpression | None = None
    datatype: str | None = None
    label: str = ""
    description: str = ""
    dimension: OssieDimension | None = None
    ai_context: str | AiContext | None = None
    nonportable_extensions: list[VendorExtension] = Field(default_factory=list)


class MetricDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    expression: str | OssieExpression
    datatype: str | None = None
    description: str = ""
    ai_context: str | AiContext | None = None
    nonportable_extensions: list[VendorExtension] = Field(default_factory=list)


class DatasetDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    source: str = Field(min_length=1)
    description: str = ""
    primary_key: list[str] = Field(default_factory=list)
    unique_keys: list[list[str]] = Field(default_factory=list)
    fields: list[FieldDef] = Field(default_factory=list)
    metrics: list[MetricDef] = Field(default_factory=list)
    ai_context: str | AiContext | None = None
    nonportable_extensions: list[VendorExtension] = Field(default_factory=list)


class RelationshipDef(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(min_length=1)
    from_dataset: str = Field(alias="from", min_length=1)
    to_dataset: str = Field(alias="to", min_length=1)
    from_columns: list[str] = Field(min_length=1)
    to_columns: list[str] = Field(min_length=1)
    cardinality: str | None = None
    description: str = ""
    ai_context: str | AiContext | None = None
    nonportable_extensions: list[VendorExtension] = Field(default_factory=list)


class SemanticModelSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str | float | int
    name: str = Field(min_length=1)
    description: str = ""
    ai_context: str | AiContext | None = None
    datasets: list[DatasetDef] = Field(min_length=1)
    relationships: list[RelationshipDef] = Field(default_factory=list)
    metrics: list[MetricDef] = Field(default_factory=list)
    nonportable_extensions: list[VendorExtension] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# METRICKITE extension payload models inside nonportable_extensions[].data
# ---------------------------------------------------------------------------


class TimePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["required", "optional", "none"] | None = None
    max_range_days: int | None = Field(default=365, ge=1)


class RatioComponents(BaseModel):
    model_config = ConfigDict(extra="forbid")

    numerator: str = Field(min_length=1)
    denominator: str = Field(min_length=1)
    scale: float = 1.0


class MetricFilterDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    op: Literal["=", "!=", "in", ">", ">=", "<", "<="]
    value: Any


class ModelMkExtension(BaseModel):
    model_config = ConfigDict(extra="allow")

    v: str = METRICKITE_EXT_VERSION
    requires: list[str] = Field(default_factory=list)
    dialect: str = "duckdb"
    owner: str = ""
    playbook: list[str] = Field(default_factory=list)


class DatasetMkExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: str = METRICKITE_EXT_VERSION
    requires: list[str] = Field(default_factory=list)
    kind: Literal["fact", "dim"] | None = None
    layer: str | None = None
    domain: str = ""
    tags: list[str] = Field(default_factory=list)
    default_time: str | None = None
    time_column_type: Literal["date", "timestamp", "string"] | None = None
    partition_key: str | None = None
    partition_format: str | None = None
    min_grain: str | None = None
    allowed_grains: list[str] = Field(default_factory=list)
    time_policy: TimePolicy = Field(default_factory=TimePolicy)


class FieldMkExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: str = METRICKITE_EXT_VERSION
    requires: list[str] = Field(default_factory=list)
    is_dimension: bool | None = None
    synonyms: list[str] = Field(default_factory=list)


class RelationshipMkExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: str = METRICKITE_EXT_VERSION
    requires: list[str] = Field(default_factory=list)
    cardinality: str | None = None


class MetricMkExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: str = METRICKITE_EXT_VERSION
    requires: list[str] = Field(default_factory=list)
    metric_type: Literal["base", "derived"] | None = None
    root_dataset: str | None = None
    additivity: Literal["additive", "semi_additive", "non_additive"] | None = None
    unit: str = ""
    zero_division: Literal["null", "error"] = "null"
    ratio_components: RatioComponents | None = None
    filters: list[MetricFilterDef] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    synonyms: list[str] = Field(default_factory=list)
    guardrails: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Multi-version & legacy input normalization
# ---------------------------------------------------------------------------


def unwrap_semantic_model_envelope(doc: dict[str, Any]) -> dict[str, Any]:
    """Unwrap legacy Ossie v0.1/v0.2 `semantic_model` wrapper into a flat v0.3 dict."""
    if "semantic_model" not in doc:
        return doc

    wrapper = doc.pop("semantic_model")
    if isinstance(wrapper, list):
        if len(wrapper) != 1:
            raise SemanticValidationError(
                code="MULTIPLE_SEMANTIC_MODELS_UNSUPPORTED",
                message=(
                    f"Document contains {len(wrapper)} entries under 'semantic_model'; "
                    "exactly 1 semantic model per document is supported."
                ),
                expected=1,
                received=len(wrapper),
                repair_hint="Split multiple semantic models into separate files or flatten to Ossie v0.3.0 root.",
            )
        inner = wrapper[0]
    elif isinstance(wrapper, dict):
        inner = wrapper
    else:
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message="'semantic_model' must be an object or a single-element list.",
            received=type(wrapper).__name__,
            repair_hint="Use Ossie v0.3.0 top-level model fields or provide a single semantic_model object.",
        )

    if not isinstance(inner, dict):
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message="'semantic_model' entry must be a mapping/object.",
            received=type(inner).__name__,
            repair_hint="Ensure semantic_model contains a mapping with name and datasets.",
        )

    merged: dict[str, Any] = dict(doc)
    for key, val in inner.items():
        if key in ("nonportable_extensions", "custom_extensions") and key in merged:
            outer_v = merged[key]
            if isinstance(outer_v, list) and isinstance(val, list):
                merged[key] = [*outer_v, *val]
            elif isinstance(outer_v, dict) and isinstance(val, dict):
                merged[key] = {**outer_v, **val}
            else:
                merged[key] = val
        else:
            merged[key] = val
    return merged


def normalize_node_extensions(node: dict[str, Any], label: str) -> None:
    """Convert legacy `custom_extensions` (dict or v0.2 list) into `nonportable_extensions`."""
    if "custom_extensions" not in node:
        return
    custom_ext = node.pop("custom_extensions")
    if custom_ext is None:
        return

    existing_raw = node.get("nonportable_extensions")
    existing: list[Any]
    if existing_raw is None:
        existing = []
    elif isinstance(existing_raw, list):
        existing = list(existing_raw)
    else:
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message=f"'nonportable_extensions' on {label} must be a list.",
            received=type(existing_raw).__name__,
            repair_hint="Provide nonportable_extensions as a list of {vendor_name, data} entries.",
        )

    if isinstance(custom_ext, list):
        existing.extend(custom_ext)
    elif isinstance(custom_ext, dict):
        has_mk = any(
            isinstance(e, dict)
            and str(e.get("vendor_name", "")).strip().upper() == METRICKITE_VENDOR_NAME
            for e in existing
        )
        if has_mk:
            raise SemanticValidationError(
                code="DUPLICATE_VENDOR_EXTENSION",
                message=(
                    f"Both 'custom_extensions' and '{METRICKITE_VENDOR_NAME}' in "
                    f"'nonportable_extensions' found on {label}."
                ),
                repair_hint=f"Keep all extension fields under a single '{METRICKITE_VENDOR_NAME}' entry.",
            )
        payload = dict(custom_ext)
        payload.setdefault("v", METRICKITE_EXT_VERSION)
        existing.append({"vendor_name": METRICKITE_VENDOR_NAME, "data": payload})
    else:
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message=f"'custom_extensions' on {label} must be a dict or list.",
            received=type(custom_ext).__name__,
            repair_hint="Use nonportable_extensions: [{vendor_name: METRICKITE, data: {...}}].",
        )

    node["nonportable_extensions"] = existing


def _normalize_metric_node(node: Any, label: str) -> None:
    if not isinstance(node, dict):
        return
    normalize_node_extensions(node, label)
    if "datatype" not in node and "data_type" in node:
        node["datatype"] = node.pop("data_type")


def _normalize_field_node(node: Any, label: str) -> None:
    if not isinstance(node, dict):
        return
    normalize_node_extensions(node, label)
    if "datatype" not in node and "data_type" in node:
        node["datatype"] = node.pop("data_type")


def normalize_input_document(
    raw_data: Any, *, strict_ossie: bool = False
) -> dict[str, Any]:
    """Validate strict Ossie schema or normalize legacy Ossie v0.2 / compact inputs."""
    if strict_ossie:
        validate_ossie_schema(raw_data)
        return copy.deepcopy(raw_data)

    if not isinstance(raw_data, dict):
        raise SemanticValidationError(
            code="INVALID_YAML_ROOT",
            message="Semantic model YAML root must be a mapping/object.",
            expected="dict",
            received=type(raw_data).__name__,
            repair_hint="Ensure the top-level YAML document defines version, name, datasets, and metrics.",
        )

    doc = copy.deepcopy(raw_data)
    doc = unwrap_semantic_model_envelope(doc)
    normalize_node_extensions(doc, "model")

    datasets = doc.get("datasets")
    if isinstance(datasets, list):
        for d_idx, ds in enumerate(datasets):
            if not isinstance(ds, dict):
                continue
            ds_label = f"dataset '{ds.get('name', d_idx)}'"
            normalize_node_extensions(ds, ds_label)
            if isinstance(ds.get("fields"), list):
                for f_idx, fld in enumerate(ds["fields"]):
                    f_label = f"field '{ds.get('name', d_idx)}.{fld.get('name', f_idx) if isinstance(fld, dict) else f_idx}'"
                    _normalize_field_node(fld, f_label)
            if isinstance(ds.get("metrics"), list):
                for m_idx, met in enumerate(ds["metrics"]):
                    m_label = f"metric '{met.get('name', m_idx) if isinstance(met, dict) else m_idx}'"
                    _normalize_metric_node(met, m_label)

    relationships = doc.get("relationships")
    if isinstance(relationships, list):
        for r_idx, rel in enumerate(relationships):
            if isinstance(rel, dict):
                normalize_node_extensions(rel, f"relationship '{rel.get('name', r_idx)}'")

    metrics = doc.get("metrics")
    if isinstance(metrics, list):
        for m_idx, met in enumerate(metrics):
            m_label = f"metric '{met.get('name', m_idx) if isinstance(met, dict) else m_idx}'"
            _normalize_metric_node(met, m_label)

    return doc
