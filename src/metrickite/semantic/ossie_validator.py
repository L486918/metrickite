"""Apache Ossie v0.3.0 JSON Schema validator and METRICKITE vendor extension envelope gate."""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from typing import Any, Sequence, TypeVar

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

from metrickite.errors import SemanticValidationError


OSSIE_SPEC_VERSION = "0.3.0"
METRICKITE_VENDOR_NAME = "METRICKITE"
METRICKITE_EXT_VERSION = "1.0"
METRICKITE_EXT_MAJOR = 1
METRICKITE_EXT_MAX_MINOR = 0

SUPPORTED_EXTENSION_KEYS: frozenset[str] = frozenset(
    {
        "dialect",
        "owner",
        "playbook",
        "kind",
        "layer",
        "domain",
        "tags",
        "default_time",
        "time_column_type",
        "partition_key",
        "partition_format",
        "min_grain",
        "allowed_grains",
        "time_policy",
        "is_dimension",
        "synonyms",
        "cardinality",
        "metric_type",
        "root_dataset",
        "additivity",
        "unit",
        "zero_division",
        "ratio_components",
        "filters",
        "guardrails",
    }
)

_EXT_VERSION_RE = re.compile(r"^(\d+)\.(\d+)$")
_SCHEMA_PATH = Path(__file__).with_name("ossie_schema.json")

TModel = TypeVar("TModel", bound=BaseModel)


@lru_cache(maxsize=1)
def _load_ossie_validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _check_json_safe_payload(value: Any, path: str, violations: list[str]) -> None:
    """Validate that `nonportable_extensions[].data` contains strict JSON-safe scalars."""
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            violations.append(f"{path}: non-finite float '{value}' is not valid JSON.")
        return
    if isinstance(value, (date, datetime)):
        violations.append(
            f"{path}: unquoted YAML date/timestamp '{value.isoformat()}' is not JSON-safe; quote it as a string."
        )
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _check_json_safe_payload(item, f"{path}[{idx}]", violations)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                violations.append(f"{path}: dict key '{k}' must be a string.")
                continue
            _check_json_safe_payload(v, f"{path}.{k}", violations)
        return
    violations.append(f"{path}: unsupported non-JSON type '{type(value).__name__}'.")


def _collect_extension_json_errors(raw_data: Any) -> list[str]:
    violations: list[str] = []

    def _scan_list(exts: Any, prefix: str) -> None:
        if not isinstance(exts, list):
            return
        for idx, item in enumerate(exts):
            if isinstance(item, dict) and "data" in item:
                _check_json_safe_payload(item["data"], f"{prefix}.nonportable_extensions[{idx}].data", violations)

    if not isinstance(raw_data, dict):
        return violations

    _scan_list(raw_data.get("nonportable_extensions"), "root")
    for d_idx, ds in enumerate(raw_data.get("datasets") or []):
        if not isinstance(ds, dict):
            continue
        _scan_list(ds.get("nonportable_extensions"), f"datasets[{d_idx}]")
        for f_idx, fld in enumerate(ds.get("fields") or []):
            if isinstance(fld, dict):
                _scan_list(fld.get("nonportable_extensions"), f"datasets[{d_idx}].fields[{f_idx}]")
        for m_idx, met in enumerate(ds.get("metrics") or []):
            if isinstance(met, dict):
                _scan_list(met.get("nonportable_extensions"), f"datasets[{d_idx}].metrics[{m_idx}]")
    for r_idx, rel in enumerate(raw_data.get("relationships") or []):
        if isinstance(rel, dict):
            _scan_list(rel.get("nonportable_extensions"), f"relationships[{r_idx}]")
    for m_idx, met in enumerate(raw_data.get("metrics") or []):
        if isinstance(met, dict):
            _scan_list(met.get("nonportable_extensions"), f"metrics[{m_idx}]")
    return violations


def validate_ossie_schema(raw_data: Any) -> None:
    """Validate raw document strictly against Apache Ossie v0.3.0 JSON Schema and JSON-safety rules."""
    validator = _load_ossie_validator()
    schema_errors = sorted(validator.iter_errors(raw_data), key=lambda err: [str(p) for p in err.path])
    formatted_errors: list[dict[str, Any]] = [
        {
            "path": ".".join(str(p) for p in err.path) or "<root>",
            "message": err.message,
        }
        for err in schema_errors
    ]

    json_violations = _collect_extension_json_errors(raw_data)
    for violation in json_violations:
        formatted_errors.append({"path": "nonportable_extensions", "message": violation})

    if formatted_errors:
        summary = "; ".join(f"{e['path']}: {e['message']}" for e in formatted_errors[:5])
        raise SemanticValidationError(
            code="OSSIE_SCHEMA_VALIDATION_FAILED",
            message=f"Apache Ossie v{OSSIE_SPEC_VERSION} JSON Schema validation failed: {summary}",
            details={"errors": formatted_errors},
            repair_hint=(
                "Ensure the document conforms to Apache Ossie v0.3.0 schema "
                "(expression objects, nonportable_extensions [{vendor_name, data}], valid datatype/cardinality enums)."
            ),
        )


