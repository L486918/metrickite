"""Trusted server-side ownership and field-level capture rules for local tracing."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from metrickite.errors import StructuredQueryError

Mode = Literal["raw", "redacted", "summary", "none"]
MODES = {"raw", "redacted", "summary", "none"}
FIELDS = ("question", "clarifications", "answer", "arguments", "sql", "results", "artifacts", "decisions")
MASK = "[REDACTED]"


def fingerprint(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _clean_metadata(value: Any) -> Any:
    """Exclude ambient transcripts and privileged assertions, including nested copies."""
    if isinstance(value, list):
        return [_clean_metadata(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _clean_metadata(item) for key, item in value.items()
            if key.lower() not in {
                "messages", "history", "conversation", "transcript", "chat_history", "reasoning",
                "source", "verified", "verification_status", "answer_status", "delivered",
                "sql", "compiled_sql", "executed_sql", "rows", "arguments", "answer", "question",
            }
        }
    return value


@dataclass(frozen=True)
class TracePolicy:
    """Bind one stdio server to one trusted user/workspace pair, never to tool arguments."""

    user_id: str | None = None
    workspace_id: str | None = None
    question: Mode = "raw"
    clarifications: Mode = "raw"
    answer: Mode = "raw"
    decisions: Mode = "raw"
    arguments: Mode = "raw"
    sql: Mode = "raw"
    results: Mode = "raw"
    artifacts: Mode = "raw"

    def __post_init__(self) -> None:
        if (self.user_id, self.workspace_id) != (None, None) and not all(
            isinstance(value, str) and value.strip() for value in (self.user_id, self.workspace_id)
        ):
            raise ValueError("Configure both user_id and workspace_id.")
        if any(getattr(self, name) not in MODES for name in FIELDS):
            raise ValueError("Expected raw, redacted, summary or none.")

    @classmethod
    def from_env(cls) -> TracePolicy:
        options = json.loads(os.environ.get("METRICKITE_TRACE_POLICY", "{}"))
        if not isinstance(options, dict) or not set(options).issubset(FIELDS):
            raise ValueError("Invalid capture fields in METRICKITE_TRACE_POLICY.")
        return cls(os.getenv("METRICKITE_USER_ID"), os.getenv("METRICKITE_WORKSPACE_ID"), **options)

    @property
    def owner(self) -> str | None:
        if self.user_id is None:
            return None  # original single-user store
        return fingerprint([self.user_id, self.workspace_id])

    def directory(self, root: Path) -> Path:
        if self.owner is None:
            return root
        target = root / ".scopes" / self.owner
        if target.parent.is_symlink() or target.is_symlink():
            raise ValueError("Scoped store must not be a symbolic link.")
        return target

    @property
    def restricted(self) -> bool:
        return self.owner is not None or any(getattr(self, field) != "raw" for field in FIELDS)

    def protect(self, field: str, value: Any) -> Any:
        if field not in FIELDS:
            raise ValueError("Invalid capture category.")
        mode = getattr(self, field)
        if value is None or mode == "none":
            return None
        if mode == "raw":
            return value
        if mode == "redacted":
            return MASK
        if (isinstance(value, dict) and set(value) == {"capture", "count"}
                and value["capture"] == "summary" and type(value["count"]) is int):
            return value
        return {"capture": "summary", "count": len(value) if isinstance(value, (dict, list)) else 1}

    def metadata(self, value: Any) -> Any:
        if not value:
            return {}
        # Free-form extension fields otherwise provide a second copy of restricted content.
        if any(getattr(self, field) != "raw" for field in FIELDS):
            return {}
        return _clean_metadata(value)

    def resource(self, *, owner: str | None, field: str, value: Any) -> Any:
        """Use the source object's stored owner for evidence, artifacts and exports."""
        if owner != self.owner:
            raise StructuredQueryError("ACCESS_DENIED", "Resource unavailable.")
        return self.protect(field, value)

    def call_arguments(self, tool: str, args: Any) -> Any:
        if not isinstance(args, dict) or self.arguments != "raw":
            return self.protect("arguments", args)
        result = dict(args)
        if tool in {"audit_model", "reconcile_metric"} and isinstance(result.get("baseline"), dict):
            # Never duplicate an independent export's rows or SQL inside tool events.
            baseline = result["baseline"]
            result["baseline"] = {k: baseline[k] for k in ("source", "catalog_version", "data_version")
                                  if k in baseline and isinstance(baseline[k], str)}
        if tool == "validate_model" and self.sql != "raw":
            result["raw_yaml"] = self.protect("sql", args.get("raw_yaml"))
        return result

    def delivery(self, spec: dict[str, Any]) -> dict[str, Any]:
        result = dict(spec)
        for key in ("filters", "order_by", "cursor", "next_cursor"):
            result[key] = self.protect("arguments", result.get(key))
        return result

    def call_summary(self, summary: dict[str, Any]) -> dict[str, Any]:
        result = dict(summary)
        for key in ("metric_definition", "candidates"):
            if key in result:
                for category in ("arguments", "sql", "results"):
                    if getattr(self, category) != "raw":
                        result[key] = self.protect(category, result[key])
                        break
        return result

    def frame_metadata(self, meta: dict[str, Any]) -> dict[str, Any]:
        result = dict(meta)
        for name in ("compiled_sql", "limit_probe_sql"):
            # Compiled SQL may contain literal argument values.
            field = "arguments" if self.sql == "raw" and self.arguments != "raw" else "sql"
            result[name] = self.protect(field, meta.get(name))
        if self.arguments != "raw":
            result["query"] = self.protect("arguments", meta.get("query"))
        if self.arguments != "raw" or self.sql != "raw":
            result["business_scope"] = {}
        if self.results != "raw":
            result["summary"] = self.protect("results", meta.get("summary"))
            result["frame_complete"] = False
            result["results_capture"] = self.results
        return result

    def response(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply the current read policy to historical and fresh business responses."""
        if self.arguments == self.sql == self.results == "raw":
            return payload
        if not payload.get("ok"):
            return {"ok": False, "code": payload.get("code", "QUERY_FAILED"),
                    **({"failure_stage": payload["failure_stage"]} if "failure_stage" in payload else {}),
                    "message": "Request failed. Diagnostic details are restricted."}
        result = self.frame_metadata(payload)
        if self.results != "raw":
            for key in ("baseline_total", "current_total", "total_delta", "reconciliation_error", "note"):
                result.pop(key, None)
            rows = payload.get("rows", [])
            result["rows"] = (
                [{key: MASK for key in row} for row in rows] if self.results == "redacted" else []
            )
            result.update(returned_row_count=len(result["rows"]), result_complete=False)
        return result
