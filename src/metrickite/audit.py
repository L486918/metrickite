"""Read-only business checks against a compiled catalog, independent of validate."""

from __future__ import annotations

from functools import partial
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
import re
from string import ascii_lowercase, ascii_uppercase
from tempfile import TemporaryDirectory
from typing import Annotated, Any

import duckdb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlglot import exp, to_table
import yaml

from metrickite.errors import SemanticEngineError, SemanticValidationError, suggest_candidates
from metrickite.modeling.fields import annotate_fields
from metrickite.modeling.profiler import _discover_sources
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.session import SessionStore
from metrickite.tracing.queries import QueryLog
from metrickite.tracing.frames import FrameLog
from metrickite.semantic.catalog import CompiledMetric, CompiledSemanticCatalog


_Name = Annotated[str, Field(min_length=1)]
_Paths = dict[_Name, list[_Name]]
_Check = dict[str, Any]
_FOLD_IDENTIFIER = str.maketrans(ascii_uppercase, ascii_lowercase)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class TimeRole(_Input):
    name: _Name
    time_dimension: _Name
    start_date: _Name | datetime | date | None = None
    end_date: _Name | datetime | date | None = None
    time_grain: _Name = "total"
    explicit_paths: _Paths = Field(default_factory=dict)


class BusinessScope(_Input):
    name: _Name
    metrics: list[_Name] = Field(default_factory=list)
    search_terms: dict[_Name, list[_Name]] = Field(default_factory=dict)
    dimension_combinations: list[list[_Name]] = Field(default_factory=list)
    time_roles: list[TimeRole] = Field(default_factory=list)
    explicit_paths: _Paths = Field(default_factory=dict)
    # A reference is a request for verification, never proof of success.
    reconciliation: str | dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check_targets(self) -> BusinessScope:
        if set(self.search_terms) - set(self.metrics):
            raise ValueError("search_terms keys must be requested metric names.")
        if len({role.name for role in self.time_roles}) != len(self.time_roles):
            raise ValueError("Use a distinct name for each time role in a scope.")
        return self


class AuditRequest(_Input):
    scopes: list[BusinessScope] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_names(self) -> AuditRequest:
        if len({s.name for s in self.scopes}) != len(self.scopes):
            raise ValueError("Use a distinct name for each business scope.")
        return self


class _ScopeLoader(yaml.SafeLoader):
    """Do not silently replace requirements in YAML or JSON with duplicate keys."""

    def construct_mapping(self, node, deep=False):
        data = super().construct_mapping(node, deep=deep)
        if len(data) != len(node.value):
            raise yaml.YAMLError(f"Duplicate mapping key near {node.start_mark}")
        return data


def _request(raw: Any) -> AuditRequest:
    try:
        return AuditRequest.model_validate({} if raw is None else raw)
    except ValidationError as exc:
        raise SemanticValidationError(
            "INVALID_AUDIT_SCOPE", str(exc),
            repair_hint="Use a scopes list with unique names and metric-specific search_terms.",
        ) from exc


def load_scope(path: str | Path) -> AuditRequest:
    """Read an audit request separately from the Ossie model."""
    try:
        return _request(yaml.load(Path(path).read_bytes(), Loader=_ScopeLoader))
    except (yaml.YAMLError, ValueError) as exc:
        raise SemanticValidationError(
            "INVALID_AUDIT_SCOPE", str(exc), repair_hint="Check scope YAML or JSON syntax."
        ) from exc


def _check(check: str, status: str, next_step: str, **evidence: Any) -> _Check:
    return {"check": check, "status": status, "evidence": evidence, "next_step": next_step}


def _status(checks: list[_Check]) -> str:
    if not checks:
        return "not_checked"
    statuses = {c["status"] for c in checks}
    return next(s for s in ("failed", "needs_review", "not_checked", "passed") if s in statuses)


