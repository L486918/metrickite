"""Semantic catalog compiler coordinating schema inference and Gate 1-5 checks."""

from __future__ import annotations

from typing import Any, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from metrickite.errors import SemanticValidationError
from metrickite.semantic.catalog import (
    CompiledDataset,
    CompiledField,
    CompiledMetric,
    CompiledRelationship,
    CompiledSemanticCatalog,
    MetricSearchDoc,
    freeze_mapping,
)
from metrickite.semantic.gates import (
    PreparedMetricEntry,
    build_path_cache,
    gate_1_schema_and_uniqueness,
    gate_2_referential_integrity,
    gate_3_star_and_snowflake_constraints,
    gate_4_parse_expressions,
    gate_5_dag_topological_sort,
    resolve_ossie_expression,
)
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    OSSIE_SPEC_VERSION,
)
from metrickite.semantic.schema import (
    DatasetDef,
    DatasetMkExtension,
    MetricDef,
    MetricMkExtension,
    normalize_ai_context,
    normalize_ossie_datatype,
)
from metrickite.semantic.time_grain import parse_time_grain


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
    (
        model,
        model_ext,
        model_foreign_exts,
        ds_exts,
        field_exts,
        rel_exts,
        raw_metric_entries,
    ) = gate_1_schema_and_uniqueness(raw_data, strict_ossie=strict_ossie)
    dialect = model_ext.dialect

    dataset_map = {ds.name: ds for ds in model.datasets}
    dataset_fields_map = {ds.name: {f.name: f for f in ds.fields} for ds in model.datasets}
    rel_target_datasets = {rel.to_dataset for rel in model.relationships}

    prepared_metrics: list[PreparedMetricEntry] = []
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
            PreparedMetricEntry(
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

    gate_2_referential_integrity(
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

    resolved_cardinalities = gate_3_star_and_snowflake_constraints(
        model.relationships, rel_exts, dataset_map, dataset_kinds
    )

    parsed_fields, parsed_metrics = gate_4_parse_expressions(
        prepared_metrics,
        dataset_map,
        dataset_fields_map,
        metric_map,
        dialect,
    )

    topo_order, resolved_base, metric_roots = gate_5_dag_topological_sort(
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
    path_cache = build_path_cache(compiled_datasets, join_graph)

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
