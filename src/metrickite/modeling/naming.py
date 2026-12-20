"""Learn naming evidence for directed, single-column relationships."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from typing import Any


_Words = tuple[str, ...]
_TABLE_MARKERS = {"dim", "dimension", "fact", "fct", "tbl", "dwd", "dws", "ods", "ads"}
_KEY_SUFFIXES = {"id", "uid", "key", "pk", "fk", "ref"}
_ATTRIBUTE_SUFFIXES = {"price", "amount", "cost", "count", "quantity", "qty", "rate", "total"}


def _words(name: str) -> _Words:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return tuple(re.findall(r"[^\W_]+", name.casefold()))


def _table_entity(name: str) -> _Words:
    words = [word for word in _words(name) if word not in _TABLE_MARKERS]
    if words:
        last = words[-1]
        if last.endswith("ies") and len(last) > 4:
            words[-1] = last[:-3] + "y"
        elif last.endswith("s") and not last.endswith(("ss", "us", "is")) and len(last) > 3:
            words[-1] = last[:-1]
    return tuple(words)


def _prefix(columns: list[_Words], owner: _Words) -> _Words:
    # Require a majority, including unprefixed columns in the denominator.
    # A shorter prefix shared by more columns beats a repeated role or attribute.
    counts = Counter(words[:i] for words in columns for i in range(1, len(words)))
    if not counts:
        return ()
    best = max(counts, key=lambda p: (counts[p], len(p)))
    if counts[best] < 2 or counts[best] * 2 <= len(columns):
        return ()
    # e.g. v_vendor_id and v_vendor_name share the entity as well as the prefix.
    if owner and best[-len(owner):] == owner and all(
        len(words) == len(best) + 1 for words in columns if words[:len(best)] == best
    ):
        return best[:-len(owner)]
    return best


def _abbreviates(short: str, full: str) -> bool:
    if len(short) < 3 or len(short) >= len(full):
        return False
    consonants = full[:1] + re.sub("[aeiou]", "", full[1:])
    return full.startswith(short) or consonants.startswith(short)


def _entity_match(source: _Words, entity: _Words) -> tuple[int, str] | None:
    """Return the number of trailing words consumed, leaving the role intact."""
    if not source or not entity:
        return None
    if source[-len(entity):] == entity:
        return len(entity), "exact"
    if len(entity) > 1 and source[-1] == "".join(w[0] for w in entity):
        return 1, "initials"
    if source[-len(entity):-1] == entity[:-1] and (
        _abbreviates(source[-1], entity[-1]) or _abbreviates(entity[-1], source[-1])
    ):
        return len(entity), "abbreviation"
    return None


@dataclass(frozen=True)
class _Column:
    prefix: _Words
    stem: _Words
    suffix: str
    key: str | None


def _split_column(words: _Words, prefix: _Words, key: str | None) -> _Column:
    head = prefix if words[:len(prefix)] == prefix else ()
    body = words[len(head):]
    if not body or (len(words) == 1 and words[0] not in _KEY_SUFFIXES):
        return _Column(head, body, "", key)
    return _Column(head, body[:-1], body[-1], key)


def _declared_keys(constraints: dict[str, Any]) -> dict[str, str]:
    keys = {}
    for kind in ("unique_keys", "primary_keys"):
        for group in constraints.get(kind, []):
            if len(group) == 1:
                keys[group[0]] = "declared_" + kind.removesuffix("_keys")
            else:
                for name in group:
                    keys.setdefault(name, "composite_part")
    return keys


class NamingPatterns:
    """Index a profile once. Scores rank name matches, never verify a join."""

    def __init__(
        self,
        tables_by_name: dict[str, dict[str, Any]],
        declared_constraints: dict[str, dict[str, Any]],
    ) -> None:
        self._tables = {name: _table_entity(name) for name in tables_by_name}
        self._columns: dict[tuple[str, str], _Column] = {}
        self._suffix_owners: dict[str, set[str]] = defaultdict(set)
        self._declared_suffixes: set[str] = set()
        self._targets: dict[tuple[_Words, str], set[str]] = defaultdict(set)

        for table, info in tables_by_name.items():
            declared = _declared_keys(declared_constraints.get(table, {}))
            names = {col["name"]: _words(col["name"]) for col in info["columns"]}
            owner = self._tables[table]
            prefix = _prefix(list(names.values()), owner)
            # A lone declared key can still echo the table name, even
            # without sibling columns to corroborate its prefix.
            if len(names) == 1 and declared and owner:
                stem = next(iter(names.values()))[:-1]
                if stem[-len(owner):] == owner:
                    prefix = stem[:-len(owner)]
            for name, words in names.items():
                key = declared.get(name, "undeclared_alternative" if declared else None)
                col = _split_column(words, prefix, key)
                self._columns[table, name] = col
                # Repetition across distinct owners is stronger than many
                # attributes with a common ending in just one wide table.
                if not col.suffix or key in ("composite_part", "undeclared_alternative"):
                    continue
                if not key and col.suffix in _ATTRIBUTE_SUFFIXES:
                    continue
                if key:
                    self._declared_suffixes.add(col.suffix)
                if key or _entity_match(owner, col.stem) or (not col.stem and col.suffix in _KEY_SUFFIXES):
                    self._suffix_owners[col.suffix].add(table)
                    self._targets[col.stem or owner, col.suffix].add(table)

        self._self_named = {
            table for suffix, tables in self._suffix_owners.items()
            if self._suffix_basis(suffix)
            for table in tables
        }

    def _suffix_basis(self, suffix: str) -> str | None:
        if suffix in self._declared_suffixes:
            return "declared_key"
        if len(self._suffix_owners.get(suffix, ())) >= 2:
            return "repeated_across_tables"
        if suffix in _KEY_SUFFIXES:
            return "conventional"
        return None

    def match(
        self, from_table: str, from_column: str, to_table: str, to_column: str
    ) -> dict[str, Any]:
        """Describe agreement and conflicts independently of value overlap and SQL."""
        source = self._columns[from_table, from_column]
        target = self._columns[to_table, to_column]
        owner = self._tables[to_table]
        entity = target.stem or owner
        conflicts = []
        role = None
        evidence: dict[str, Any] = {
            "source_prefix": "_".join(source.prefix) or None,
            "target_prefix": "_".join(target.prefix) or None,
            "source_suffix": source.suffix,
            "target_suffix": target.suffix,
            "target_key": target.key,
            "entity": "_".join(entity) or None,
            "suffix_tables": len(self._suffix_owners.get(target.suffix, ())),
        }
        if target.key in ("composite_part", "undeclared_alternative"):
            conflicts.append(target.key)

        # Only expand a column through the table name when the two agree.
        # For example, a vendor key on a parts table does not identify a part.
        matched = _entity_match(source.stem, entity)
        agrees_with_table = _entity_match(owner, entity)
        if not target.key and not agrees_with_table and to_table in self._self_named:
            conflicts.append("target_entity_mismatch")
        if owner != entity and agrees_with_table:
            matched = _entity_match(source.stem, owner) or matched
            if len(entity) == 1 and len(owner) > 1:
                # A qualified abbreviation can disambiguate keys like
                # supplier_region.r_region_id and buyer_region.b_region_id.
                qualified = "".join(w[0] for w in owner[:-1]) + entity[0]
                if source.stem and source.stem[-1] == qualified:
                    matched = 1, "qualified_abbreviation"

        if not source.stem or not entity or not any(
            len(w) >= 2 and w.isalpha() and w not in _KEY_SUFFIXES for w in entity
        ):
            conflicts.append("insufficient_entity")
        elif not matched:
            conflicts.append("entity_mismatch")
        else:
            consumed, kind = matched
            role = "_".join(source.stem[:-consumed]) or None
            evidence["source_entity"] = "_".join(source.stem[-consumed:])
            evidence["entity_match"] = kind

        basis = self._suffix_basis(target.suffix)
        if basis:
            evidence["suffix_basis"] = basis
        else:
            conflicts.append("unproven_key_suffix" if target.suffix else "missing_key_suffix")

        if source.suffix == target.suffix and target.suffix:
            evidence["suffix_match"] = "same"
        elif source.suffix in {"fk", "ref"} and (
            target.suffix in {"pk", "id", "key"} or target.key == "declared_primary"
        ):
            evidence["suffix_match"] = "reference"
        elif source.suffix != target.suffix:
            conflicts.append("key_suffix_mismatch")

        score = 0.0
        if not conflicts:
            score = 0.95 if evidence["entity_match"] == "exact" else 0.85
            alternatives = self._targets.get((entity, target.suffix), set())
            if len(alternatives) > 1 and evidence["source_entity"] == evidence["entity"]:
                evidence["competing_tables"] = sorted(alternatives)
                conflicts.append("ambiguous_target")
        return {
            "score": score,
            "role": role,
            "evidence": evidence,
            "conflicts": conflicts,
            "needs_review": bool(conflicts),
        }
