"""Re-run declared semantic queries and compare full frames to independent exports."""

from __future__ import annotations

from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, localcontext
import hashlib
import json
from pathlib import Path
from sys import float_info
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
import sqlglot
from sqlglot import exp, to_table
from sqlglot.errors import SqlglotError

from metrickite.audit import AuditRequest, BusinessScope, _status, audit_model
from metrickite.errors import SemanticEngineError, SemanticValidationError
from metrickite.modeling.profiler import _SUPPORTED_FILE_SUFFIXES
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor, to_json_scalar
from metrickite.runtime.session import SessionStore
from metrickite.tracing.queries import QueryLog
from metrickite.tracing.frames import FrameLog
from metrickite.semantic.catalog import CompiledSemanticCatalog


_MAX_SCALE = 38


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Rules(_Strict):
    precision: dict[str, Literal["money"] | Annotated[int, Field(ge=0, le=_MAX_SCALE)]]
    rank_by: str | None = None


class _Reference(_Strict):
    scope: str
    time_role: str | None
    query: dict[str, Any]
    sql: str
    row_count: int = Field(ge=0)
    rows: list[dict[str, Any]]


class _Baseline(_Strict):
    source: Literal["independent_sql"]
    catalog_version: str = Field(min_length=1)
    data_version: str = Field(min_length=1)
    cases: list[_Reference] = Field(min_length=1)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate baseline key: {key!r}")
        result[key] = value
    return result


def _load_baseline(baseline: str | Path | dict) -> tuple[_Baseline, str]:
    try:
        if isinstance(baseline, dict):
            raw = json.dumps(baseline, sort_keys=True, allow_nan=False, default=str).encode()
            data = baseline
        else:
            raw = Path(baseline).read_bytes()
            data = json.loads(raw, object_pairs_hook=_unique_keys, parse_float=Decimal)
        return _Baseline.model_validate(data), "sha256:" + hashlib.sha256(raw).hexdigest()
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        raise SemanticValidationError(
            "INVALID_BASELINE", str(exc),
            repair_hint="Supply an independent_sql JSON export with both versions and complete cases.",
        ) from exc


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def data_version(db: str | Path) -> str:
    """Fingerprint a closed DuckDB file or the same local files as the inventory."""
    path = Path(db)
    if path.is_dir():
        files = [
            (p.relative_to(path).as_posix(), _digest(p))
            for p in sorted(path.rglob("*"))
            if p.is_file() and p.suffix.lower() in _SUPPORTED_FILE_SUFFIXES
        ]
        if not files:
            raise ValueError("No data files to version.")
        return "sha256:" + hashlib.sha256(json.dumps(files).encode()).hexdigest()
    if path.suffix.lower() in {".duckdb", ".db"} and Path(f"{path}.wal").exists():
        raise ValueError("Use a checkpointed DuckDB snapshot without a WAL.")
    return "sha256:" + _digest(path)


def _number(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int, float)):
        raise ValueError("Expected a numeric metric or null.")
    number = Decimal(str(value))
    if not number.is_finite() or number.adjusted() > float_info.max_10_exp:
        raise ValueError("Expected a finite numeric value within the supported range.")
    return number


def _cell(value: Any) -> tuple:
    # SQL NULLs form one group. Do not collapse True, 1, "1" and null.
    if value is None:
        return (3, None)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, bool):
        return (0, value)
    return (1, _number(value))


