"""Explicitly authorized, resource-bounded Python transforms over saved frames."""

from __future__ import annotations

import ast
from decimal import Decimal
import hashlib
import math
import multiprocessing
import platform
import statistics
import sys
from typing import Any

import pandas as pd

from metrickite.errors import StructuredQueryError


AUTHORIZATION_TOKEN = "local-python"
TRANSFORM_TIMEOUT_SECONDS = 10
_FORBIDDEN_NAMES = {
    "open", "eval", "exec", "compile", "__import__", "globals", "locals",
    "input", "breakpoint", "exit", "quit", "getattr", "setattr", "delattr",
}
_FORBIDDEN_ATTRIBUTES = {
    "read_csv", "read_json", "read_parquet", "read_excel", "read_sql",
    "to_csv", "to_json", "to_parquet", "to_excel", "to_sql", "to_pickle",
    "read_pickle", "system", "popen", "connect", "socket", "urlopen",
    "request", "cwd", "environ", "fork", "spawn", "kill", "terminate",
}
_SAFE_BUILTINS = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
    "divmod": divmod, "enumerate": enumerate, "filter": filter, "float": float,
    "int": int, "len": len, "list": list, "map": map, "max": max, "min": min,
    "range": range, "round": round, "set": set, "sorted": sorted, "str": str,
    "sum": sum, "tuple": tuple, "zip": zip,
}


def _audit_event(event: str, args: tuple[Any, ...]) -> None:
    blocked = event == "open" or event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn")) or event in {
        "os.system", "os.putenv", "os.unsetenv", "shutil.rmtree", "winreg.OpenKey",
    }
    if blocked:
        raise PermissionError(f"Blocked operation during Python transform: {event}")


def _set_resource_limits() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (TRANSFORM_TIMEOUT_SECONDS, TRANSFORM_TIMEOUT_SECONDS))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        memory_limit = 512 * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
        except (OSError, ValueError):
            pass
    except ImportError:
        pass


def _run_process(payload: dict[str, Any], connection) -> None:
    try:
        df = _run_code(payload)
        connection.send({
            "ok": True,
            "data": [[value for value in row] for row in df.itertuples(index=False, name=None)],
            "columns": [str(column) for column in df.columns],
        })
    except BaseException as exc:
        try:
            connection.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        except BaseException:
            pass


def _run_code(payload: dict[str, Any]) -> pd.DataFrame:
    _set_resource_limits()
    sys.addaudithook(_audit_event)
    namespace: dict[str, Any] = {
        "__builtins__": _SAFE_BUILTINS,
        "pd": pd,
        "Decimal": Decimal,
        "math": math,
        "statistics": statistics,
        **payload["inputs"],
        "params": payload["params"],
    }
    try:
        compiled = validate_code(payload["code"])
        exec(compiled, namespace)  # noqa: S102 - AST is validated first
    except BaseException as exc:
        raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc
    result = namespace.get("result")
    if not isinstance(result, pd.DataFrame):
        raise ValueError("Transform must assign a pandas DataFrame named result.")
    if result.empty:
        raise ValueError("Transform result must not be empty.")
    return result


def validate_code(code: str) -> str:
    if not code.strip():
        raise StructuredQueryError(
            code="INVALID_TRANSFORM_CODE", message="Transform code is empty.",
            repair_hint="Assign a non-empty pandas DataFrame named result.",
        )
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise StructuredQueryError(
            code="INVALID_TRANSFORM_CODE", message=f"Transform code is not valid Python: {exc}",
        ) from exc
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal)):
            raise StructuredQueryError(
                code="INVALID_TRANSFORM_CODE", message="Imports and global/nonlocal declarations are not allowed.",
                repair_hint="Use pd and the declared input aliases provided by MetricKite.",
            )
        if isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
            raise StructuredQueryError(
                code="INVALID_TRANSFORM_CODE", message=f"Forbidden name '{node.id}' in transform code.",
            )
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr in _FORBIDDEN_ATTRIBUTES:
                raise StructuredQueryError(
                    code="INVALID_TRANSFORM_CODE", message=f"Forbidden attribute '{node.attr}' in transform code.",
                    repair_hint="Transforms may calculate in memory but must not access files, networks or processes.",
                )
    return compile(tree, "<metrickite-transform>", "exec")


def execution_environment() -> dict[str, str]:
    return {
        "executor": "metrickite-local-python",
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "pandas_version": pd.__version__,
    }