def _inventory(
    catalog: CompiledSemanticCatalog, db: str | Path | None, *, verify_snapshot: bool = False,
    queries: QueryLog | None = None,
) -> tuple[_Check, dict[str, dict]]:
    """Match physical identities, not scaffold-generated logical names."""
    sources = {ds.name: ds.source for ds in catalog.datasets.values()}

    def unavailable(code: str) -> tuple[_Check, dict]:
        return _check(
            "inventory", "not_checked", "提供可读的数据源，再核对模型和物理表。",
            code=code, tables=[], datasets=sources,
        ), {}

    if db is None or not str(db).strip():
        return unavailable("NO_DATASOURCE")
    try:
        kind, conn, specs, constraints = _discover_sources(
            Path(db), schemas=None, execute=queries.inventory if queries else None,
        )
        try:
            execute = conn.execute if queries is None else partial(queries.inventory, conn)
            database = execute("SELECT current_database()").fetchone()[0]
            # A view can read files or other state not covered by the DB digest.
            views = set()
            if verify_snapshot and kind == "duckdb":
                views = set(execute(
                    "SELECT schema_name, view_name FROM duckdb_views() WHERE NOT internal"
                ).fetchall())
        finally:
            conn.close()
        by_source: dict[Any, list[str]] = defaultdict(list)
        for name, source in sources.items():
            if kind == "files":
                key = Path(source).resolve().as_posix()
            else:
                table = to_table(source)
                if table.catalog and table.catalog.translate(_FOLD_IDENTIFIER) != database.translate(_FOLD_IDENTIFIER):
                    continue
                key = ((table.db or "main").translate(_FOLD_IDENTIFIER), table.name.translate(_FOLD_IDENTIFIER))
            by_source[key].append(name)
    except SemanticEngineError as exc:
        return unavailable(exc.code)
    except (duckdb.Error, OSError, ValueError, RuntimeError):
        return unavailable("DATASOURCE_READ_FAILED")

    matched = {}
    tables = []
    unversioned = []
    for spec in specs:
        key = spec.source if spec.is_file else (
            spec.schema_name.translate(_FOLD_IDENTIFIER), spec.raw_name.translate(_FOLD_IDENTIFIER),
        )
        names = by_source.get(key, [])
        if (spec.schema_name, spec.raw_name) in views:
            unversioned.extend(names)
        for name in names:
            matched[name] = constraints[spec.logical_name]
        tables.append({
            "name": spec.logical_name, "source": spec.source, "datasets": names,
            "reason": "matched_source" if names else "no_matching_dataset_source",
        })
    missing = sorted(sources.keys() - matched.keys())
    included = sum(bool(t["datasets"]) for t in tables)
    status = "failed" if missing else "needs_review" if included < len(tables) else "passed"
    return _check(
        "inventory", status, "核对缺失来源和未纳入表是否影响本次交付，不要求整库纳入。",
        source_type=kind, table_count=len(tables), included_count=included, tables=tables,
        datasets=sources, missing_datasets=missing,
        **({"database": database, "unversioned_datasets": sorted(unversioned)} if verify_snapshot else {}),
    ), matched


def _measure_columns(node: exp.Expression) -> Iterator[str]:
    """Consider the value arms of conditional sums, not keys used in predicates."""
    if isinstance(node, exp.Column):
        yield node.name
    elif isinstance(node, exp.If):
        for branch in ("true", "false"):
            if node.args.get(branch) is not None:
                yield from _measure_columns(node.args[branch])
    elif isinstance(node, exp.Case):
        for branch in node.args["ifs"]:
            yield from _measure_columns(branch)
        if node.args.get("default") is not None:
            yield from _measure_columns(node.args["default"])
    else:
        for child in node.iter_expressions():
            yield from _measure_columns(child)


def _field_roles(catalog: CompiledSemanticCatalog, constraints: dict[str, dict]) -> dict:
    """Run the scaffold classifier on copies, checking both aliases and physical operands."""
    fields = {}
    for ds in catalog.datasets.values():
        if ds.kind != "fact":
            continue
        keys = [ds.primary_key, *ds.unique_keys]
        keys.extend(rel.from_columns for rel in catalog.join_graph.get(ds.name, ()))
        columns = []
        for field in ds.fields.values():
            names = dict.fromkeys([field.name, *_measure_columns(field.ast)])
            operands = [
                {"name": name, "ossie_datatype": field.ossie_datatype, "is_time_candidate": field.is_time}
                for name in names
            ]
            fields[ds.name, field.name] = operands
            columns.extend(operands)
        table = {
            "name": ds.name, "role_hint": ds.kind, "columns": columns,
            "candidate_primary_keys": [{"columns": key, "source": "model_key"} for key in keys],
            "declared_constraints": constraints.get(ds.name, {}),
        }
        annotate_fields([table], [])
    return fields