def _compare(
    rows: list[dict], reference: _Reference, keys: list[str], rules: _Rules, rank_by: str,
) -> list[dict]:
    differences = []
    columns = set(keys) | rules.precision.keys()

    def label(key: tuple) -> dict:
        return {field: to_json_scalar(value) for field, (_, value) in zip(keys, key)}

    def index(records: list[dict], side: str) -> dict:
        indexed = {}
        for row in records:
            if row.keys() != columns:
                raise ValueError(f"{side} columns must match {sorted(columns)}.")
            key = tuple(_cell(row[field]) for field in keys)
            if key in indexed:
                differences.append({"kind": "duplicate_key", "side": side, "key": label(key)})
            else:
                indexed[key] = {metric: _number(row[metric]) for metric in rules.precision}
        return indexed

    expected = index(reference.rows, "baseline")
    actual = index(rows, "semantic")
    if differences:
        return differences

    for key in sorted(expected.keys() - actual.keys()):
        differences.append({"kind": "missing_group", "key": label(key)})
    for key in sorted(actual.keys() - expected.keys()):
        differences.append({"kind": "extra_group", "key": label(key)})

    def ranks(indexed: dict) -> dict:
        def order(key: tuple) -> tuple:
            value = indexed[key][rank_by]
            return (value is None, value.copy_negate() if value is not None else 0, key)

        return {key: rank for rank, key in enumerate(sorted(indexed, key=order), 1)}

    # Check the raw ranking on both sides and the order delivered by the frame.
    expected_ranks, actual_ranks = ranks(expected), ranks(actual)
    with localcontext() as ctx:
        # Leave room for the largest floating-point value, scale and a carry.
        ctx.prec = float_info.max_10_exp + _MAX_SCALE + 2
        ctx.rounding = ROUND_HALF_EVEN
        scales = {
            name: Decimal(1).scaleb(-2 if precision == "money" else -precision)
            for name, precision in rules.precision.items()
        }
        for rank, (key, values) in enumerate(actual.items(), 1):
            if rank != actual_ranks[key]:
                differences.append({
                    "kind": "frame_order", "key": label(key), "metric": rank_by,
                    "expected": actual_ranks[key], "actual": rank,
                })
            if key not in expected:
                continue
            if expected_ranks[key] != actual_ranks[key]:
                differences.append({
                    "kind": "rank", "key": label(key), "metric": rank_by,
                    "expected": expected_ranks[key], "actual": actual_ranks[key],
                })
            for metric, scale in scales.items():
                target, value = expected[key][metric], values[metric]
                if target is not None:
                    target = target.quantize(scale)
                if value is not None:
                    value = value.quantize(scale)
                if value != target:
                    differences.append({
                        "kind": "value", "key": label(key), "metric": metric,
                        "expected": None if target is None else str(target),
                        "actual": None if value is None else str(value),
                        "delta": None if target is None or value is None else str(value - target),
                    })
    return differences


def _check_sql(
    sql: str, compiled_sql: str, sources: list[str], database: str | None,
) -> None:
    """Reject obvious copies, partial scans and unrelated evidence. Never run this SQL."""
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union)):
        raise ValueError("Supply a single independent SELECT.")
    query = statements[0]
    if query.find(exp.Limit, exp.Fetch, exp.Offset, exp.TableSample, exp.Into):
        raise ValueError("Export all groups without pagination or sampling.")
    compiled = sqlglot.parse_one(compiled_sql, read="duckdb")
    for tree in (compiled, query):
        tree.set("limit", None)
        tree.set("order", None)
    if compiled == query:
        raise ValueError("Do not reuse the compiled semantic query as a baseline.")

    tables = list(query.find_all(exp.Table))
    if database is None:
        paths = {t.name for t in tables if t.name}
        for table in tables:
            paths.update(x.this for x in table.find_all(exp.Literal) if x.is_string)
        missing = set(sources) - paths
    else:
        def identity(table: exp.Table) -> tuple[str, str]:
            return (table.db or "main").lower(), table.name.lower()

        if any(t.catalog and t.catalog.lower() != database.lower() for t in tables):
            raise ValueError("A baseline cannot refer to a different database.")
        aliases = {cte.alias_or_name.lower() for cte in query.find_all(exp.CTE)}
        names = {identity(t) for t in tables if t.name and (t.db or t.name.lower() not in aliases)}
        missing = {s for s in sources if identity(to_table(s)) not in names}
    if missing:
        raise ValueError("The independent SQL must reference all contributing fact sources.")


