"""Immutable compiled semantic catalog snapshot, search index, and dynamic recommendations."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping

from sqlglot import exp

from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    OSSIE_SPEC_VERSION,
)
from metrickite.semantic.schema import (
    AiContextInfo,
    MetricFilterDef,
    RatioComponents,
    VendorExtension,
)
from metrickite.semantic.time_grain import (
    effective_allowed_calendar_grains,
    finest_grain_rank,
    is_grain_allowed,
    parse_time_grain,
)


@dataclass(frozen=True)
class CompiledField:
    dataset: str
    name: str
    qualified_name: str
    expression: str
    ast: exp.Expression
    data_type: str
    ossie_datatype: str
    label: str
    description: str
    is_dimension: bool
    is_time: bool
    synonyms: tuple[str, ...]
    ai_context: AiContextInfo = AiContextInfo()
    foreign_extensions: tuple[VendorExtension, ...] = ()


@dataclass(frozen=True)
class CompiledDataset:
    name: str
    source: str
    description: str
    kind: Literal["fact", "dim"]
    layer: str
    domain: str
    tags: tuple[str, ...]
    primary_key: tuple[str, ...]
    unique_keys: tuple[tuple[str, ...], ...]
    default_time: str | None
    time_column_type: Literal["date", "timestamp", "string"] | None
    partition_key: str | None
    partition_format: str | None
    min_grain: str | None
    allowed_grains: tuple[str, ...]
    time_policy_mode: Literal["required", "optional", "none"]
    max_range_days: int | None
    fields: Mapping[str, CompiledField]
    ai_context: AiContextInfo = AiContextInfo()
    foreign_extensions: tuple[VendorExtension, ...] = ()


@dataclass(frozen=True)
class CompiledRelationship:
    name: str
    from_dataset: str
    to_dataset: str
    from_columns: tuple[str, ...]
    to_columns: tuple[str, ...]
    cardinality: Literal["many_to_one", "one_to_one"]
    description: str
    ai_context: AiContextInfo = AiContextInfo()
    foreign_extensions: tuple[VendorExtension, ...] = ()


@dataclass(frozen=True)
class CompiledMetric:
    name: str
    description: str
    expression_raw: str
    ast: exp.Expression
    metric_type: Literal["base", "derived"]
    root_dataset: str | None
    additivity: Literal["additive", "semi_additive", "non_additive"]
    enforce_pk_grain: bool
    ossie_datatype: str
    unit: str
    zero_division: Literal["null", "error"]
    ratio_components: RatioComponents | None
    filters: tuple[MetricFilterDef, ...]
    tags: tuple[str, ...]
    synonyms: tuple[str, ...]
    guardrails: tuple[str, ...]
    direct_dependencies: tuple[str, ...]
    declared_ext_version: str | None = None
    required_capabilities: tuple[str, ...] = ()
    ai_context: AiContextInfo = AiContextInfo()
    foreign_extensions: tuple[VendorExtension, ...] = ()


@dataclass(frozen=True)
class MetricSearchDoc:
    name: str
    description: str
    metric_type: Literal["base", "derived"]
    additivity: Literal["additive", "semi_additive", "non_additive"]
    unit: str
    root_datasets: tuple[str, ...]
    layers: tuple[str, ...]
    tags: tuple[str, ...]
    synonyms: tuple[str, ...]
    guardrails: tuple[str, ...]
    reachable_dimensions: tuple[str, ...]
    ai_instructions: str = ""
    ai_examples: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompiledSemanticCatalog:
    """Frozen in-memory semantic catalog snapshot produced after static validation."""

    model_name: str
    model_version: str
    version_hash: str
    dialect: str
    datasets: Mapping[str, CompiledDataset]
    fields: Mapping[str, CompiledField]
    metrics: Mapping[str, CompiledMetric]
    relationships: Mapping[str, CompiledRelationship]
    join_graph: Mapping[str, tuple[CompiledRelationship, ...]]
    path_cache: Mapping[tuple[str, str], tuple[tuple[CompiledRelationship, ...], ...]]
    resolved_base_metrics: Mapping[str, tuple[str, ...]]
    metric_root_datasets: Mapping[str, tuple[str, ...]]
    dataset_reachable_dimensions: Mapping[str, tuple[str, ...]]
    metric_reachable_dimensions: Mapping[str, tuple[str, ...]]
    search_docs: tuple[MetricSearchDoc, ...]
    playbook: tuple[str, ...] = ()
    ossie_spec_version: str = OSSIE_SPEC_VERSION
    metrickite_ext_version: str = METRICKITE_EXT_VERSION
    ai_context: AiContextInfo = AiContextInfo()
    foreign_extensions: tuple[VendorExtension, ...] = ()

    def search_metrics(
        self, query: str, layer: str | None = None, tag: str | None = None
    ) -> list[MetricSearchDoc]:
        """Search metrics by keyword/synonym overlap, optionally filtered by layer or tag."""
        normalized = query.strip().lower()
        tokens = [tok for tok in normalized.replace("_", " ").split() if tok]
        layer_filter = layer.strip().lower() if layer else None
        tag_filter = tag.strip().lower() if tag else None

        scored: list[tuple[int, MetricSearchDoc]] = []
        for doc in self.search_docs:
            if layer_filter and layer_filter not in {l.lower() for l in doc.layers if l}:
                continue
            if tag_filter and tag_filter not in {t.lower() for t in doc.tags if t}:
                continue

            if not normalized:
                scored.append((1, doc))
                continue

            haystack_parts = [
                doc.name.lower(),
                doc.description.lower(),
                doc.ai_instructions.lower(),
                *(ex.lower() for ex in doc.ai_examples),
                *(s.lower() for s in doc.synonyms),
                *(t.lower() for t in doc.tags),
                *(g.lower() for g in doc.guardrails),
                *(d.lower() for d in doc.reachable_dimensions),
            ]
            haystack = " ".join(haystack_parts)

            score = 0
            if normalized == doc.name.lower():
                score += 100
            elif normalized in doc.name.lower():
                score += 50
            if any(normalized == syn.lower() for syn in doc.synonyms):
                score += 80
            elif any(normalized in syn.lower() for syn in doc.synonyms):
                score += 40
            if normalized in doc.description.lower():
                score += 25
            if doc.ai_instructions and normalized in doc.ai_instructions.lower():
                score += 20
            if any(normalized in ex.lower() for ex in doc.ai_examples):
                score += 15

            for tok in tokens:
                if tok in doc.name.lower():
                    score += 20
                if any(tok in syn.lower() for syn in doc.synonyms):
                    score += 15
                if tok in haystack:
                    score += 5

            if score > 0:
                scored.append((score, doc))

        scored.sort(key=lambda item: (-item[0], item[1].name))
        return [doc for _, doc in scored]

    def metric_allowed_grains(self, metric_name: str) -> tuple[str, ...]:
        """Return effective allowed calendar/interval grains across a metric's root datasets."""
        roots = self.metric_root_datasets.get(metric_name, ())
        if not roots:
            return ()
        per_root: list[set[str]] = []
        for r in roots:
            ds = self.datasets[r]
            per_root.append(set(effective_allowed_calendar_grains(ds.allowed_grains, ds.min_grain)))
        common = set.intersection(*per_root) if per_root else set()
        return tuple(sorted(common))

    def is_metric_rollable(self, metric_name: str) -> bool:
        """Return True if a metric can safely aggregate across dimensions and time ranges."""
        m = self.metrics[metric_name]
        if m.metric_type == "base":
            return m.additivity == "additive"
        return all(self.metrics[b].additivity == "additive" for b in self.resolved_base_metrics[metric_name])

    def suggest_alternative_metrics(
        self,
        metric_name: str,
        *,
        required_grain: str | None = None,
        require_rollable: bool = False,
        require_breakdown_capable: bool = False,
        limit: int = 5,
    ) -> list[str]:
        """Dynamically rank alternative metrics in the current catalog without domain hardcoding."""
        src = self.metrics.get(metric_name)
        if src is None:
            return []

        src_tokens = _tokenize(metric_name, src.description, *src.synonyms, *src.tags)
        src_dims = set(self.metric_reachable_dimensions.get(metric_name, ()))
        parsed_req = parse_time_grain(required_grain) if required_grain else None

        candidates: list[tuple[int, int, str]] = []
        for name, cand in self.metrics.items():
            if name == metric_name:
                continue

            if require_rollable and not self.is_metric_rollable(name):
                continue

            if require_breakdown_capable and cand.additivity != "additive" and cand.ratio_components is None:
                continue

            roots = self.metric_root_datasets.get(name, ())
            if parsed_req is not None:
                if not all(
                    is_grain_allowed(
                        parsed_req,
                        allowed_grains=self.datasets[r].allowed_grains,
                        min_grain=self.datasets[r].min_grain,
                    )
                    for r in roots
                ):
                    continue

            score = 0
            if src.unit and cand.unit and src.unit.lower() == cand.unit.lower():
                score += 40
            if src.unit == "ratio" and cand.ratio_components is not None:
                score += 25
            if cand.metric_type == "derived" and cand.ratio_components is not None:
                score += 10
            if cand.additivity == "additive":
                score += 8

            cand_tokens = _tokenize(name, cand.description, *cand.synonyms, *cand.tags)
            overlap = len(src_tokens & cand_tokens)
            score += overlap * 15

            cand_dims = set(self.metric_reachable_dimensions.get(name, ()))
            if len(cand_dims) > len(src_dims):
                score += 5

            grain_rank = max(
                (
                    finest_grain_rank(self.datasets[r].allowed_grains, self.datasets[r].min_grain)
                    for r in roots
                ),
                default=999,
            )
            candidates.append((score, -grain_rank, name))

        candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [name for _, _, name in candidates[:limit]]


def _tokenize(*parts: str) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        cleaned = part.lower().replace("_", " ").replace("-", " ")
        for tok in cleaned.split():
            if len(tok) >= 2:
                tokens.add(tok)
    return tokens


def freeze_mapping(mapping: dict) -> MappingProxyType:
    """Return an immutable read-only view of a dict."""
    return MappingProxyType(dict(mapping))
