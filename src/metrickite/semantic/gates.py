"""Static validation gates (Gate 1-5) and snowflake join path cache builder."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from metrickite.errors import SemanticValidationError, suggest_candidates
from metrickite.semantic.catalog import CompiledDataset, CompiledRelationship
from metrickite.semantic.ossie_validator import extract_metrickite_extension
from metrickite.semantic.schema import (
    DatasetDef,
    DatasetMkExtension,
    FieldMkExtension,
    MetricDef,
    MetricMkExtension,
    ModelMkExtension,
    OssieExpression,
    RelationshipDef,
    RelationshipMkExtension,
    SemanticModelSchema,
    VendorExtension,
    normalize_cardinality,
    normalize_input_document,
)
from metrickite.semantic.time_grain import parse_time_grain


_MAX_SNOWFLAKE_HOPS = 6


@dataclass(frozen=True)
class PreparedMetricEntry:
    """Intermediate pre-parsed metric entry passed across validation gates."""

    definition: MetricDef
    ext: MetricMkExtension
    foreign_extensions: tuple[VendorExtension, ...]
    declared_ext_version: str | None
    required_capabilities: tuple[str, ...]
    scoped_dataset: str | None
    expression_sql: str
    ast: exp.Expression
    metric_type: Literal["base", "derived"]
    root_dataset: str | None


def resolve_ossie_expression(
    expr: str | OssieExpression, target_dialect: str, owner_label: str
) -> str:
    """Resolve an Ossie string or expression object to a SQL string for target_dialect."""
    if isinstance(expr, str):
        return expr

    if isinstance(expr.sql, str) and expr.sql.strip():
        return expr.sql

    dialect_entries = [*expr.nonportable_dialects, *expr.dialects]
    preferred = [
        target_dialect.strip().lower(),
        "ossie_sql_2026",
        "ansi_sql",
        "sql",
    ]
    for candidate in preferred:
        for entry in dialect_entries:
            if entry.dialect.strip().lower() == candidate:
                return entry.expression

    raise SemanticValidationError(
        code="EXPRESSION_DIALECT_UNSUPPORTED",
        message=(
            f"Expression on {owner_label} provides no compatible dialect for '{target_dialect}'."
        ),
        expected=[target_dialect, "OSSIE_SQL_2026", "ANSI_SQL"],
        received=[d.dialect for d in dialect_entries],
        repair_hint=(
            f"Add portable 'sql' (OSSIE_SQL_2026) or a '{target_dialect}' / 'ANSI_SQL' entry "
            f"in nonportable_dialects on {owner_label}."
        ),
    )


def ensure_unique(names: list[str], kind: str) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise SemanticValidationError(
                code="DUPLICATE_DEFINITION",
                message=f"Duplicate {kind} name '{name}'.",
                received=name,
                repair_hint=f"Rename or deduplicate {kind} '{name}'.",
            )
        seen.add(name)


def gate_1_schema_and_uniqueness(
    raw_data: Any, *, strict_ossie: bool
) -> tuple[
    SemanticModelSchema,
    ModelMkExtension,
    tuple[VendorExtension, ...],
    dict[str, tuple[DatasetMkExtension, tuple[VendorExtension, ...]]],
    dict[tuple[str, str], tuple[FieldMkExtension, tuple[VendorExtension, ...]]],
    dict[str, tuple[RelationshipMkExtension, tuple[VendorExtension, ...]]],
    list[
        tuple[
            MetricDef,
            MetricMkExtension,
            tuple[VendorExtension, ...],
            str | None,
            tuple[str, ...],
            str | None,
        ]
    ],
]:
    doc = normalize_input_document(raw_data, strict_ossie=strict_ossie)

    try:
        model = SemanticModelSchema.model_validate(doc)
    except ValidationError as exc:
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message=f"Apache Ossie YAML schema validation failed: {exc}",
            repair_hint="Check required fields, allowed enum values, and nonportable_extensions schema.",
            details={"errors": exc.errors()},
        ) from exc

    ensure_unique([d.name for d in model.datasets], "dataset")
    for ds in model.datasets:
        ensure_unique([f.name for f in ds.fields], f"field in dataset '{ds.name}'")
    ensure_unique([r.name for r in model.relationships], "relationship")

    combined_metrics: list[tuple[MetricDef, str | None]] = [
        (m, ds.name) for ds in model.datasets for m in ds.metrics
    ] + [(m, None) for m in model.metrics]
    if not combined_metrics:
        raise SemanticValidationError(
            code="EMPTY_METRICS",
            message="Semantic model must define at least one metric (at root or inside datasets).",
            repair_hint="Add at least one metric under 'metrics' or 'datasets[].metrics'.",
        )
    ensure_unique([m.name for m, _ in combined_metrics], "metric")

    model_ext, model_foreign_exts, _, _ = extract_metrickite_extension(
        model.nonportable_extensions, ModelMkExtension, "model"
    )

    ds_exts: dict[str, tuple[DatasetMkExtension, tuple[VendorExtension, ...]]] = {}
    field_exts: dict[tuple[str, str], tuple[FieldMkExtension, tuple[VendorExtension, ...]]] = {}
    for ds in model.datasets:
        d_ext, d_foreign, _, _ = extract_metrickite_extension(
            ds.nonportable_extensions, DatasetMkExtension, f"dataset '{ds.name}'"
        )
        ds_exts[ds.name] = (d_ext, d_foreign)
        for f in ds.fields:
            f_ext, f_foreign, _, _ = extract_metrickite_extension(
                f.nonportable_extensions, FieldMkExtension, f"field '{ds.name}.{f.name}'"
            )
            field_exts[(ds.name, f.name)] = (f_ext, f_foreign)

    rel_exts: dict[str, tuple[RelationshipMkExtension, tuple[VendorExtension, ...]]] = {}
    for rel in model.relationships:
        r_ext, r_foreign, _, _ = extract_metrickite_extension(
            rel.nonportable_extensions,
            RelationshipMkExtension,
            f"relationship '{rel.name}'",
        )
        rel_exts[rel.name] = (r_ext, r_foreign)

    metric_entries: list[
        tuple[
            MetricDef,
            MetricMkExtension,
            tuple[VendorExtension, ...],
            str | None,
            tuple[str, ...],
            str | None,
        ]
    ] = []
    for m, scoped_ds in combined_metrics:
        m_ext, m_foreign, declared_v, req_caps = extract_metrickite_extension(
            m.nonportable_extensions, MetricMkExtension, f"metric '{m.name}'"
        )
        metric_entries.append((m, m_ext, m_foreign, declared_v, req_caps, scoped_ds))

    return (
        model,
        model_ext,
        model_foreign_exts,
        ds_exts,
        field_exts,
        rel_exts,
        metric_entries,
    )


def gate_2_referential_integrity(
    *,
    model: SemanticModelSchema,
    ds_exts: dict[str, tuple[DatasetMkExtension, tuple[VendorExtension, ...]]],
    dataset_map: dict[str, DatasetDef],
    dataset_kinds: dict[str, Literal["fact", "dim"]],
    dataset_default_time: dict[str, str | None],
    dataset_time_modes: dict[str, Literal["required", "optional", "none"]],
    dataset_min_grains: dict[str, str | None],
    dataset_fields_map: dict[str, dict[str, Any]],
    prepared_metrics: list[PreparedMetricEntry],
    metric_map: dict[str, PreparedMetricEntry],
) -> None:
    for ds in model.datasets:
        ds_fields = dataset_fields_map[ds.name]
        ext = ds_exts[ds.name][0]
        eff_default_time = dataset_default_time[ds.name]
        eff_min_grain = dataset_min_grains[ds.name]

        for pk_col in ds.primary_key:
            if pk_col not in ds_fields:
                raise SemanticValidationError(
                    code="UNKNOWN_PRIMARY_KEY_FIELD",
                    message=f"Dataset '{ds.name}' primary_key column '{pk_col}' not found in fields.",
                    expected=list(ds_fields.keys()),
                    received=pk_col,
                    candidates=suggest_candidates(pk_col, ds_fields.keys()),
                    repair_hint=f"Add '{pk_col}' to '{ds.name}.fields' or fix primary_key.",
                )
        for uk in ds.unique_keys:
            for uk_col in uk:
                if uk_col not in ds_fields:
                    raise SemanticValidationError(
                        code="UNKNOWN_PRIMARY_KEY_FIELD",
                        message=f"Dataset '{ds.name}' unique_keys column '{uk_col}' not found in fields.",
                        expected=list(ds_fields.keys()),
                        received=uk_col,
                        candidates=suggest_candidates(uk_col, ds_fields.keys()),
                        repair_hint=f"Add '{uk_col}' to '{ds.name}.fields' or fix unique_keys.",
                    )

        if eff_default_time and eff_default_time not in ds_fields:
            raise SemanticValidationError(
                code="UNKNOWN_TIME_FIELD",
                message=f"Dataset '{ds.name}' default_time '{eff_default_time}' not found in fields.",
                expected=list(ds_fields.keys()),
                received=eff_default_time,
                repair_hint=f"Fix default_time on '{ds.name}'.",
            )
        if ext.partition_key and ext.partition_key not in ds_fields:
            raise SemanticValidationError(
                code="UNKNOWN_PARTITION_KEY",
                message=f"Dataset '{ds.name}' partition_key '{ext.partition_key}' not found in fields.",
                expected=list(ds_fields.keys()),
                received=ext.partition_key,
                repair_hint=f"Fix partition_key on '{ds.name}'.",
            )

        if eff_min_grain is not None:
            try:
                parsed_min = parse_time_grain(eff_min_grain)
            except ValueError as exc:
                raise SemanticValidationError(
                    code="INVALID_GRAIN_DEFINITION",
                    message=f"Dataset '{ds.name}' has invalid min_grain '{eff_min_grain}': {exc}",
                    received=eff_min_grain,
                    repair_hint="Use a calendar unit ('second'..'year') or ISO-8601 duration (e.g. 'PT15M').",
                ) from exc
            if parsed_min.kind == "total":
                raise SemanticValidationError(
                    code="INVALID_GRAIN_DEFINITION",
                    message=f"Dataset '{ds.name}' min_grain cannot be 'total'.",
                    received=eff_min_grain,
                    repair_hint="Set min_grain to a concrete grain such as 'day', 'hour', or 'PT15M'.",
                )

        for g in ext.allowed_grains:
            try:
                parsed_g = parse_time_grain(g)
            except ValueError as exc:
                raise SemanticValidationError(
                    code="INVALID_GRAIN_DEFINITION",
                    message=f"Dataset '{ds.name}' has invalid allowed_grain '{g}': {exc}",
                    received=g,
                    repair_hint="Use calendar units ('second'..'year') or ISO-8601 durations (e.g. 'PT15M').",
                ) from exc
            if parsed_g.kind == "total":
                raise SemanticValidationError(
                    code="INVALID_GRAIN_DEFINITION",
                    message=f"Dataset '{ds.name}' allowed_grains must not contain 'total'.",
                    received=g,
                    repair_hint="Remove 'total' from allowed_grains; 'total' is handled automatically.",
                )

        if dataset_kinds[ds.name] == "fact":
            t_mode = dataset_time_modes[ds.name]
            if t_mode != "none":
                if not eff_default_time:
                    raise SemanticValidationError(
                        code="MISSING_DEFAULT_TIME",
                        message=f"Fact dataset '{ds.name}' (time_policy={t_mode}) must define default_time or a temporal dimension.",
                        repair_hint="Set METRICKITE default_time or mark a field with dimension: {is_time: true}.",
                    )
                if not ext.allowed_grains and not eff_min_grain:
                    raise SemanticValidationError(
                        code="MISSING_ALLOWED_GRAINS",
                        message=f"Fact dataset '{ds.name}' must define min_grain or allowed_grains.",
                        repair_hint="Set METRICKITE extension min_grain (e.g. 'day') or allowed_grains.",
                    )

    for rel in model.relationships:
        if rel.from_dataset not in dataset_map:
            raise SemanticValidationError(
                code="UNKNOWN_RELATIONSHIP_DATASET",
                message=f"Relationship '{rel.name}' references unknown 'from' dataset '{rel.from_dataset}'.",
                candidates=suggest_candidates(rel.from_dataset, dataset_map.keys()),
                repair_hint="Update 'from' to a defined dataset name.",
            )
        if rel.to_dataset not in dataset_map:
            raise SemanticValidationError(
                code="UNKNOWN_RELATIONSHIP_DATASET",
                message=f"Relationship '{rel.name}' references unknown 'to' dataset '{rel.to_dataset}'.",
                candidates=suggest_candidates(rel.to_dataset, dataset_map.keys()),
                repair_hint="Update 'to' to a defined dim dataset name.",
            )
        from_fields = dataset_fields_map[rel.from_dataset]
        to_fields = dataset_fields_map[rel.to_dataset]
        for col in rel.from_columns:
            if col not in from_fields:
                raise SemanticValidationError(
                    code="UNKNOWN_RELATIONSHIP_COLUMN",
                    message=f"Relationship '{rel.name}' from_column '{col}' does not exist in '{rel.from_dataset}'.",
                    candidates=suggest_candidates(col, from_fields.keys()),
                    repair_hint=f"Fix from_columns in relationship '{rel.name}'.",
                )
        for col in rel.to_columns:
            if col not in to_fields:
                raise SemanticValidationError(
                    code="UNKNOWN_RELATIONSHIP_COLUMN",
                    message=f"Relationship '{rel.name}' to_column '{col}' does not exist in '{rel.to_dataset}'.",
                    candidates=suggest_candidates(col, to_fields.keys()),
                    repair_hint=f"Fix to_columns in relationship '{rel.name}'.",
                )

    for pm in prepared_metrics:
        m_name = pm.definition.name
        if pm.metric_type == "base":
            assert pm.root_dataset is not None
            if pm.root_dataset not in dataset_map:
                raise SemanticValidationError(
                    code="UNKNOWN_ROOT_DATASET",
                    message=f"Base metric '{m_name}' references unknown root_dataset '{pm.root_dataset}'.",
                    candidates=suggest_candidates(pm.root_dataset, dataset_map.keys()),
                    repair_hint="Point root_dataset to a defined fact dataset.",
                )
            root_kind = dataset_kinds[pm.root_dataset]
            if root_kind != "fact":
                raise SemanticValidationError(
                    code="INVALID_ROOT_DATASET_LAYER",
                    message=(
                        f"Base metric '{m_name}' root_dataset '{pm.root_dataset}' has kind '{root_kind}'; "
                        "only fact datasets are allowed."
                    ),
                    expected="fact",
                    received=root_kind,
                    repair_hint="Metrics must be rooted on a fact dataset, not a dimension table.",
                )
        if pm.ext.ratio_components is not None:
            for role, ref_name in (
                ("numerator", pm.ext.ratio_components.numerator),
                ("denominator", pm.ext.ratio_components.denominator),
            ):
                if ref_name not in metric_map:
                    raise SemanticValidationError(
                        code="UNKNOWN_RATIO_COMPONENT",
                        message=f"Metric '{m_name}' ratio_components.{role} references unknown metric '{ref_name}'.",
                        candidates=suggest_candidates(ref_name, metric_map.keys()),
                        repair_hint=f"Reference an existing base or derived metric for ratio_components.{role}.",
                    )


def gate_3_star_and_snowflake_constraints(
    relationships: list[RelationshipDef],
    rel_exts: dict[str, tuple[RelationshipMkExtension, tuple[VendorExtension, ...]]],
    dataset_map: dict[str, DatasetDef],
    dataset_kinds: dict[str, Literal["fact", "dim"]],
) -> dict[str, Literal["many_to_one", "one_to_one"]]:
    dim_names = {name for name, k in dataset_kinds.items() if k == "dim"}
    dim_in_degree: dict[str, int] = {name: 0 for name in dim_names}
    dim_adj: dict[str, list[str]] = {name: [] for name in dim_names}
    resolved_cardinalities: dict[str, Literal["many_to_one", "one_to_one"]] = {}

    for rel in relationships:
        from_ds = dataset_map[rel.from_dataset]
        to_ds = dataset_map[rel.to_dataset]
        from_kind = dataset_kinds[rel.from_dataset]
        to_kind = dataset_kinds[rel.to_dataset]
        rel_ext = rel_exts[rel.name][0]

        if from_kind not in ("fact", "dim"):
            raise SemanticValidationError(
                code="INVALID_RELATIONSHIP_SOURCE",
                message=f"Relationship '{rel.name}' source '{rel.from_dataset}' has invalid kind '{from_kind}'.",
                expected=["fact", "dim"],
                received=from_kind,
                repair_hint="Ensure relationships originate from fact or dimension datasets.",
            )
        if to_kind != "dim":
            raise SemanticValidationError(
                code="FACT_TO_FACT_JOIN_FORBIDDEN",
                message=(
                    f"Relationship '{rel.name}' target '{rel.to_dataset}' has kind '{to_kind}'; "
                    "joining to fact tables is forbidden to prevent fanout."
                ),
                expected="dim",
                received=to_kind,
                repair_hint="Remove joins targeting fact tables; combine cross-fact metrics via derived metric expressions instead.",
            )

        if rel.cardinality is not None and rel_ext.cardinality is not None:
            c_std = normalize_cardinality(rel.cardinality)
            c_ext = normalize_cardinality(rel_ext.cardinality)
            if c_std != c_ext:
                raise SemanticValidationError(
                    code="CONFLICTING_RELATIONSHIP_CARDINALITY",
                    message=(
                        f"Relationship '{rel.name}' cardinality '{rel.cardinality}' conflicts with "
                        f"METRICKITE extension cardinality '{rel_ext.cardinality}'."
                    ),
                    expected=c_std,
                    received=c_ext,
                    repair_hint="Keep relationship.cardinality consistent or omit the redundant extension cardinality.",
                )

        raw_card = rel.cardinality if rel.cardinality is not None else rel_ext.cardinality
        eff_card = normalize_cardinality(raw_card)
        if eff_card not in ("many_to_one", "one_to_one"):
            raise SemanticValidationError(
                code="UNSAFE_RELATIONSHIP_CARDINALITY",
                message=f"Relationship '{rel.name}' has cardinality '{raw_card}', which can cause fanout.",
                expected=["ManyToOne", "OneToOne"],
                received=raw_card,
                repair_hint="Only ManyToOne or OneToOne relationships to dimension tables are allowed.",
            )
        resolved_cardinalities[rel.name] = eff_card

        if len(rel.from_columns) != len(rel.to_columns):
            raise SemanticValidationError(
                code="RELATIONSHIP_KEY_MISMATCH",
                message=f"Relationship '{rel.name}' from_columns and to_columns lengths differ ({len(rel.from_columns)} vs {len(rel.to_columns)}).",
                repair_hint="Match the column count between from_columns and to_columns.",
            )

        candidate_keys: list[list[str]] = []
        if to_ds.primary_key:
            candidate_keys.append(to_ds.primary_key)
        candidate_keys.extend(to_ds.unique_keys)

        if not candidate_keys:
            raise SemanticValidationError(
                code="DIM_MISSING_PRIMARY_KEY",
                message=f"Target dimension dataset '{to_ds.name}' has no primary_key or unique_keys declared for relationship '{rel.name}'.",
                repair_hint=f"Declare primary_key (or unique_keys) on dimension dataset '{to_ds.name}'.",
            )

        to_col_set = set(rel.to_columns)
        if not any(set(k).issubset(to_col_set) for k in candidate_keys):
            expected_key = to_ds.primary_key or candidate_keys[0]
            missing = sorted(set(expected_key) - to_col_set)
            raise SemanticValidationError(
                code="PRIMARY_KEY_COVERAGE_FAILED",
                message=(
                    f"Relationship '{rel.name}' to_columns {rel.to_columns} do not cover "
                    f"target dimension '{to_ds.name}' primary_key/unique_keys {expected_key} (missing: {missing})."
                ),
                expected=expected_key,
                received=rel.to_columns,
                repair_hint=f"Ensure relationship '{rel.name}'.to_columns covers all primary_key/unique_key columns of '{to_ds.name}' to prevent join fanout.",
            )

        if from_kind == "dim" and to_kind == "dim":
            if rel.from_dataset == rel.to_dataset:
                raise SemanticValidationError(
                    code="DIMENSION_RELATIONSHIP_CYCLE",
                    message=f"Dimension relationship '{rel.name}' forms a self-loop on '{rel.from_dataset}'.",
                    received=rel.from_dataset,
                    repair_hint="Dimension snowflake relationships must form an acyclic DAG.",
                )
            dim_adj[from_ds.name].append(to_ds.name)
            dim_in_degree[to_ds.name] += 1

    # Kahn topological sort on dim -> dim subgraph
    queue: deque[str] = deque(d for d, deg in dim_in_degree.items() if deg == 0)
    visited_dims = 0
    while queue:
        cur = queue.popleft()
        visited_dims += 1
        for nxt in dim_adj[cur]:
            dim_in_degree[nxt] -= 1
            if dim_in_degree[nxt] == 0:
                queue.append(nxt)

    if visited_dims != len(dim_names):
        cyclic = sorted(d for d, deg in dim_in_degree.items() if deg > 0)
        raise SemanticValidationError(
            code="DIMENSION_RELATIONSHIP_CYCLE",
            message=f"Cyclic dimension snowflake relationship detected involving: {cyclic}.",
            received=cyclic,
            repair_hint="Break circular references among dimension tables so dim -> dim relationships form a DAG.",
        )

    return resolved_cardinalities


def gate_4_parse_expressions(
    prepared_metrics: list[PreparedMetricEntry],
    dataset_map: dict[str, DatasetDef],
    dataset_fields_map: dict[str, dict[str, Any]],
    metric_map: dict[str, PreparedMetricEntry],
    dialect: str,
) -> tuple[
    dict[tuple[str, str], tuple[str, exp.Expression]],
    dict[str, tuple[exp.Expression, tuple[str, ...]]],
]:
    parsed_fields: dict[tuple[str, str], tuple[str, exp.Expression]] = {}
    for ds in dataset_map.values():
        for f in ds.fields:
            raw_expr = (
                resolve_ossie_expression(f.expression, dialect, f"field '{ds.name}.{f.name}'")
                if f.expression is not None
                else f.name
            )
            try:
                f_ast = sqlglot.parse_one(raw_expr, read=dialect)
            except ParseError as exc:
                raise SemanticValidationError(
                    code="INVALID_FIELD_EXPRESSION",
                    message=f"Failed to parse field expression '{ds.name}.{f.name}': {exc}",
                    received=raw_expr,
                    repair_hint="Provide a valid SQL expression for the field.",
                ) from exc
            parsed_fields[(ds.name, f.name)] = (raw_expr, f_ast)

    parsed_metrics: dict[str, tuple[exp.Expression, tuple[str, ...]]] = {}
    for pm in prepared_metrics:
        m = pm.definition
        ast = pm.ast

        if pm.metric_type == "base":
            root_ds = pm.root_dataset
            assert root_ds is not None
            root_fields = dataset_fields_map[root_ds]
            aggs = list(ast.find_all(exp.AggFunc))
            if not aggs:
                raise SemanticValidationError(
                    code="BASE_METRIC_MISSING_AGGREGATION",
                    message=f"Base metric '{m.name}' expression '{pm.expression_sql}' must contain an aggregate function (e.g. SUM, COUNT, MAX).",
                    received=pm.expression_sql,
                    repair_hint="Wrap column references in an aggregate function such as SUM(col).",
                )
            for col in ast.find_all(exp.Column, bfs=False):
                if col.table and col.table != root_ds:
                    raise SemanticValidationError(
                        code="BASE_METRIC_INVALID_COLUMN_REF",
                        message=(
                            f"Base metric '{m.name}' rooted at '{root_ds}' references column "
                            f"from another table '{col.table}.{col.name}'."
                        ),
                        expected=f"Columns of '{root_ds}': {list(root_fields.keys())}",
                        received=f"{col.table}.{col.name}",
                        repair_hint=f"Base metric '{m.name}' may only reference columns in its own root_dataset '{root_ds}'.",
                    )
                if col.name not in root_fields:
                    raise SemanticValidationError(
                        code="BASE_METRIC_INVALID_COLUMN_REF",
                        message=(
                            f"Base metric '{m.name}' references unknown column '{col.name}' "
                            f"not present in root_dataset '{root_ds}'."
                        ),
                        expected=list(root_fields.keys()),
                        received=col.name,
                        candidates=suggest_candidates(col.name, root_fields.keys()),
                        repair_hint=f"Use a valid column from '{root_ds}' in metric '{m.name}'.",
                    )

            for flt in pm.ext.filters:
                col_name = flt.field.split(".", 1)[1] if "." in flt.field else flt.field
                if "." in flt.field and flt.field.split(".", 1)[0] != root_ds:
                    raise SemanticValidationError(
                        code="UNKNOWN_METRIC_FILTER_FIELD",
                        message=(
                            f"Metric '{m.name}' filter field '{flt.field}' must belong to "
                            f"its own root_dataset '{root_ds}'."
                        ),
                        expected=list(root_fields.keys()),
                        received=flt.field,
                        repair_hint=f"Use a field from '{root_ds}' in metric-level filters.",
                    )
                if col_name not in root_fields:
                    raise SemanticValidationError(
                        code="UNKNOWN_METRIC_FILTER_FIELD",
                        message=f"Metric '{m.name}' filter references unknown column '{flt.field}' in '{root_ds}'.",
                        expected=list(root_fields.keys()),
                        received=flt.field,
                        candidates=suggest_candidates(col_name, root_fields.keys()),
                        repair_hint=f"Use a valid column from '{root_ds}' in metric-level filters.",
                    )
                if flt.op == "in" and (not isinstance(flt.value, list) or len(flt.value) == 0):
                    raise SemanticValidationError(
                        code="INVALID_METRIC_FILTER_VALUE",
                        message=f"Metric '{m.name}' filter '{flt.field} in ...' requires a non-empty list.",
                        received=flt.value,
                        repair_hint="Provide a non-empty list for 'in' metric filters.",
                    )
                if flt.op != "in" and isinstance(flt.value, (list, dict)):
                    raise SemanticValidationError(
                        code="INVALID_METRIC_FILTER_VALUE",
                        message=f"Metric '{m.name}' filter '{flt.field} {flt.op}' expects a scalar value.",
                        received=flt.value,
                        repair_hint="Use 'in' for lists or provide a scalar value.",
                    )
                if flt.value is None and flt.op in (">", ">=", "<", "<="):
                    raise SemanticValidationError(
                        code="INVALID_METRIC_FILTER_VALUE",
                        message=f"Metric '{m.name}' comparison filter '{flt.op}' cannot take null.",
                        received=None,
                        repair_hint="Provide a non-null scalar comparison value.",
                    )

            parsed_metrics[m.name] = (ast, ())
        else:
            if pm.ext.filters:
                raise SemanticValidationError(
                    code="DERIVED_METRIC_FILTER_FORBIDDEN",
                    message=f"Derived metric '{m.name}' cannot declare filters.",
                    repair_hint="Attach metric-level filters to base metrics and compose them in derived metrics.",
                )
            if list(ast.find_all(exp.AggFunc)):
                raise SemanticValidationError(
                    code="DERIVED_METRIC_FORBIDS_AGGREGATION",
                    message=f"Derived metric '{m.name}' must compose existing metrics without raw aggregate functions.",
                    received=pm.expression_sql,
                    repair_hint="Define base metrics with SUM/COUNT/MAX first, then combine metric names algebraically.",
                )
            deps: list[str] = []
            for col in ast.find_all(exp.Column, bfs=False):
                if col.table:
                    raise SemanticValidationError(
                        code="DERIVED_METRIC_QUALIFIED_REF",
                        message=f"Derived metric '{m.name}' must reference metric names directly, not table-qualified '{col.table}.{col.name}'.",
                        received=f"{col.table}.{col.name}",
                        repair_hint="Reference metric names without table prefixes in derived metrics.",
                    )
                if col.name not in metric_map:
                    raise SemanticValidationError(
                        code="DERIVED_METRIC_UNKNOWN_REF",
                        message=f"Derived metric '{m.name}' references unknown metric '{col.name}'.",
                        expected=list(metric_map.keys()),
                        received=col.name,
                        candidates=suggest_candidates(col.name, metric_map.keys()),
                        repair_hint="Ensure all identifiers in a derived metric expression are defined metrics.",
                    )
                if col.name not in deps:
                    deps.append(col.name)
            if not deps:
                raise SemanticValidationError(
                    code="DERIVED_METRIC_NO_DEPENDENCIES",
                    message=f"Derived metric '{m.name}' must reference at least one other metric.",
                    received=pm.expression_sql,
                    repair_hint="Reference at least one metric in the derived expression.",
                )
            parsed_metrics[m.name] = (ast, tuple(deps))

    return parsed_fields, parsed_metrics


def gate_5_dag_topological_sort(
    prepared_metrics: list[PreparedMetricEntry],
    parsed_metrics: dict[str, tuple[exp.Expression, tuple[str, ...]]],
) -> tuple[list[str], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    metric_by_name = {pm.definition.name: pm for pm in prepared_metrics}
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {pm.definition.name: [] for pm in prepared_metrics}

    for pm in prepared_metrics:
        m_name = pm.definition.name
        _, deps = parsed_metrics[m_name]
        in_degree[m_name] = len(deps)
        for dep in deps:
            dependents[dep].append(m_name)

    queue: deque[str] = deque(
        pm.definition.name for pm in prepared_metrics if in_degree[pm.definition.name] == 0
    )
    topo_order: list[str] = []

    while queue:
        cur = queue.popleft()
        topo_order.append(cur)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(topo_order) != len(prepared_metrics):
        cyclic = sorted(name for name, deg in in_degree.items() if deg > 0)
        raise SemanticValidationError(
            code="METRIC_DEPENDENCY_CYCLE",
            message=f"Cyclic metric dependency detected involving: {cyclic}.",
            received=cyclic,
            repair_hint="Break the circular reference among derived metrics so the dependency graph is a DAG.",
        )

    resolved_base: dict[str, tuple[str, ...]] = {}
    metric_roots: dict[str, tuple[str, ...]] = {}

    for m_name in topo_order:
        pm = metric_by_name[m_name]
        if pm.metric_type == "base":
            assert pm.root_dataset is not None
            resolved_base[m_name] = (m_name,)
            metric_roots[m_name] = (pm.root_dataset,)
        else:
            _, deps = parsed_metrics[m_name]
            bases: list[str] = []
            roots: list[str] = []
            for dep in deps:
                for b in resolved_base[dep]:
                    if b not in bases:
                        bases.append(b)
                for r in metric_roots[dep]:
                    if r not in roots:
                        roots.append(r)
            resolved_base[m_name] = tuple(bases)
            metric_roots[m_name] = tuple(roots)

    return topo_order, resolved_base, metric_roots


def build_path_cache(
    datasets: dict[str, CompiledDataset],
    join_graph: dict[str, tuple[CompiledRelationship, ...]],
) -> dict[tuple[str, str], tuple[tuple[CompiledRelationship, ...], ...]]:
    cache: dict[tuple[str, str], list[tuple[CompiledRelationship, ...]]] = {}

    for src_name, src_ds in datasets.items():
        if src_ds.kind != "fact":
            continue

        def dfs(cur: str, visited: set[str], trail: list[CompiledRelationship]) -> None:
            if len(trail) >= _MAX_SNOWFLAKE_HOPS:
                return
            for rel in join_graph.get(cur, ()):
                nxt = rel.to_dataset
                if nxt in visited:
                    continue
                new_trail = [*trail, rel]
                cache.setdefault((src_name, nxt), []).append(tuple(new_trail))
                dfs(nxt, visited | {nxt}, new_trail)

        dfs(src_name, {src_name}, [])

    return {pair: tuple(paths) for pair, paths in cache.items()}