def _aggregation_findings(
    catalog: CompiledSemanticCatalog, constraints: dict[str, dict],
    affected: dict[str, list[str]],
) -> list[dict]:
    roles = _field_roles(catalog, constraints)
    findings = []
    for metric in catalog.metrics.values():
        if metric.metric_type != "base":
            continue
        for agg in metric.ast.find_all(exp.Sum, exp.Avg):
            for name in dict.fromkeys(_measure_columns(agg)):
                field = catalog.datasets[metric.root_dataset].fields[name]
                direct_sum = isinstance(agg, exp.Sum) and isinstance(agg.this, exp.Column)
                for column in roles[metric.root_dataset, name]:
                    role = column["semantic_role"]
                    if role in {"identifier", "date"} or "categorical" in column["semantic_evidence"]:
                        step = "核对键、日历或分类属性的用途，改用业务度量或明确计数规则。"
                    elif (direct_sum and isinstance(field.ast, exp.Column)
                          and role in {"unit_price", "ratio", "snapshot", "pre_aggregated"}):
                        step = "核对权重、快照时点与允许汇总的粒度。"
                    else:
                        continue
                    findings.append({
                        "metric": metric.name, "expression": metric.expression_raw,
                        "field": field.qualified_name, "column": column["name"],
                        "semantic_role": role, "basis": column["semantic_evidence"],
                        "affected_scopes": affected.get(metric.name, []), "next_step": step,
                    })
                    break
    return findings


def _dependencies(catalog: CompiledSemanticCatalog, metrics: list[str]) -> list[str]:
    """Include intermediate definitions as well as the resolved base metrics."""
    pending = list(metrics)
    seen = set()
    while pending:
        name = pending.pop()
        if name in catalog.metrics and name not in seen:
            seen.add(name)
            pending.extend(catalog.metrics[name].direct_dependencies)
    return sorted(seen)


def _definition(metric: CompiledMetric, catalog: CompiledSemanticCatalog) -> _Check:
    description = metric.description.strip()
    instructions = metric.ai_context.instructions
    generated = re.fullmatch(r"(Total \S+ from \S+|Row count of \S+)\.", description)
    pending = re.search(
        r"待确认|待复核|未确认|待定|\b(pending|unconfirmed|tbd|todo)\b",
        " ".join([description, instructions, *metric.tags, *metric.guardrails]), re.I,
    )
    documented = bool(instructions or (description and not generated)) and not pending
    return _check(
        "definition", "passed" if documented else "needs_review",
        "按模型中的定义逐组对账。" if documented else "与指标负责人确认范围、粒度、过滤、单位和日期角色，补充指标说明。",
        metric=metric.name, root_datasets=list(catalog.metric_root_datasets[metric.name]),
        expression=metric.expression_raw, additivity=metric.additivity, unit=metric.unit,
        filters=[flt.model_dump(mode="json") for flt in metric.filters],
        description=description, instructions=instructions, guardrails=list(metric.guardrails),
        synonyms=list(metric.synonyms), tags=list(metric.tags),
        basis="documented" if documented else "pending" if pending else "missing_or_generated_description",
    )


def _search(catalog: CompiledSemanticCatalog, metric: str, term: str) -> _Check:
    results = catalog.search_metrics(term)
    names = [doc.name for doc in results]
    exact = [
        doc.name for doc in results
        if any(term.casefold() == s.casefold() for s in (doc.name, *doc.synonyms))
    ]
    rank = names.index(metric) + 1 if metric in names else None
    if rank is None:
        status, step = "failed", "核对目标指标，在模型中补充检索词或同义词。"
    elif len(exact) > 1 or (metric not in exact and len(names) > 1):
        status, step = "needs_review", "同一检索词可能对应多个定义，请明确范围或补充专用同义词。"
    else:
        status, step = "passed", "查询时使用对应指标名。"
    return _check(
        "search", status, step, metric=metric, term=term, rank=rank,
        exact_matches=exact, candidates=names[:10], result_count=len(names),
    )