def extract_metrickite_extension(
    extensions: Sequence[Any],
    model_cls: type[TModel],
    object_label: str,
) -> tuple[TModel, tuple[Any, ...], str | None, tuple[str, ...]]:
    """Separate METRICKITE extension from foreign vendor blocks, enforce v/requires gates, and validate."""
    mk_entries: list[Any] = []
    foreign_entries: list[Any] = []

    for ext in extensions:
        vendor = getattr(ext, "vendor_name", "")
        if isinstance(vendor, str) and vendor.strip().upper() == METRICKITE_VENDOR_NAME:
            mk_entries.append(ext)
        else:
            foreign_entries.append(ext)

    if len(mk_entries) > 1:
        raise SemanticValidationError(
            code="DUPLICATE_VENDOR_EXTENSION",
            message=(
                f"Multiple '{METRICKITE_VENDOR_NAME}' entries found in nonportable_extensions on {object_label}."
            ),
            received=[getattr(e, "vendor_name", None) for e in mk_entries],
            repair_hint=f"Merge all '{METRICKITE_VENDOR_NAME}' extension keys into a single entry on {object_label}.",
        )

    if not mk_entries:
        return model_cls(), tuple(foreign_entries), None, ()

    raw_payload = dict(getattr(mk_entries[0], "data", {}) or {})
    declared_v: str = METRICKITE_EXT_VERSION
    if "v" in raw_payload:
        raw_v = raw_payload["v"]
        if not isinstance(raw_v, str) or not _EXT_VERSION_RE.match(raw_v.strip()):
            raise SemanticValidationError(
                code="INVALID_EXTENSION_VERSION",
                message=(
                    f"Invalid METRICKITE extension version 'v' on {object_label}: {raw_v!r}. "
                    "Expected '<major>.<minor>' string such as '1.0'."
                ),
                expected="string matching '<major>.<minor>'",
                received=raw_v,
                repair_hint="Set data.v to a semantic version string such as '1.0'.",
            )
        match = _EXT_VERSION_RE.match(raw_v.strip())
        assert match is not None
        major, minor = int(match.group(1)), int(match.group(2))
        if major != METRICKITE_EXT_MAJOR or minor > METRICKITE_EXT_MAX_MINOR:
            raise SemanticValidationError(
                code="UNSUPPORTED_EXTENSION_VERSION",
                message=(
                    f"METRICKITE extension version '{raw_v}' on {object_label} is not supported by "
                    f"engine version '{METRICKITE_EXT_VERSION}'."
                ),
                expected=f"<= {METRICKITE_EXT_VERSION}",
                received=raw_v,
                repair_hint=f"Upgrade MetricKite engine or target extension version <= '{METRICKITE_EXT_VERSION}'.",
            )
        declared_v = raw_v.strip()

    requires_tuple: tuple[str, ...] = ()
    if "requires" in raw_payload:
        raw_req = raw_payload["requires"]
        if not isinstance(raw_req, list) or not all(
            isinstance(item, str) and bool(item.strip()) for item in raw_req
        ):
            raise SemanticValidationError(
                code="SCHEMA_VALIDATION_FAILED",
                message=f"Extension 'requires' on {object_label} must be a list of non-empty strings.",
                received=raw_req,
                repair_hint="Provide 'requires' as a list of extension capability keys, e.g. ['additivity'].",
            )
        unsupported = [item for item in raw_req if item not in SUPPORTED_EXTENSION_KEYS]
        if unsupported:
            raise SemanticValidationError(
                code="REQUIRED_EXTENSION_UNSUPPORTED",
                message=(
                    f"Unsupported required METRICKITE extension capabilities on {object_label}: {unsupported}."
                ),
                expected=sorted(SUPPORTED_EXTENSION_KEYS),
                received=unsupported,
                repair_hint="Remove unsupported capabilities from 'requires' or upgrade MetricKite.",
            )
        requires_tuple = tuple(dict.fromkeys(raw_req))

    try:
        parsed_ext = model_cls.model_validate(raw_payload)
    except ValidationError as exc:
        raise SemanticValidationError(
            code="SCHEMA_VALIDATION_FAILED",
            message=f"Invalid METRICKITE extension payload on {object_label}: {exc}",
            details={"errors": exc.errors()},
            repair_hint="Check allowed METRICKITE extension keys, enum values, and types.",
        ) from exc

    return parsed_ext, tuple(foreign_entries), declared_v, requires_tuple
