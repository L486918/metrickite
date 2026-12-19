"""YAML single-file and multi-file directory loading entry points."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml
from yaml import YAMLError

from metrickite.errors import SemanticValidationError
from metrickite.semantic.catalog import CompiledSemanticCatalog
from metrickite.semantic.ossie_validator import (
    METRICKITE_EXT_VERSION,
    METRICKITE_VENDOR_NAME,
    OSSIE_SPEC_VERSION,
)
from metrickite.semantic.schema import normalize_node_extensions, unwrap_semantic_model_envelope
from metrickite.semantic.validator import validate_and_compile


_STRICT_TOP_LEVEL_KEYS = {
    "version",
    "name",
    "description",
    "ai_context",
    "datasets",
    "relationships",
    "metrics",
    "nonportable_extensions",
}
_COMPAT_TOP_LEVEL_KEYS = _STRICT_TOP_LEVEL_KEYS | {
    "custom_extensions",
    "semantic_model",
}


def load_catalog_from_yaml(
    raw_yaml: str | bytes, *, strict_ossie: bool = False
) -> CompiledSemanticCatalog:
    """Parse raw YAML text/bytes, run static validation gates, and return frozen catalog."""
    raw_bytes = raw_yaml.encode("utf-8") if isinstance(raw_yaml, str) else raw_yaml
    version_hash = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()[:16]}"

    try:
        parsed = yaml.safe_load(raw_bytes)
    except YAMLError as exc:
        raise SemanticValidationError(
            code="YAML_PARSE_ERROR",
            message=f"Failed to parse semantic YAML: {exc}",
            repair_hint="Fix YAML syntax errors before loading the semantic catalog.",
        ) from exc

    return validate_and_compile(
        parsed, version_hash=version_hash, strict_ossie=strict_ossie
    )


def _merge_ai_context_fragment(
    raw_ai: Any,
    rel_posix: str,
    instructions: list[str],
    synonyms: list[str],
    examples: list[str],
) -> None:
    if raw_ai is None:
        return
    if isinstance(raw_ai, str):
        text = raw_ai.strip()
        if text:
            instructions.append(text)
        return
    if isinstance(raw_ai, dict):
        if raw_ai.get("instructions"):
            instructions.append(str(raw_ai["instructions"]).strip())
        if isinstance(raw_ai.get("synonyms"), list):
            synonyms.extend(str(s) for s in raw_ai["synonyms"])
        if isinstance(raw_ai.get("examples"), list):
            examples.extend(str(e) for e in raw_ai["examples"])
        return
    raise SemanticValidationError(
        code="SCHEMA_VALIDATION_FAILED",
        message=f"Invalid 'ai_context' in '{rel_posix}': expected string or object.",
        received=type(raw_ai).__name__,
        repair_hint="Define ai_context as a string or mapping with instructions/synonyms/examples.",
    )


def _merge_root_extensions_fragment(
    doc: dict[str, Any],
    rel_posix: str,
    *,
    strict_ossie: bool,
    seen_dialect: str | None,
    seen_ext_v: str | None,
    mk_data: dict[str, Any],
    playbook: list[str],
    requires: list[str],
    foreign_extensions: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    if not strict_ossie:
        normalize_node_extensions(doc, f"model in '{rel_posix}'")

    exts = doc.get("nonportable_extensions")
    if exts is None:
        return seen_dialect, seen_ext_v
    if not isinstance(exts, list):
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message=f"'nonportable_extensions' in '{rel_posix}' must be a list.",
            received=type(exts).__name__,
            repair_hint="Provide nonportable_extensions as a list of {vendor_name, data} entries.",
        )

    mk_count_in_file = 0
    for item in exts:
        if not isinstance(item, dict):
            raise SemanticValidationError(
                code="SCHEMA_VALIDATION_FAILED",
                message=f"Extension entry in '{rel_posix}' must be an object with vendor_name and data.",
                received=type(item).__name__,
                repair_hint="Use {vendor_name: '...', data: {...}} entries inside nonportable_extensions.",
            )
        vendor = item.get("vendor_name")
        if isinstance(vendor, str) and vendor.strip().upper() == METRICKITE_VENDOR_NAME:
            mk_count_in_file += 1
            if mk_count_in_file > 1:
                raise SemanticValidationError(
                    code="DUPLICATE_VENDOR_EXTENSION",
                    message=f"Multiple '{METRICKITE_VENDOR_NAME}' extensions in '{rel_posix}'.",
                    repair_hint=f"Keep at most one '{METRICKITE_VENDOR_NAME}' entry per file.",
                )
            data = item.get("data")
            if not isinstance(data, dict):
                raise SemanticValidationError(
                    code="SCHEMA_VALIDATION_FAILED",
                    message=f"'{METRICKITE_VENDOR_NAME}' extension data in '{rel_posix}' must be a dict.",
                    received=type(data).__name__,
                    repair_hint="Ensure nonportable_extensions[].data is a mapping/object.",
                )
            if "v" in data and data["v"] is not None:
                v_str = str(data["v"])
                if seen_ext_v is not None and v_str != seen_ext_v:
                    raise SemanticValidationError(
                        code="CONFLICTING_MODEL_METADATA",
                        message=(
                            f"Conflicting METRICKITE extension version 'v' in '{rel_posix}': "
                            f"'{v_str}' vs '{seen_ext_v}'."
                        ),
                        expected=seen_ext_v,
                        received=v_str,
                        repair_hint="Keep METRICKITE extension 'v' consistent across split model files.",
                    )
                seen_ext_v = v_str
                mk_data["v"] = data["v"]

            if "dialect" in data and data["dialect"]:
                d_str = str(data["dialect"])
                if seen_dialect is not None and d_str != seen_dialect:
                    raise SemanticValidationError(
                        code="CONFLICTING_MODEL_METADATA",
                        message=(
                            f"Conflicting dialect in '{rel_posix}': "
                            f"'{d_str}' vs '{seen_dialect}'."
                        ),
                        expected=seen_dialect,
                        received=d_str,
                        repair_hint="Keep METRICKITE extension dialect consistent across model files.",
                    )
                seen_dialect = d_str

            for k, v in data.items():
                if k == "playbook" and isinstance(v, list):
                    playbook.extend(str(step) for step in v)
                elif k == "requires" and isinstance(v, list):
                    requires.extend(str(req) for req in v)
                elif k not in ("v", "dialect"):
                    mk_data[k] = v
        else:
            foreign_extensions.append(item)

    return seen_dialect, seen_ext_v


def load_catalog(
    yaml_path: str | Path, *, strict_ossie: bool = False
) -> CompiledSemanticCatalog:
    """Load and validate an Apache Ossie YAML file or directory of split YAML files."""
    path = Path(yaml_path)
    if path.is_file():
        return load_catalog_from_yaml(path.read_bytes(), strict_ossie=strict_ossie)

    if path.is_dir():
        yaml_files = sorted(
            [
                p
                for p in path.rglob("*")
                if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
            ],
            key=lambda p: p.relative_to(path).as_posix(),
        )
        if not yaml_files:
            raise SemanticValidationError(
                code="EMPTY_MODEL_DIRECTORY",
                message=f"No .yaml or .yml semantic model files found under directory: {path}",
                received=str(path),
                repair_hint="Add at least one Apache Ossie YAML file to the model directory.",
            )

        hasher = hashlib.sha256()
        merged: dict[str, Any] = {
            "datasets": [],
            "relationships": [],
            "metrics": [],
        }
        seen_version: Any = None
        seen_name: str | None = None
        seen_dialect: str | None = None
        seen_ext_v: str | None = None
        descriptions: list[str] = []
        ai_instructions: list[str] = []
        ai_synonyms: list[str] = []
        ai_examples: list[str] = []
        mk_data: dict[str, Any] = {}
        playbook: list[str] = []
        requires: list[str] = []
        foreign_extensions: list[dict[str, Any]] = []
        has_mk_ext = False

        allowed_top_keys = _STRICT_TOP_LEVEL_KEYS if strict_ossie else _COMPAT_TOP_LEVEL_KEYS

        for file_path in yaml_files:
            rel_posix = file_path.relative_to(path).as_posix()
            raw_bytes = file_path.read_bytes()
            hasher.update(rel_posix.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(raw_bytes)
            hasher.update(b"\x00")

            try:
                doc = yaml.safe_load(raw_bytes)
            except YAMLError as exc:
                raise SemanticValidationError(
                    code="YAML_PARSE_ERROR",
                    message=f"Failed to parse semantic YAML '{rel_posix}': {exc}",
                    received=rel_posix,
                    repair_hint=f"Fix YAML syntax errors in '{rel_posix}'.",
                ) from exc

            if doc is None:
                continue
            if not isinstance(doc, dict):
                raise SemanticValidationError(
                    code="INVALID_YAML_ROOT",
                    message=f"Semantic YAML '{rel_posix}' root must be a mapping/object.",
                    expected="dict",
                    received=type(doc).__name__,
                    repair_hint=f"Ensure '{rel_posix}' has a top-level YAML mapping.",
                )

            extra_keys = set(doc.keys()) - allowed_top_keys
            if extra_keys:
                code = "OSSIE_SCHEMA_VALIDATION_FAILED" if strict_ossie else "SCHEMA_VALIDATION_FAILED"
                raise SemanticValidationError(
                    code=code,
                    message=f"Unknown top-level keys {sorted(extra_keys)} in '{rel_posix}'.",
                    received=sorted(extra_keys),
                    repair_hint="Use valid Apache Ossie v0.3.0 top-level keys only.",
                )

            if not strict_ossie:
                doc = unwrap_semantic_model_envelope(dict(doc))

            if "version" in doc and doc["version"] is not None:
                if seen_version is not None and str(doc["version"]) != str(seen_version):
                    raise SemanticValidationError(
                        code="CONFLICTING_MODEL_METADATA",
                        message=(
                            f"Conflicting model version in '{rel_posix}': "
                            f"'{doc['version']}' vs '{seen_version}'."
                        ),
                        expected=str(seen_version),
                        received=str(doc["version"]),
                        repair_hint="Use consistent version metadata across split model YAML files.",
                    )
                seen_version = doc["version"]

            if "name" in doc and doc["name"]:
                if seen_name is not None and str(doc["name"]) != str(seen_name):
                    raise SemanticValidationError(
                        code="CONFLICTING_MODEL_METADATA",
                        message=(
                            f"Conflicting model name in '{rel_posix}': "
                            f"'{doc['name']}' vs '{seen_name}'."
                        ),
                        expected=seen_name,
                        received=str(doc["name"]),
                        repair_hint="Use consistent model name metadata across split model YAML files.",
                    )
                seen_name = str(doc["name"])

            if doc.get("description"):
                descriptions.append(str(doc["description"]).strip())

            _merge_ai_context_fragment(
                doc.get("ai_context"),
                rel_posix,
                ai_instructions,
                ai_synonyms,
                ai_examples,
            )

            before_mk = dict(mk_data)
            before_pb_len = len(playbook)
            before_req_len = len(requires)
            before_dialect = seen_dialect
            before_ext_v = seen_ext_v
            seen_dialect, seen_ext_v = _merge_root_extensions_fragment(
                doc,
                rel_posix,
                strict_ossie=strict_ossie,
                seen_dialect=seen_dialect,
                seen_ext_v=seen_ext_v,
                mk_data=mk_data,
                playbook=playbook,
                requires=requires,
                foreign_extensions=foreign_extensions,
            )
            if (
                mk_data != before_mk
                or len(playbook) != before_pb_len
                or len(requires) != before_req_len
                or seen_dialect != before_dialect
                or seen_ext_v != before_ext_v
                or any(
                    isinstance(e, dict)
                    and str(e.get("vendor_name", "")).strip().upper() == METRICKITE_VENDOR_NAME
                    for e in (doc.get("nonportable_extensions") or [])
                )
            ):
                has_mk_ext = True

            for key in ("datasets", "relationships", "metrics"):
                if key in doc and doc[key] is not None:
                    if not isinstance(doc[key], list):
                        raise SemanticValidationError(
                            code="SCHEMA_VALIDATION_FAILED",
                            message=f"'{key}' in '{rel_posix}' must be a list.",
                            received=type(doc[key]).__name__,
                            repair_hint=f"Ensure '{key}' is a YAML list in '{rel_posix}'.",
                        )
                    merged[key].extend(doc[key])

        merged["version"] = str(seen_version) if seen_version is not None else OSSIE_SPEC_VERSION
        merged["name"] = seen_name or path.name
        if descriptions:
            merged["description"] = "\n".join(dict.fromkeys(descriptions))

        if ai_instructions or ai_synonyms or ai_examples:
            ai_obj: dict[str, Any] = {}
            if ai_instructions:
                ai_obj["instructions"] = "\n".join(dict.fromkeys(ai_instructions))
            if ai_synonyms:
                ai_obj["synonyms"] = list(dict.fromkeys(ai_synonyms))
            if ai_examples:
                ai_obj["examples"] = list(dict.fromkeys(ai_examples))
            merged["ai_context"] = ai_obj

        combined_exts: list[dict[str, Any]] = []
        if has_mk_ext:
            mk_payload = dict(mk_data)
            mk_payload.setdefault("v", seen_ext_v or METRICKITE_EXT_VERSION)
            if seen_dialect:
                mk_payload["dialect"] = seen_dialect
            if playbook:
                mk_payload["playbook"] = list(dict.fromkeys(playbook))
            if requires:
                mk_payload["requires"] = list(dict.fromkeys(requires))
            combined_exts.append({"vendor_name": METRICKITE_VENDOR_NAME, "data": mk_payload})
        combined_exts.extend(foreign_extensions)
        if combined_exts:
            merged["nonportable_extensions"] = combined_exts

        version_hash = f"sha256:{hasher.hexdigest()[:16]}"
        return validate_and_compile(
            merged, version_hash=version_hash, strict_ossie=strict_ossie
        )

    raise SemanticValidationError(
        code="MODEL_FILE_NOT_FOUND",
        message=f"Semantic model path not found: {path}",
        received=str(path),
        repair_hint="Verify the path to the Apache Ossie YAML file or directory.",
    )