def _reachability(
    catalog: CompiledSemanticCatalog, root: str, field: str, role: TimeRole | None,
    paths: _Paths, *, is_time: bool = False,
) -> _Check:
    """Collect every missing route, including those masked by a prior plan error."""
    ds = catalog.datasets[root]
    col = ds.fields.get(field) if is_time and "." not in field else catalog.fields.get(field)
    evidence = {"root_dataset": root, "field": field, "time_role": role.name if role else None}
    check = "time_role" if is_time else "dimension"
    if col is None:
        return _check(
            check, "failed", "核对数据集名和字段名。", **evidence,
            code="INVALID_TIME_DIMENSION" if is_time else "UNKNOWN_DIMENSION",
            candidates=suggest_candidates(field, catalog.fields),
        )
    local = col.dataset == root
    options = [[r.name for r in p] for p in catalog.path_cache.get((root, col.dataset), ())]
    if not local and not options:
        return _check(
            check, "failed", "验证源键和目标唯一键，确认关系后重新规划。",
            **evidence, code="DIMENSION_UNREACHABLE",
        )
    if is_time:
        temporal = col.is_time and (local or col.data_type in {"date", "timestamp"})
        if not temporal and not (local and col.name in {ds.partition_key, ds.default_time}):
            return _check(
                check, "failed", "选择已声明的日期、时间戳或本地时间分区。",
                **evidence, code="INVALID_TIME_DIMENSION",
            )
    elif not col.is_dimension:
        return _check(check, "failed", "选择可分组的维度。", **evidence, code="INVALID_DIMENSION_FIELD")

    key = f"{root}->{col.dataset}"
    selected = paths.get(key, paths.get(col.dataset))
    if not local:
        if selected is None and len(options) == 1:
            selected = options[0]
        elif selected not in options:
            return _check(
                check, "needs_review" if selected is None else "failed",
                f"在 explicit_paths 中为 {key} 选择一条业务路径。",
                **evidence, code="AMBIGUOUS_JOIN_PATH" if selected is None else "INVALID_EXPLICIT_PATH",
                candidates=options, received=selected,
            )
    return _check(
        check, "passed", "核对完整组合的查询计划。", **evidence, path=[] if local else selected,
    )


def _plans(engine: AnalysisEngine, scope: BusinessScope) -> tuple[list[_Check], set[str]]:
    catalog = engine.catalog
    checks = []
    roots = sorted({r for m in scope.metrics for r in catalog.metric_root_datasets.get(m, ())})
    required = set(roots)
    fields = list(dict.fromkeys(d for group in scope.dimension_combinations for d in group))
    targets = {catalog.fields[f].dataset for f in fields if f in catalog.fields}
    required.update(targets)
    for role in scope.time_roles or [None]:
        paths = dict(scope.explicit_paths)
        params: dict[str, Any] = {"metrics": scope.metrics}
        if role:
            paths.update(role.explicit_paths)
            params.update(role.model_dump(mode="json", exclude={"name", "explicit_paths"}))
            if role.time_dimension in catalog.fields:
                required.add(catalog.fields[role.time_dimension].dataset)
        for root in roots:
            checks.extend(_reachability(catalog, root, f, role, paths) for f in fields)
            if role:
                checks.append(_reachability(catalog, root, role.time_dimension, role, paths, is_time=True))

        for group in scope.dimension_combinations or [[]]:
            # Drop only selectors for dimensions in other groups. Leave unknown
            # keys to the real planner so typos still fail the audit.
            active = {f.split(".", 1)[0] for f in group}
            if role:
                active.add(role.time_dimension.split(".", 1)[0])
            unused = targets - active
            choices = {k: v for k, v in paths.items() if k.split("->")[-1] not in unused}
            query = {**params, "dimensions": group, "explicit_paths": choices}
            evidence = {"query": query, "time_role": role.name if role else None}
            try:
                plan = engine.explain_query(**query)
            except (TypeError, ValueError, OverflowError) as exc:
                plan = {"ok": False, "code": "INVALID_QUERY", "message": str(exc)}
            if not plan["ok"]:
                checks.append(_check(
                    "query_plan", "needs_review" if plan["code"] == "AMBIGUOUS_JOIN_PATH" else "failed",
                    plan.get("repair_hint", "检查查询参数与时间范围。"), **evidence, error=plan,
                ))
                continue
            for subquery in plan["subqueries"]:
                required.update(join["to_dataset"] for join in subquery["join_paths"])
            checks.append(_check(
                "query_plan", "passed", "在相同模型和数据快照上执行查询并对账。",
                **evidence, subqueries=plan["subqueries"], expected_columns=plan["expected_columns"],
            ))
    return checks, required