def _run_case(
    engine: AnalysisEngine, plan: dict, reference: _Reference, rules: _Rules, database: str | None,
) -> dict:
    metrics = plan["query"]["metrics"]
    rank_by = rules.rank_by if rules.rank_by is not None else metrics[0]
    keys = [c for c in plan["expected_columns"] if c not in metrics]
    order = [{"field": rank_by, "direction": "desc", "nulls": "last"}]
    order.extend({"field": key, "direction": "asc", "nulls": "last"} for key in keys)
    query = {**plan["query"], "order_by": order, "limit": 10000}
    result = {
        "status": "failed", "keys": keys, "order_by": order, "precision": rules.precision,
        "baseline_row_count": reference.row_count,
        "baseline_sql_sha256": hashlib.sha256(reference.sql.encode()).hexdigest(),
    }
    if reference.row_count != len(reference.rows):
        return {**result, "code": "BASELINE_ROW_COUNT_MISMATCH"}
    explained = engine.explain_query(**query)
    if not explained["ok"]:
        return {**result, "code": explained["code"], "error": explained}
    try:
        _check_sql(
            reference.sql, explained["compiled_sql"],
            [engine.catalog.datasets[s["root_dataset"]].source for s in plan["subqueries"]],
            database,
        )
    except (SqlglotError, ValueError, RecursionError) as exc:
        return {**result, "code": "INVALID_BASELINE_SQL", "message": str(exc)}

    try:
        page = engine.query_metrics(**query)
        if not page["ok"]:
            return {**result, "code": page["code"], "error": page}
        result.update({
            field: page[field] for field in (
                "session_id", "frame_id", "execution_source", "compiled_sql", "row_count",
                "catalog_version", "frame_complete", "limit_truncated", "executed_at",
            )
        })
        result["executed_query"] = page["query"]
        # Never compare page["rows"]. The saved frame can contain many more groups.
        df, meta = engine.session_store.load_frame(
            page["session_id"], page["frame_id"], preserve_decimal=True,
        )
        if (
            meta.get("operation") != "query_metrics" or meta.get("execution_source") != "semantic"
            or meta.get("catalog_version") != engine.catalog.version_hash
            or meta.get("compiled_sql") != explained["compiled_sql"]
            or meta.get("columns") != plan["expected_columns"]
            or not isinstance(meta.get("business_scope"), dict)
            or meta["business_scope"].get("subqueries") != plan["subqueries"]
            or any(meta.get(k) != page[k] for k in (
                "session_id", "frame_id", "query", "compiled_sql", "execution_source", "catalog_version",
                "business_scope", "row_count", "limit_truncated", "frame_complete", "limit_probe_sql",
            ))
        ):
            return {**result, "code": "FRAME_LINEAGE_MISMATCH"}
        if meta.get("frame_complete") is not True or meta.get("limit_truncated") is not False:
            return {**result, "code": "INCOMPLETE_SEMANTIC_FRAME"}
        rows = [
            {col: value if isinstance(value, Decimal) else to_json_scalar(value)
             for col, value in zip(df.columns, values)}
            for values in df.itertuples(index=False, name=None)
        ]
        differences = _compare(rows, reference, keys, rules, rank_by)
        return {
            **result, "differences": differences, "status": "failed" if differences else "passed",
            "code": "GROUP_MISMATCH" if differences else "MATCHED",
        }
    except SemanticEngineError as exc:
        return {**result, "code": exc.code, "error": exc.to_dict()}
    except (OSError, ValueError, TypeError, DecimalException) as exc:
        return {**result, "code": "RECONCILIATION_ERROR", "message": str(exc)}


def _compare_scope(
    engine: AnalysisEngine, scope: BusinessScope, checks: list[dict],
    references: list[_Reference], database: str | None,
) -> dict:
    plans = [c for c in checks if c["check"] == "query_plan"]
    if not plans:
        return {"status": "not_checked", "code": "NO_QUERY_PLAN", "cases": []}
    try:
        rules = _Rules.model_validate(scope.reconciliation)
        if set(rules.precision) != set(scope.metrics) or (
            rules.rank_by is not None and rules.rank_by not in scope.metrics
        ):
            raise ValueError("Declare precision for every requested metric and rank by one of them.")
    except ValueError as exc:
        return {"status": "failed", "code": "INVALID_RECONCILIATION_RULES", "message": str(exc), "cases": []}

    cases = []
    used = set()
    covered = any(c["check"] == "source_coverage" and c["status"] == "passed" for c in checks)
    for check in plans:
        plan = check["evidence"]
        case = {"scope": scope.name, "time_role": plan["time_role"], "query": plan["query"]}
        matches = [
            i for i, ref in enumerate(references)
            if ref.time_role == plan["time_role"] and ref.query == plan["query"]
        ]
        if check["status"] != "passed":
            outcome = {"status": check["status"], "code": "QUERY_PLAN_FAILED", "error": plan["error"]}
        elif not covered:
            outcome = {"status": "not_checked", "code": "SOURCE_NOT_VERIFIED"}
        elif not matches:
            outcome = {"status": "failed", "code": "MISSING_BASELINE_CASE"}
        elif len(matches) != 1 or matches[0] in used:
            outcome = {"status": "failed", "code": "DUPLICATE_BASELINE_CASE"}
        else:
            outcome = _run_case(engine, plan, references[matches[0]], rules, database)
        used.update(matches)
        cases.append({**case, **outcome})
    if len(used) != len(references):
        return {"status": "failed", "code": "UNEXPECTED_BASELINE_CASE", "cases": cases}
    status = _status(cases)
    return {
        "status": status,
        "code": "MATCHED" if status == "passed" else "RECONCILIATION_FAILED", "cases": cases,
    }


