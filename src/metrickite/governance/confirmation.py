"""Replay host/user decisions on a frozen single-file scaffold, without accepting it."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Sequence

from pydantic import BaseModel, ConfigDict, Field
import yaml

from metrickite import (
    AnalysisEngine,
    CompiledSemanticCatalog,
    DuckDBExecutor,
    SemanticEngineError,
    SessionStore,
    load_catalog_from_yaml,
    verify_relationship,
)


_Text = Annotated[str, Field(min_length=1)]
_Node = dict[str, Any]
_DECISION_LABELS = {"human": "用户确认口径（候选）", "host_agent": "宿主 Agent 选择口径（候选）"}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class _Changes(_Input):
    metrics: list[_Node] = Field(default_factory=list)
    relationships: list[_Node] = Field(default_factory=list)


class _Scope(_Input):
    name: _Text
    metrics: list[_Text] = Field(min_length=1)
    choice: _Text
    dimensions: list[_Text] = Field(default_factory=list)
    time_role: _Text | None = None
    time_dimension: _Text | None = None
    start_date: _Text | None = None
    end_date: _Text | None = None
    explicit_paths: dict[_Text, list[_Text]] = Field(default_factory=dict)


class _Pending(_Input):
    name: _Text
    reason: _Text


class _Record(_Input):
    draft_sha256: _Text
    discovery: list[_Text] = Field(min_length=1)
    changes: _Changes
    confirmed: list[_Scope] = Field(min_length=1)
    pending: list[_Pending]


def _unique_keys(pairs: list[tuple[str, Any]]) -> _Node:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate decision key: {key}")
        result[key] = value
    return result


def _append_context(node: _Node, note: str) -> None:
    context = node.get("ai_context", {})
    if isinstance(context, str):
        context = {"instructions": context}
    if not isinstance(context, dict) or not isinstance(context.get("instructions", ""), str):
        raise ValueError(f"Invalid ai_context for {node['name']}")
    instructions = "\n".join(filter(None, [context.get("instructions"), note]))
    node["ai_context"] = {**context, "instructions": instructions}


def _apply_changes(model: _Node, record: _Record, actor: str) -> None:
    # Preserve the location of existing dataset-local (pure Ossie) metrics.
    metrics = {
        metric["name"]: metric
        for parent in [model, *model["datasets"]]
        for metric in parent.get("metrics", [])
    }
    changed = set()
    for metric in record.changes.metrics:
        name = metric.get("name")
        if not isinstance(name, str) or not name.strip() or name in changed:
            raise ValueError("Each changed metric needs a distinct name.")
        changed.add(name)
        if name in metrics:
            metrics[name].clear()
            metrics[name].update(metric)
        else:
            model.setdefault("metrics", []).append(metric)
            metrics[name] = metric

    if record.changes.relationships:
        model.setdefault("relationships", []).extend(record.changes.relationships)

    scopes = [s.name for s in [*record.confirmed, *record.pending]]
    if len(set(scopes)) != len(scopes):
        raise ValueError("Scope names must be unique across confirmed and pending.")
    for scope in record.confirmed:
        if len(set(scope.metrics)) != len(scope.metrics):
            raise ValueError(f"Repeated metric in scope: {scope.name}")
        if bool(scope.time_dimension) != bool(scope.time_role):
            raise ValueError("Supply time_dimension and time_role together.")
        if (scope.start_date or scope.end_date) and not scope.time_role:
            raise ValueError("A date range needs an explicit time_role and time_dimension.")
        note = _DECISION_LABELS[actor] + " " + json.dumps(
            scope.model_dump(exclude_none=True), ensure_ascii=False, sort_keys=True
        )
        _append_context(model, note)
        for name in scope.metrics:
            if name not in metrics:
                raise ValueError(f"Unknown confirmed metric: {name}")
            _append_context(metrics[name], note)
    for pending in record.pending:
        _append_context(model, f"未决，不能交付「{pending.name}」 {pending.reason}")


def _check_relationships(
    catalog: CompiledSemanticCatalog, changes: _Changes, source: Path | None,
) -> dict[str, _Node]:
    if not changes.relationships:
        return {}
    if source is None:
        raise ValueError("Added relationships require --source.")

    # DuckDB names stay schema-qualified even if discovery used only one schema.
    is_db = source.is_file() and source.suffix.lower() in {".duckdb", ".db"}

    def table(dataset: str) -> str:
        return catalog.datasets[dataset].source if is_db else dataset

    evidence = {}
    for item in changes.relationships:
        rel = catalog.relationships[item["name"]]
        if not rel.description.strip():
            raise ValueError(f"Describe the business choice for relationship {rel.name}.")
        for other in catalog.join_graph[rel.from_dataset]:
            if other.name != rel.name and set(other.from_columns) == set(rel.from_columns):
                raise ValueError(f"Conflicting use of source keys: {rel.name}, {other.name}")

        check = verify_relationship(
            source, from_table=table(rel.from_dataset), from_columns=rel.from_columns,
            to_table=table(rel.to_dataset), to_columns=rel.to_columns,
        )
        if check["verification_status"] != "passed":
            raise ValueError(f"Unverified relationship {rel.name}: {check['reasons']}")
        if rel.cardinality == "one_to_one" and check["source_distinct"] != check["source_non_null_rows"]:
            raise ValueError(f"Source keys of {rel.name} are not unique.")
        evidence[rel.name] = check
    return evidence


def _check_scopes(engine: AnalysisEngine, record: _Record) -> list[_Node]:
    """Check actual paths. Return audit inputs only, never a verdict."""
    catalog = engine.catalog
    scopes = []
    for scope in record.confirmed:
        terms = {}
        for name in scope.metrics:
            metric = catalog.metrics[name]
            terms[name] = [s for s in metric.ai_context.synonyms if re.search(r"[\u3400-\u9fff]", s)]
            if not metric.description.strip() or not terms[name]:
                raise ValueError(f"{name} needs a description and Chinese ai_context.synonyms.")
        if scope.time_dimension:
            field = catalog.fields.get(scope.time_dimension)
            if not field or not field.is_time:
                raise ValueError(f"Expected a qualified time field: {scope.time_dimension}")
        time_args = scope.model_dump(
            include={"time_dimension", "start_date", "end_date"}, exclude_none=True,
        )
        try:
            plan = engine.explain_query(
                metrics=scope.metrics, dimensions=scope.dimensions,
                explicit_paths=scope.explicit_paths, **time_args,
            )
        except (TypeError, OverflowError) as exc:
            raise ValueError(f"Cannot plan scope {scope.name}: {exc}") from exc
        if not plan["ok"]:
            raise SemanticEngineError(
                plan["code"], plan["message"], repair_hint=plan.get("repair_hint", ""),
                candidates=plan.get("candidates"), expected=plan.get("expected"),
                received=plan.get("received"), details={"scope": scope.name},
            )
        scopes.append({
            "name": scope.name, "metrics": scope.metrics, "search_terms": terms,
            "dimension_combinations": [scope.dimensions] if scope.dimensions else [],
            "time_roles": [{"name": scope.time_role, **time_args}] if scope.time_role else [],
            "explicit_paths": scope.explicit_paths,
        })
    return scopes


def replay_confirmation(
    draft: Path, record: Path, output: Path, *, source: Path | None = None, actor: str = "human",
) -> _Node:
    """Apply named metric replacements and verified additions to a new candidate file."""
    if actor not in _DECISION_LABELS:
        raise ValueError(f"Unknown decision actor: {actor}")
    raw = draft.read_bytes()
    decisions = json.loads(record.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    json.dumps(decisions, ensure_ascii=False, allow_nan=False).encode("utf-8")
    request = _Record.model_validate(decisions)
    if hashlib.sha256(raw).hexdigest() != request.draft_sha256:
        raise ValueError("draft_sha256 mismatch. Review decisions against the original draft.")
    load_catalog_from_yaml(raw, strict_ossie=True)
    model = yaml.safe_load(raw)
    _apply_changes(model, request, actor)
    candidate = yaml.safe_dump(model, allow_unicode=True, sort_keys=False).encode("utf-8")
    catalog = load_catalog_from_yaml(candidate, strict_ossie=True)
    with TemporaryDirectory(prefix="metrickite_confirmation_") as tmp:
        scopes = _check_scopes(AnalysisEngine(catalog, DuckDBExecutor(None), SessionStore(tmp)), request)
    checks = _check_relationships(catalog, request.changes, source)
    # Exclusive creation also rejects aliases, symlinks and concurrent writers.
    with output.open("xb") as stream:
        stream.write(candidate)
    return {
        "ok": True, "stage": "candidate", "strict_ossie": True, "actor": actor,
        "draft_sha256": request.draft_sha256,
        "candidate_sha256": hashlib.sha256(candidate).hexdigest(),
        "catalog_version": catalog.version_hash,
        "relationship_checks": checks, "audit_request": {"scopes": scopes},
        "pending": [s.model_dump() for s in request.pending],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m metrickite.governance.confirmation", description=__doc__)
    parser.add_argument("--draft", type=Path, required=True, help="Original scaffold YAML.")
    parser.add_argument("--record", type=Path, required=True, help="Host/user decision JSON.")
    parser.add_argument("--output", type=Path, required=True, help="New candidate YAML. Must not exist.")
    parser.add_argument("--source", type=Path, help="Original datasource, required for new relationships.")
    parser.add_argument("--actor", choices=tuple(_DECISION_LABELS), default="human",
                        help="Who chose these definitions. Use host_agent for autonomous decisions.")
    args = parser.parse_args(argv)
    try:
        result = replay_confirmation(args.draft, args.record, args.output, source=args.source, actor=args.actor)
    except SemanticEngineError as exc:
        result = exc.to_dict()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        result = {"ok": False, "code": "CONFIRMATION_REPLAY_FAILED", "message": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
