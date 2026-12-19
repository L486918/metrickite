"""QueryExecutor protocol, DuckDB executor, and JSON-safe dataframe serialization."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import math
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

import duckdb
import numpy as np
import pandas as pd

from metrickite.errors import ExecutionError


@runtime_checkable
class QueryExecutor(Protocol):
    """Database-agnostic query executor interface."""

    @property
    def dialect(self) -> str:
        """SQL dialect name produced by SqlBuilder for this executor."""
        ...

    def execute(
        self, sql: str, expected_columns: Sequence[str] | None = None
    ) -> pd.DataFrame:
        """Execute compiled SQL and return a DataFrame matching expected_columns."""
        ...


def to_json_scalar(value: Any) -> Any:
    """Convert numpy/pandas/Decimal/date scalars to strict JSON-serializable Python primitives."""
    if value is None:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, Decimal):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(value, (pd.Timestamp, datetime)):
        if pd.isna(value):
            return None
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        return value
    return str(value)


def df_to_json_records(df: pd.DataFrame, max_rows: int = 50) -> list[dict[str, Any]]:
    """Serialize up to `max_rows` rows of a DataFrame into JSON-safe dicts."""
    if df.empty:
        return []
    subset = df.head(max_rows)
    columns = list(subset.columns)
    records: list[dict[str, Any]] = []
    for row_vals in subset.itertuples(index=False, name=None):
        records.append(
            {col: to_json_scalar(val) for col, val in zip(columns, row_vals)}
        )
    return records


class DuckDBExecutor:
    """Strict read-only DuckDB executor supporting database files and direct Parquet/CSV files."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = db_path

    @property
    def dialect(self) -> str:
        return "duckdb"

    def execute(
        self, sql: str, expected_columns: Sequence[str] | None = None
    ) -> pd.DataFrame:
        is_memory = self.db_path is None or str(self.db_path).strip() == ":memory:"
        if not is_memory:
            path_obj = Path(self.db_path)  # type: ignore[arg-type]
            if not path_obj.is_file():
                raise ExecutionError(
                    code="DATABASE_NOT_FOUND",
                    message=f"DuckDB database file does not exist: {path_obj}",
                    received=str(path_obj),
                    repair_hint="Verify the database file path or METRICKITE_DB_PATH environment variable.",
                )

        conn: duckdb.DuckDBPyConnection | None = None
        try:
            if is_memory:
                conn = duckdb.connect(":memory:")
            else:
                conn = duckdb.connect(str(self.db_path), read_only=True)
            df = conn.execute(sql).df()
        except duckdb.Error as exc:
            raise ExecutionError(
                code="SQL_EXECUTION_FAILED",
                message=f"DuckDB query execution failed: {exc}",
                details={"sql": sql},
                repair_hint="Inspect the compiled SQL and dataset table/file schemas.",
            ) from exc
        finally:
            if conn is not None:
                conn.close()

        # Normalize any Decimal columns to float64 for clean Parquet/JSON compatibility
        for col in df.columns:
            if df[col].dtype == object and len(df) > 0:
                if any(isinstance(v, Decimal) for v in df[col].dropna()):
                    df[col] = df[col].map(
                        lambda x: float(x) if isinstance(x, Decimal) else x
                    )

        if expected_columns is not None:
            missing = [c for c in expected_columns if c not in df.columns]
            if missing:
                raise ExecutionError(
                    code="OUTPUT_SCHEMA_MISMATCH",
                    message=f"Executed result missing expected columns: {missing}",
                    expected=list(expected_columns),
                    received=list(df.columns),
                    repair_hint="Verify compiled SQL column aliases match CompiledQueryPlan.expected_columns.",
                )

        return df
