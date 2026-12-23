"""QueryExecutor protocol, DuckDB executor, and JSON-safe dataframe serialization."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import copy
from datetime import date, datetime
from decimal import Decimal
import math
from pathlib import Path
from typing import Any, Iterator, Protocol, Sequence, runtime_checkable

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa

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
        if not value.is_finite():
            return None
        if value.as_tuple().exponent == 0:
            return int(value)
        fval = float(value)
        # Preserve the existing numeric wire format where JSON can round-trip it.
        return fval if Decimal(str(fval)) == value else str(value)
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


def df_to_json_records(df: pd.DataFrame, max_rows: int | None = 50) -> list[dict[str, Any]]:
    """Serialize up to `max_rows` rows of a DataFrame into JSON-safe dicts."""
    if df.empty:
        return []
    subset = df if max_rows is None else df.head(max_rows)
    columns = list(subset.columns)
    records: list[dict[str, Any]] = []
    for row_vals in subset.itertuples(index=False, name=None):
        records.append(
            {col: to_json_scalar(val) for col, val in zip(columns, row_vals)}
        )
    return records


class DuckDBExecutor:
    """Strict read-only DuckDB executor supporting database files and direct Parquet/CSV files."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        reject_nonfinite: bool = False,
        source_path: Path | str | None = None,
    ) -> None:
        self.db_path = db_path
        self.source_path = source_path
        self.reject_nonfinite = reject_nonfinite
        self._connection: duckdb.DuckDBPyConnection | None = None

    @property
    def dialect(self) -> str:
        return "duckdb"

    @property
    def versioned_source_path(self) -> Path | str | None:
        """Return a versionable source even when queries run through a temporary connection."""
        if self.source_path is not None:
            return self.source_path
        if self.db_path is None or str(self.db_path).strip() == ":memory:":
            return None
        return self.db_path

    @contextmanager
    def _connect(self) -> Iterator[duckdb.DuckDBPyConnection]:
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

        with duckdb.connect(":memory:" if is_memory else str(self.db_path), read_only=not is_memory) as conn:
            yield conn

    @contextmanager
    def snapshot(self) -> Iterator[DuckDBExecutor]:
        """Keep a query and its optional overflow check in one read transaction."""
        try:
            with self._connect() as conn:
                conn.execute("BEGIN TRANSACTION")
                bound = copy(self)
                bound._connection = conn
                yield bound
                conn.execute("COMMIT")
        except duckdb.Error as exc:
            raise ExecutionError(
                code="SQL_EXECUTION_FAILED",
                message=f"DuckDB transaction failed: {exc}",
                repair_hint="Verify the database file and read permissions.",
            ) from exc

    def execute(
        self, sql: str, expected_columns: Sequence[str] | None = None
    ) -> pd.DataFrame:
        try:
            connection = nullcontext(self._connection) if self._connection is not None else self._connect()
            with connection as conn:
                # DuckDB's .df() converts DECIMAL to double before we can save it.
                relation = conn.sql(sql)
                table = relation.to_arrow_table() if hasattr(relation, "to_arrow_table") else relation.arrow()
                # After conversion to pandas, a SQL NULL and a floating NaN
                # can be indistinguishable. Check the original values for reconciliation.
                if self.reject_nonfinite:
                    for name, column in zip(table.column_names, table.columns):
                        if pa.types.is_floating(column.type) and any(
                            v is not None and not math.isfinite(v) for v in column.to_pylist()
                        ):
                            raise ExecutionError(
                                code="NON_FINITE_RESULT",
                                message=f"Column '{name}' contains NaN or infinity.",
                                repair_hint="Check the source values and numeric expressions before reconciling.",
                            )
                df = table.to_pandas(integer_object_nulls=True)
        except duckdb.Error as exc:
            raise ExecutionError(
                code="SQL_EXECUTION_FAILED",
                message=f"DuckDB query execution failed: {exc}",
                details={"sql": sql},
                repair_hint="Inspect the compiled SQL and dataset table/file schemas.",
            ) from exc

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
