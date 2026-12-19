"""Static validation gates and compiler producing CompiledSemanticCatalog."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from metrickite.errors import SemanticValidationError, suggest_candidates
from metrickite.semantic.catalog import (
    CompiledDataset,
    CompiledField,
    CompiledMetric,
    CompiledRelationship,
    CompiledSemanticCatalog,
    MetricSearchDoc,
    freeze_mapping,
)
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    OSSIE_SPEC_VERSION,
    extract_metrickite_extension,
)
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
    normalize_ai_context,
    normalize_cardinality,
    normalize_input_document,
    normalize_ossie_datatype,
)
from metrickite.semantic.time_grain import parse_time_grain


_MAX_SNOWFLAKE_HOPS = 6
_LEGACY_FACT_LAYERS = {"dws", "ads", "fact", "fct", "mart", "obt"}
_TEMPORAL_OSSIE_DATATYPES = {"Date", "Time", "DateTime", "DateTimeTz"}
_ADDITIVE_DERIVED_NODE_TYPES = (
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Neg,
    exp.Paren,
    exp.Literal,
    exp.Column,
)


@dataclass(frozen=True)
class _PreparedMetricEntry:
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


def _infer_dataset_kind(
    ds: DatasetDef,
    ds_ext: DatasetMkExtension,
    metric_owner_datasets: set[str],
    rel_target_datasets: set[str],
) -> Literal["fact", "dim"]:
    if ds_ext.kind is not None:
        return ds_ext.kind
    layer = (ds_ext.layer or "").strip().lower()
    if layer == "dim":
        return "dim"
    if layer in _LEGACY_FACT_LAYERS:
        return "fact"
    if ds.name in metric_owner_datasets:
        return "fact"
    if ds.name in rel_target_datasets:
        return "dim"
    return "fact"


def _infer_metric_type_and_root(
    m: MetricDef,
    m_ext: MetricMkExtension,
    scoped_dataset: str | None,
    ast: exp.Expression,
    dataset_map: dict[str, DatasetDef],
    dataset_fields_map: dict[str, dict[str, Any]],
    rel_target_datasets: set[str],
) -> tuple[Literal["base", "derived"], str | None]:
    has_aggs = bool(list(ast.find_all(exp.AggFunc)))
    metric_type: Literal["base", "derived"] = (
        m_ext.metric_type if m_ext.metric_type is not None else ("base" if has_aggs else "derived")
    )

    if metric_type == "derived":
        if m_ext.root_dataset is not None:
            raise SemanticValidationError(
                code="DERIVED_METRIC_FORBIDS_ROOT_DATASET",
                message=f"Derived metric '{m.name}' must not hardcode root_dataset.",
                received=m_ext.root_dataset,
                repair_hint="Remove root_dataset from derived metrics; roots are inferred from dependencies.",
            )
        return "derived", None

    # Base metric root resolution
    if m_ext.root_dataset is not None and scoped_dataset is not None:
        if m_ext.root_dataset != scoped_dataset:
            raise SemanticValidationError(
                code="CONFLICTING_METRIC_ROOT_DATASET",
                message=(
                    f"Dataset-scoped metric '{m.name}' under '{scoped_dataset}' declares "
                    f"conflicting root_dataset '{m_ext.root_dataset}'."
                ),
                expected=scoped_dataset,
                received=m_ext.root_dataset,
                repair_hint=f"Omit root_dataset or set it to '{scoped_dataset}'.",
            )
        return "base", m_ext.root_dataset

    if m_ext.root_dataset is not None:
        return "base", m_ext.root_dataset

    if scoped_dataset is not None:
        return "base", scoped_dataset

    cols = list(ast.find_all(exp.Column, bfs=False))
    table_refs = list(dict.fromkeys(col.table for col in cols if col.table))
    if len(table_refs) == 1:
        return "base", table_refs[0]
    if len(table_refs) > 1:
        raise SemanticValidationError(
            code="BASE_METRIC_INVALID_COLUMN_REF",
            message=(
                f"Base metric '{m.name}' references columns from multiple tables {table_refs}."
            ),
            received=table_refs,
            repair_hint="Base metrics must aggregate fields from a single dataset; use derived metrics to combine datasets.",
        )

    col_names = {col.name for col in cols}
    matching = [
        ds_name
        for ds_name, fields in dataset_fields_map.items()
        if col_names.issubset(fields.keys())
    ]
    if len(matching) == 1:
        return "base", matching[0]
    if len(matching) > 1:
        non_targets = [ds_name for ds_name in matching if ds_name not in rel_target_datasets]
        if len(non_targets) == 1:
            return "base", non_targets[0]
        raise SemanticValidationError(
            code="AMBIGUOUS_METRIC_ROOT_DATASET",
            message=(
                f"Cannot uniquely infer root dataset for base metric '{m.name}' "
                f"across candidate datasets {matching}."
            ),
            candidates=matching,
            repair_hint=(
                "Define the metric inside datasets[].metrics, qualify columns as '<dataset>.<field>', "
                "or specify root_dataset in METRICKITE nonportable_extensions."
            ),
        )

    raise SemanticValidationError(
        code="BASE_METRIC_INVALID_COLUMN_REF",
        message=(
            f"Base metric '{m.name}' references column(s) {sorted(col_names)} "
            "not found together in any dataset."
        ),
        received=sorted(col_names),
        repair_hint="Reference valid fields from a single dataset or specify root_dataset.",
    )


def _infer_metric_additivity(
    m_ast: exp.Expression,
    metric_type: Literal["base", "derived"],
    m_ext: MetricMkExtension,
    deps: tuple[str, ...],
    resolved_additivity: dict[str, Literal["additive", "semi_additive", "non_additive"]],
) -> tuple[Literal["additive", "semi_additive", "non_additive"], bool]:
    if m_ext.additivity is not None:
        enforce_pk = metric_type == "base" and m_ext.additivity == "non_additive"
        return m_ext.additivity, enforce_pk

    if metric_type == "base":
        aggs = list(m_ast.find_all(exp.AggFunc))
        has_distinct = bool(list(m_ast.find_all(exp.Distinct)))
        has_div = bool(list(m_ast.find_all(exp.Div)))
        only_sum_count = bool(aggs) and all(isinstance(a, (exp.Sum, exp.Count)) for a in aggs)
        if only_sum_count and not has_distinct and not has_div:
            return "additive", False
        return "non_additive", False

    # Derived metric without explicit additivity
    is_linear = all(isinstance(node, _ADDITIVE_DERIVED_NODE_TYPES) for node in m_ast.walk())
    all_deps_additive = all(resolved_additivity[d] == "additive" for d in deps)
    if is_linear and all_deps_additive:
        return "additive", False
    return "non_additive", False


def validate_and_compile(
    raw_data: Any, version_hash: str, *, strict_ossie: bool = False
) -> CompiledSemanticCatalog:
    """Run all 5 static semantic checks and compile a frozen catalog snapshot."""
    # Gate 1: Ossie schema check / compatibility normalization + uniqueness + extension gates
    (
        model,
        model_ext,
        model_foreign_exts,
        ds_exts,
        field_exts,
        rel_exts,
        raw_metric_entries,
    ) = _gate_1_schema_and_uniqueness(raw_data, strict_ossie=strict_ossie)
    dialect = model_ext.dialect

    dataset_map = {ds.name: ds for ds in model.datasets}
    dataset_fields_map = {ds.name: {f.name: f for f in ds.fields} for ds in model.datasets}
    rel_target_datasets = {rel.to_dataset for rel in model.relationships}

    # Pre-parse metric expressions and infer metric_type / root_dataset for pure-Ossie models
    prepared_metrics: list[_PreparedMetricEntry] = []
    for m_def, m_ext, m_foreign, declared_v, req_caps, scoped_ds in raw_metric_entries:
        expr_sql = resolve_ossie_expression(m_def.expression, dialect, f"metric '{m_def.name}'")
        try:
            ast = sqlglot.parse_one(expr_sql, read=dialect)
        except ParseError as exc:
            raise SemanticValidationError(
                code="INVALID_METRIC_EXPRESSION",
                message=f"Failed to parse expression for metric '{m_def.name}': {exc}",
                received=expr_sql,
                repair_hint=f"Fix SQL syntax in metric '{m_def.name}'.",
            ) from exc

        metric_type, root_dataset = _infer_metric_type_and_root(
            m_def,
            m_ext,
            scoped_ds,
            ast,
            dataset_map,
            dataset_fields_map,
            rel_target_datasets,
        )
        prepared_metrics.append(
            _PreparedMetricEntry(
                definition=m_def,
                ext=m_ext,
                foreign_extensions=m_foreign,
                declared_ext_version=declared_v,
                required_capabilities=req_caps,
                scoped_dataset=scoped_ds,
                expression_sql=expr_sql,
                ast=ast,
                metric_type=metric_type,
                root_dataset=root_dataset,
            )
        )

    metric_map = {pm.definition.name: pm for pm in prepared_metrics}
    metric_owner_datasets = {
        pm.root_dataset
        for pm in prepared_metrics
        if pm.metric_type == "base" and pm.root_dataset is not None
    }

    dataset_kinds: dict[str, Literal["fact", "dim"]] = {
        ds.name: _infer_dataset_kind(ds, ds_exts[ds.name][0], metric_owner_datasets, rel_target_datasets)
        for ds in model.datasets
    }

    # Resolve field datatypes, is_time, & is_dimension before dataset time inference
    field_types: dict[tuple[str, str], tuple[str, str]] = {}
    field_is_time: dict[tuple[str, str], bool] = {}
    field_is_dim: dict[tuple[str, str], bool] = {}
    for ds in model.datasets:
        ds_kind = dataset_kinds[ds.name]
        for f in ds.fields:
            f_ext = field_exts[(ds.name, f.name)][0]
            ossie_dt, sql_dt = normalize_ossie_datatype(f.datatype)
            field_types[(ds.name, f.name)] = (ossie_dt, sql_dt)

            if f.dimension is not None and f.dimension.is_time is not None:
                is_t = f.dimension.is_time
            else:
                is_t = ossie_dt in _TEMPORAL_OSSIE_DATATYPES
            field_is_time[(ds.name, f.name)] = is_t

            if f_ext.is_dimension is not None:
                is_d = f_ext.is_dimension
            elif ds_kind == "dim":
                is_d = True
            elif f.dimension is not None and f.dimension.is_time is not True:
                is_d = True
            else:
                is_d = False
            field_is_dim[(ds.name, f.name)] = is_d

    # Resolve dataset time column, policy mode, and inferred grains
    dataset_default_time: dict[str, str | None] = {}
    dataset_time_modes: dict[str, Literal["required", "optional", "none"]] = {}
    dataset_min_grains: dict[str, str | None] = {}
    for ds in model.datasets:
        ds_ext = ds_exts[ds.name][0]
        ds_kind = dataset_kinds[ds.name]

        if ds_ext.default_time is not None:
            eff_default_time: str | None = ds_ext.default_time
        elif ds_kind == "fact":
            explicit_time_dims = [
                f.name
                for f in ds.fields
                if f.dimension is not None and f.dimension.is_time is True
            ]
            if explicit_time_dims:
                eff_default_time = explicit_time_dims[0]
            else:
                temporal_fields = [f.name for f in ds.fields if field_is_time[(ds.name, f.name)]]
                eff_default_time = temporal_fields[0] if len(temporal_fields) == 1 else None
        else:
            eff_default_time = None
        dataset_default_time[ds.name] = eff_default_time

        if ds_kind == "dim":
            t_mode: Literal["required", "optional", "none"] = ds_ext.time_policy.mode or "none"
        elif ds_ext.time_policy.mode is not None:
            t_mode = ds_ext.time_policy.mode
        elif ds_ext.default_time is not None:
            t_mode = "required"
        elif eff_default_time is not None:
            t_mode = "optional"
        else:
            t_mode = "none"
        dataset_time_modes[ds.name] = t_mode

        eff_min_grain = ds_ext.min_grain
        if (
            ds_kind == "fact"
            and t_mode != "none"
            and not ds_ext.allowed_grains
            and eff_min_grain is None
            and ds_ext.default_time is None
            and eff_default_time is not None
        ):
            t_ossie_dt = field_types[(ds.name, eff_default_time)][0]
            eff_min_grain = "day" if t_ossie_dt == "Date" else "second"
        dataset_min_grains[ds.name] = eff_min_grain

    # Gate 2: Referential integrity & time policy
    _gate_2_referential_integrity(
        model=model,
        ds_exts=ds_exts,
        dataset_map=dataset_map,
        dataset_kinds=dataset_kinds,
        dataset_default_time=dataset_default_time,
        dataset_time_modes=dataset_time_modes,
        dataset_min_grains=dataset_min_grains,
        dataset_fields_map=dataset_fields_map,
        prepared_metrics=prepared_metrics,
        metric_map=metric_map,
    )

    # Gate 3: Star/acyclic snowflake constraints & dimension PK/UK coverage
    resolved_cardinalities = _gate_3_star_and_snowflake_constraints(
        model.relationships, rel_exts, dataset_map, dataset_kinds
    )

    # Gate 4: SQLGlot pre-parsing for fields, metric filters, & column/metric refs
    parsed_fields, parsed_metrics = _gate_4_parse_expressions(
        prepared_metrics,
        dataset_map,
        dataset_fields_map,
        metric_map,
        dialect,
    )

    # Gate 5: Kahn topological sort on metric dependency DAG (cycle detection)
    topo_order, resolved_base, metric_roots = _gate_5_dag_topological_sort(
        prepared_metrics, parsed_metrics
    )

    resolved_additivity: dict[str, Literal["additive", "semi_additive", "non_additive"]] = {}
    resolved_enforce_pk: dict[str, bool] = {}
    for m_name in topo_order:
        pm = metric_map[m_name]
        _, deps = parsed_metrics[m_name]
        add_val, enforce_pk = _infer_metric_additivity(
            pm.ast, pm.metric_type, pm.ext, deps, resolved_additivity
        )
        resolved_additivity[m_name] = add_val
        resolved_enforce_pk[m_name] = enforce_pk

    # Build frozen compiled objects
    compiled_datasets: dict[str, CompiledDataset] = {}
    compiled_fields: dict[str, CompiledField] = {}
    for ds in model.datasets:
        ds_ext, ds_foreign = ds_exts[ds.name]
        ds_kind = dataset_kinds[ds.name]
        ds_layer = (ds_ext.layer or ds_kind).strip()
        ds_fields: dict[str, CompiledField] = {}
        for f in ds.fields:
            f_ext, f_foreign = field_exts[(ds.name, f.name)]
            f_ai = normalize_ai_context(f.ai_context)
            f_expr_str, f_ast = parsed_fields[(ds.name, f.name)]
            ossie_dt, sql_dt = field_types[(ds.name, f.name)]
            syns = tuple(dict.fromkeys([*f_ai.synonyms, *f_ext.synonyms]))
            qname = f"{ds.name}.{f.name}"
            cf = CompiledField(
                dataset=ds.name,
                name=f.name,
                qualified_name=qname,
                expression=f_expr_str,
                ast=f_ast,
                data_type=sql_dt,
                ossie_datatype=ossie_dt,
                label=f.label,
                description=f.description,
                is_dimension=field_is_dim[(ds.name, f.name)],
                is_time=field_is_time[(ds.name, f.name)],
                synonyms=syns,
                ai_context=f_ai,
                foreign_extensions=f_foreign,
            )
            ds_fields[f.name] = cf
            compiled_fields[qname] = cf

        eff_min_grain = dataset_min_grains[ds.name]
        compiled_datasets[ds.name] = CompiledDataset(
            name=ds.name,
            source=ds.source,
            description=ds.description,
            kind=ds_kind,
            layer=ds_layer,
            domain=ds_ext.domain,
            tags=tuple(ds_ext.tags),
            primary_key=tuple(ds.primary_key),
            unique_keys=tuple(tuple(uk) for uk in ds.unique_keys),
            default_time=dataset_default_time[ds.name],
            time_column_type=ds_ext.time_column_type,
            partition_key=ds_ext.partition_key,
            partition_format=ds_ext.partition_format,
            min_grain=parse_time_grain(eff_min_grain).raw if eff_min_grain else None,
            allowed_grains=tuple(parse_time_grain(g).raw for g in ds_ext.allowed_grains),
            time_policy_mode=dataset_time_modes[ds.name],
            max_range_days=ds_ext.time_policy.max_range_days,
            fields=freeze_mapping(ds_fields),
            ai_context=normalize_ai_context(ds.ai_context),
            foreign_extensions=ds_foreign,
        )

    compiled_relationships: dict[str, CompiledRelationship] = {}
    join_adj: dict[str, list[CompiledRelationship]] = {ds.name: [] for ds in model.datasets}
    for rel in model.relationships:
        _, rel_foreign = rel_exts[rel.name]
        cr = CompiledRelationship(
            name=rel.name,
            from_dataset=rel.from_dataset,
            to_dataset=rel.to_dataset,
            from_columns=tuple(rel.from_columns),
            to_columns=tuple(rel.to_columns),
            cardinality=resolved_cardinalities[rel.name],
            description=rel.description,
            ai_context=normalize_ai_context(rel.ai_context),
            foreign_extensions=rel_foreign,
        )
        compiled_relationships[rel.name] = cr
        join_adj[rel.from_dataset].append(cr)

    join_graph = {k: tuple(v) for k, v in join_adj.items()}
    path_cache = _build_path_cache(compiled_datasets, join_graph)

    # Reachable dimensions per fact dataset & per metric
    ds_dims: dict[str, tuple[str, ...]] = {}
    for ds_name, cds in compiled_datasets.items():
        if cds.kind != "fact":
            continue
        dims: list[str] = []
        for f in cds.fields.values():
            if f.is_dimension:
                dims.append(f.qualified_name)
        for (src, dst), paths in path_cache.items():
            if src == ds_name and paths:
                target_ds = compiled_datasets[dst]
                for f in target_ds.fields.values():
                    if f.is_dimension:
                        dims.append(f.qualified_name)
        ds_dims[ds_name] = tuple(dict.fromkeys(dims))

    metric_dims: dict[str, tuple[str, ...]] = {}
    for m_name in topo_order:
        roots = metric_roots[m_name]
        dim_sets = [set(ds_dims.get(r, ())) for r in roots]
        if not dim_sets:
            metric_dims[m_name] = ()
            continue
        first_order = ds_dims.get(roots[0], ())
        common = set.intersection(*dim_sets)
        metric_dims[m_name] = tuple(d for d in first_order if d in common)

    compiled_metrics: dict[str, CompiledMetric] = {}
    for pm in prepared_metrics:
        m_def = pm.definition
        m_ext = pm.ext
        m_ai = normalize_ai_context(m_def.ai_context)
        ast_node, deps = parsed_metrics[m_def.name]
        ossie_m_dt, _ = normalize_ossie_datatype(m_def.datatype)
        syns = tuple(dict.fromkeys([*m_ai.synonyms, *m_ext.synonyms]))
        compiled_metrics[m_def.name] = CompiledMetric(
            name=m_def.name,
            description=m_def.description,
            expression_raw=pm.expression_sql,
            ast=ast_node,
            metric_type=pm.metric_type,
            root_dataset=pm.root_dataset,
            additivity=resolved_additivity[m_def.name],
            enforce_pk_grain=resolved_enforce_pk[m_def.name],
            ossie_datatype=ossie_m_dt,
            unit=m_ext.unit,
            zero_division=m_ext.zero_division,
            ratio_components=m_ext.ratio_components,
            filters=tuple(m_ext.filters),
            tags=tuple(m_ext.tags),
            synonyms=syns,
            guardrails=tuple(m_ext.guardrails),
            direct_dependencies=deps,
            declared_ext_version=pm.declared_ext_version,
            required_capabilities=pm.required_capabilities,
            ai_context=m_ai,
            foreign_extensions=pm.foreign_extensions,
        )

    search_docs: list[MetricSearchDoc] = []
    for pm in prepared_metrics:
        m_name = pm.definition.name
        cm = compiled_metrics[m_name]
        roots = metric_roots[m_name]
        layers = tuple(dict.fromkeys(compiled_datasets[r].layer for r in roots))
        tags = tuple(
            dict.fromkeys(
                [
                    *cm.tags,
                    *(tag for r in roots for tag in compiled_datasets[r].tags),
                ]
            )
        )
        search_docs.append(
            MetricSearchDoc(
                name=m_name,
                description=cm.description,
                metric_type=cm.metric_type,
                additivity=cm.additivity,
                unit=cm.unit,
                root_datasets=roots,
                layers=layers,
                tags=tags,
                synonyms=cm.synonyms,
                guardrails=cm.guardrails,
                reachable_dimensions=metric_dims[m_name],
                ai_instructions=cm.ai_context.instructions,
                ai_examples=cm.ai_context.examples,
            )
        )

    return CompiledSemanticCatalog(
        model_name=model.name,
        model_version=str(model.version),
        version_hash=version_hash,
        dialect=dialect,
        datasets=freeze_mapping(compiled_datasets),
        fields=freeze_mapping(compiled_fields),
        metrics=freeze_mapping(compiled_metrics),
        relationships=freeze_mapping(compiled_relationships),
        join_graph=freeze_mapping(join_graph),
        path_cache=freeze_mapping(path_cache),
        resolved_base_metrics=freeze_mapping(resolved_base),
        metric_root_datasets=freeze_mapping(metric_roots),
        dataset_reachable_dimensions=freeze_mapping(ds_dims),
        metric_reachable_dimensions=freeze_mapping(metric_dims),
        search_docs=tuple(search_docs),
        playbook=tuple(model_ext.playbook),
        ossie_spec_version=OSSIE_SPEC_VERSION,
        metrickite_ext_version=METRICKITE_EXT_VERSION,
        ai_context=normalize_ai_context(model.ai_context),
        foreign_extensions=model_foreign_exts,
    )


def _gate_1_schema_and_uniqueness(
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

    _ensure_unique([d.name for d in model.datasets], "dataset")
    for ds in model.datasets:
        _ensure_unique([f.name for f in ds.fields], f"field in dataset '{ds.name}'")
    _ensure_unique([r.name for r in model.relationships], "relationship")

    combined_metrics: list[tuple[MetricDef, str | None]] = [
        (m, ds.name) for ds in model.datasets for m in ds.metrics
    ] + [(m, None) for m in model.metrics]
    if not combined_metrics:
        raise SemanticValidationError(
            code="EMPTY_METRICS",
            message="Semantic model must define at least one metric (at root or inside datasets).",
            repair_hint="Add at least one metric under 'metrics' or 'datasets[].metrics'.",
        )
    _ensure_unique([m.name for m, _ in combined_metrics], "metric")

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


def _ensure_unique(names: list[str], kind: str) -> None:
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


def _gate_2_referential_integrity(
    *,
    model: SemanticModelSchema,
    ds_exts: dict[str, tuple[DatasetMkExtension, tuple[VendorExtension, ...]]],
    dataset_map: dict[str, DatasetDef],
    dataset_kinds: dict[str, Literal["fact", "dim"]],
    dataset_default_time: dict[str, str | None],
    dataset_time_modes: dict[str, Literal["required", "optional", "none"]],
    dataset_min_grains: dict[str, str | None],
    dataset_fields_map: dict[str, dict[str, Any]],
    prepared_metrics: list[_PreparedMetricEntry],
    metric_map: dict[str, _PreparedMetricEntry],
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


def _gate_3_star_and_snowflake_constraints(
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


def _gate_4_parse_expressions(
    prepared_metrics: list[_PreparedMetricEntry],
    dataset_map: dict[str, DatasetDef],
    dataset_fields_map: dict[str, dict[str, Any]],
    metric_map: dict[str, _PreparedMetricEntry],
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


def _gate_5_dag_topological_sort(
    prepared_metrics: list[_PreparedMetricEntry],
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


def _build_path_cache(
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