def execute_transform(
    *,
    inputs: dict[str, pd.DataFrame],
    code: str,
    params: dict[str, Any],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    validate_code(code)
    receiver, sender = multiprocessing.Pipe(duplex=False)
    payload = {"inputs": inputs, "params": params, "code": code}
    process = multiprocessing.get_context("fork").Process(
        target=_run_process,
        args=(payload, sender),
    )
    process.start()
    process.join(TRANSFORM_TIMEOUT_SECONDS)
    if process.is_alive():
        process.terminate()
        process.join(5)
        raise StructuredQueryError(
            code="TRANSFORM_TIMEOUT", message="Python transform exceeded the local process limit.",
        )
    sender.close()
    if not receiver.poll():
        raise StructuredQueryError(
            code="TRANSFORM_FAILED",
            message="Python transform did not return a result.",
            repair_hint="Check the transform code and input columns.",
        )
    result = receiver.recv()
    if not isinstance(result, dict):
        raise StructuredQueryError(
            code="TRANSFORM_FAILED", message="Python transform returned an invalid result.",
        )
    if result.get("ok") is not True:
        raise StructuredQueryError(
            code="TRANSFORM_FAILED", message=str(result.get("error", "Transform failed.")),
            repair_hint="Fix the transform code and ensure result is a non-empty DataFrame.",
        )
    return pd.DataFrame(result["data"], columns=result["columns"]), {
        "code_hash": "sha256:" + hashlib.sha256(code.encode()).hexdigest(),
        "execution_environment": execution_environment(),
        "status": "completed",
    }


def run_authorized_transform(
    sessions_dir: str | Any,
    *,
    session_id: str,
    inputs: list[dict[str, Any]],
    code: str,
    params: dict[str, Any] | None = None,
    authorization: str = "",
    output_session_id: str | None = None,
    engine_version: str = "0.3.0",
) -> dict[str, Any]:
    """Validate authorization and input frame evidence, execute transform, and persist lineage."""
    from metrickite.errors import SemanticEngineError
    from metrickite.runtime.derived_lineage import python_transform_cell_calculations
    from metrickite.runtime.evidence import metadata_payload
    from metrickite.runtime.session import SessionStore

    if authorization != AUTHORIZATION_TOKEN:
        return {
            "ok": False,
            "code": "TRANSFORM_NOT_AUTHORIZED",
            "message": "Local Python execution requires explicit authorization.",
            "repair_hint": "Pass authorization exactly as local-python after host approval.",
        }
    if not inputs:
        return {
            "ok": False,
            "code": "TRANSFORM_INPUT_EMPTY",
            "message": "At least one complete saved frame is required.",
        }
    try:
        store = SessionStore(sessions_dir)
        loaded: dict[str, pd.DataFrame] = {}
        input_records: list[dict[str, Any]] = []
        for item in inputs:
            alias = str(item.get("alias") or "").strip()
            frame_id = str(item.get("frame_id") or "").strip()
            input_session = str(item.get("session_id") or session_id)
            if not alias or not frame_id or alias in loaded:
                return {
                    "ok": False,
                    "code": "INVALID_TRANSFORM_INPUT",
                    "message": "Each input needs a unique alias and frame_id.",
                    "received": item,
                }
            if item.get("delivery_mode") != "full":
                return {
                    "ok": False,
                    "code": "TRANSFORM_PREVIEW_REJECTED",
                    "message": "Only delivery_mode=full may be used as transform input.",
                    "received": {"alias": alias, "delivery_mode": item.get("delivery_mode")},
                }
            df, meta = store.load_frame(input_session, frame_id, preserve_decimal=True)
            if not meta.get("evidence_complete"):
                return {
                    "ok": False,
                    "code": "TRANSFORM_INPUT_EVIDENCE_INCOMPLETE",
                    "message": "Transform input evidence is incomplete or unverified.",
                    "received": {"alias": alias, "evidence": meta.get("evidence")},
                }
            loaded[alias] = df
            input_records.append(
                {
                    "alias": alias,
                    "session_id": input_session,
                    "frame_id": frame_id,
                    "evidence_id": meta.get("evidence_id"),
                    "content_hash": meta.get("content_hash"),
                    "row_count": len(df),
                    "columns": meta.get("columns"),
                    "_meta": meta,
                }
            )
        output, execution = execute_transform(inputs=loaded, code=code, params=params or {})
        cell_calculations = python_transform_cell_calculations(output, loaded, input_records, code)
        for record in input_records:
            record.pop("_meta")
        output_meta = store.save_frame(
            output_session_id or session_id,
            output,
            operation="python_transform",
            catalog_version=f"python:{execution['code_hash']}",
            compiled_sql=None,
            execution_source="python_transform",
            query={
                "transform": "python_transform",
                "params": params or {},
                "inputs": input_records,
            },
            business_scope={
                "inputs": input_records,
                "code_hash": execution["code_hash"],
                "execution_environment": execution["execution_environment"],
            },
            summary={
                "status": execution["status"],
                "input_count": len(input_records),
                "output_row_count": len(output),
                "output_columns": [str(column) for column in output.columns],
            },
            parent_frame_ids=[item["frame_id"] for item in input_records],
            engine_version=engine_version,
            cell_calculations=cell_calculations,
        )
        return {
            "ok": True,
            "session_id": output_meta["session_id"],
            "frame_id": output_meta["frame_id"],
            "evidence": metadata_payload(output_meta),
            "execution": execution,
            "inputs": input_records,
            "row_count": len(output),
            "columns": output_meta["columns"],
        }
    except SemanticEngineError as exc:
        return exc.to_dict()
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "code": "TRANSFORM_FAILED",
            "message": str(exc),
            "repair_hint": "Check input frames, code and params.",
        }