def _audit_scope(
    engine: AnalysisEngine, scope: BusinessScope, definitions: list[str],
    inventory: _Check, findings: list[dict],
) -> dict:
    catalog = engine.catalog
    checks = []
    if not scope.metrics:
        checks.append(_check("metrics", "not_checked", "声明至少一个交付指标。", code="EMPTY_SCOPE"))
    else:
        for name in scope.metrics:
            if name not in catalog.metrics:
                checks.append(_check(
                    "metric", "failed", "检索并核对模型中的指标名。", metric=name,
                    code="UNKNOWN_METRIC", candidates=suggest_candidates(name, catalog.metrics),
                ))
        checks.extend(_definition(catalog.metrics[name], catalog) for name in definitions)
        for metric, terms in scope.search_terms.items():
            checks.extend(_search(catalog, metric, term) for term in terms)
        bases = [m for m in definitions if catalog.metrics[m].metric_type == "base"]
        flagged = sorted({f["metric"] for f in findings if scope.name in f["affected_scopes"]})
        checks.append(_check(
            "aggregation", "needs_review" if flagged else "passed" if bases else "not_checked",
            "查看全模型发现并复核聚合规则。" if flagged else "结合业务定义核对可加性。",
            base_metrics=bases, flagged_metrics=flagged,
        ))
        plans, required = _plans(engine, scope)
        checks.extend(plans)
        scope_sources = sorted(required)
        if inventory["status"] == "not_checked" or not scope_sources:
            checks.append(_check(
                "source_coverage", "not_checked", "提供可读数据源和有效指标后核对来源。",
                datasets=scope_sources, code=inventory["evidence"].get("code", "NO_RESOLVED_DATASETS"),
            ))
        else:
            missing = sorted(required.intersection(inventory["evidence"]["missing_datasets"]))
            unversioned = sorted(required.intersection(inventory["evidence"].get("unversioned_datasets", [])))
            checks.append(_check(
                "source_coverage", "failed" if missing or unversioned else "passed",
                "将视图物化到冻结快照，再核对来源。" if unversioned else
                "核对缺失数据集的 source 和库路径。" if missing else "执行计划并检查实际字段和数据。",
                datasets=scope_sources, missing_datasets=missing,
                **({"unversioned_datasets": unversioned} if unversioned else {}),
            ))

    return {"name": scope.name, "metrics": scope.metrics, "checks": checks}


def audit_model(
    catalog: CompiledSemanticCatalog,
    scope: AuditRequest | dict | None = None,
    *,
    db: str | Path | None = None,
    baseline: str | Path | dict | None = None,
    sessions_dir: str | Path = ".metrickite/sessions",
    queries: QueryLog | None = None, frames: FrameLog | None = None,
) -> dict[str, Any]:
    """Check only declared scopes. A completed audit does not imply acceptance.

    Without an explicit baseline, only the inventory reads the data source.
    With one, compare fresh semantic frames for the exact plans checked here.
    """
    request = _request(scope)
    if queries:
        queries.auditing = True
        queries.catalog_version = catalog.version_hash
    inventory, constraints = _inventory(catalog, db, verify_snapshot=baseline is not None, queries=queries)
    definitions = {s.name: _dependencies(catalog, s.metrics) for s in request.scopes}
    affected = defaultdict(list)
    for name, metrics in definitions.items():
        for metric in metrics:
            affected[metric].append(name)
    findings = _aggregation_findings(catalog, constraints, affected)
    aggregation = _check(
        "aggregation", "needs_review" if findings else "passed",
        "逐项检查风险影响的范围。" if findings else "结合业务定义核对可加性。",
        base_metric_count=sum(m.metric_type == "base" for m in catalog.metrics.values()),
        findings=findings,
    )
    with TemporaryDirectory(prefix="metrickite_audit_") as tmp:
        engine = AnalysisEngine(catalog, DuckDBExecutor(None), SessionStore(tmp), queries=queries)
        scopes = [
            _audit_scope(engine, s, definitions[s.name], inventory, findings) for s in request.scopes
        ]
    version = None
    if baseline is None:
        comparisons = [
            {"status": "not_checked", "code": "RECONCILIATION_NOT_RUN",
             "reference_supplied": bool(s.reconciliation)}
            for s in request.scopes
        ]
    else:
        from metrickite.reconciliation import reconcile_scopes

        version, comparisons = reconcile_scopes(
            catalog, request, scopes, db=db, baseline=baseline, sessions_dir=sessions_dir,
            inventory=inventory["evidence"], queries=queries, frames=frames,
        )
    for item, comparison in zip(scopes, comparisons, strict=True):
        state = comparison.pop("status")
        item["checks"].append(_check(
            "reconciliation", state,
            "保留独立基准和完整帧以便复核。" if state == "passed" else
            "按范围核对数据版本、独立基准和分组差异，重新执行对账。",
            **comparison,
        ))
        item["status"] = _status(item["checks"])
        item["accepted"] = item["status"] == "passed"
    status = _status(scopes)
    return {
        "ok": True, "catalog_version": catalog.version_hash, "model_name": catalog.model_name,
        **({"data_version": version} if baseline is not None else {}),
        "model_instructions": catalog.ai_context.instructions,
        "inventory": inventory, "aggregation": aggregation,
        "scopes": scopes, "status": status, "accepted": status == "passed",
        "next_step": ("按已验收范围交付并保留对账证据。" if status == "passed" else
                      "逐范围复核未通过项。" if scopes else "声明业务范围和指标后再验收。"),
    }