def reconcile_scopes(
    catalog: CompiledSemanticCatalog, request: AuditRequest, reports: list[dict], *,
    db: str | Path | None, baseline: str | Path | dict, sessions_dir: str | Path,
    inventory: dict, queries: QueryLog | None = None, frames: FrameLog | None = None,
) -> tuple[str | None, list[dict]]:
    """Use only plans produced by this audit. Scope text never selects a file or SQL to run."""
    export, digest = _load_baseline(baseline)
    version = None
    provenance = {
        "source": export.source, "baseline_version": digest, "catalog_version": catalog.version_hash,
        "baseline_catalog_version": export.catalog_version, "baseline_data_version": export.data_version,
    }

    def blocked(code: str, status: str = "failed", message: str = "") -> tuple[str | None, list[dict]]:
        return version, [
            {**provenance, "status": status, "code": code, "message": message,
             "data_version": version, "cases": []}
            for _ in request.scopes
        ]

    if export.catalog_version != catalog.version_hash:
        return blocked("CATALOG_VERSION_MISMATCH")
    if not db or "source_type" not in inventory:
        return blocked("NO_DATASOURCE", "not_checked")
    if {c.scope for c in export.cases} - {s.name for s in request.scopes}:
        return blocked("UNEXPECTED_BASELINE_SCOPE")
    try:
        version = data_version(db)
        if version != export.data_version:
            return blocked("DATA_VERSION_MISMATCH")
        database = inventory["database"] if inventory["source_type"] == "duckdb" else None
        executor = DuckDBExecutor(db if database else None, reject_nonfinite=True)
        engine = AnalysisEngine(catalog, executor, SessionStore(sessions_dir, frames=frames), queries=queries)
        results = []
        for scope, report in zip(request.scopes, reports, strict=True):
            references = [r for r in export.cases if r.scope == scope.name]
            comparison = _compare_scope(engine, scope, report["checks"], references, database)
            for case in comparison["cases"]:
                case["data_version"] = version
            results.append({**provenance, "data_version": version, **comparison})
        if data_version(db) != version:
            return blocked("DATASOURCE_CHANGED")
        if queries:
            queries.confirm_version(version)
        return version, results
    except (OSError, ValueError) as exc:
        return blocked("RECONCILIATION_ERROR", message=str(exc))


def reconcile_metric(
    catalog: CompiledSemanticCatalog, scope: AuditRequest | dict, *,
    db: str | Path, baseline: str | Path | dict, sessions_dir: str | Path = ".metrickite/sessions",
    queries: QueryLog | None = None, frames: FrameLog | None = None,
) -> dict[str, Any]:
    """Return numeric checks only. Use audit_model for the full business decision."""
    report = audit_model(catalog, scope, db=db, baseline=baseline, sessions_dir=sessions_dir,
                         queries=queries, frames=frames)
    scopes = [
        {"name": item["name"], "status": check["status"], **check["evidence"]}
        for item in report["scopes"]
        for check in item["checks"] if check["check"] == "reconciliation"
    ]
    status = _status(scopes)
    return {
        "ok": True, "catalog_version": report["catalog_version"], "data_version": report.get("data_version"),
        "status": status, "passed": status == "passed",
        "scopes": [{k: v for k, v in s.items() if k != "cases"} for s in scopes],
        "cases": [case for s in scopes for case in s.get("cases", [])],
    }
