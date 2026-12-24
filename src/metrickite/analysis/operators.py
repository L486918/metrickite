"""Deterministic analytical post-processing operators (period comparison & Rate/Mix decomposition)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Any

import pandas as pd

from metrickite.errors import ExecutionError


EPISTEMIC_NOTE = "Algebraic contribution decomposition, not causal proof."


@dataclass(frozen=True)
class BreakdownResult:
    metric: str
    by_dimension: str
    method: str
    baseline_total: float
    current_total: float
    total_delta: float
    reconciliation_error: float
    note: str
    df: pd.DataFrame


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    fval = float(val)
    if math.isnan(fval) or math.isinf(fval):
        return None
    return fval


def _to_float_zero(val: Any) -> float:
    parsed = _to_float_or_none(val)
    return 0.0 if parsed is None else parsed


def _to_decimal_or_none(val: Any) -> Decimal | float | None:
    parsed = _to_float_or_none(val)
    if parsed is None:
        return None
    return val if isinstance(val, Decimal) else parsed


def compare_periods_df(
    current_df: pd.DataFrame,
    baseline_df: pd.DataFrame,
    on_dims: list[str],
    metrics: list[str],
) -> pd.DataFrame:
    """Outer-align two period DataFrames with explicit presence flags and deterministic changes."""
    if not on_dims:
        present_cur = not current_df.empty
        present_base = not baseline_df.empty
        row: dict[str, Any] = {
            "present_current": present_cur,
            "present_baseline": present_base,
        }
        for m in metrics:
            cur_val = _to_decimal_or_none(current_df.iloc[0][m]) if present_cur else None
            base_val = _to_decimal_or_none(baseline_df.iloc[0][m]) if present_base else None
            abs_chg, rel_chg = _compute_deltas(cur_val, base_val)
            row[f"{m}_current"] = cur_val
            row[f"{m}_baseline"] = base_val
            row[f"{m}_abs_change"] = abs_chg
            row[f"{m}_rel_change"] = rel_chg
        return pd.DataFrame([row])

    cur_work = current_df[on_dims + metrics].copy()
    base_work = baseline_df[on_dims + metrics].copy()

    cur_rename = {m: f"{m}__cur" for m in metrics}
    base_rename = {m: f"{m}__base" for m in metrics}
    cur_work = cur_work.rename(columns=cur_rename)
    base_work = base_work.rename(columns=base_rename)
    cur_work["__present_cur"] = True
    base_work["__present_base"] = True

    merged = pd.merge(cur_work, base_work, on=on_dims, how="outer", sort=True)
    merged["present_current"] = merged["__present_cur"].eq(True)
    merged["present_baseline"] = merged["__present_base"].eq(True)

    out_cols: dict[str, Any] = {d: merged[d] for d in on_dims}
    out_cols["present_current"] = merged["present_current"]
    out_cols["present_baseline"] = merged["present_baseline"]

    for m in metrics:
        cur_vals: list[float | None] = []
        base_vals: list[float | None] = []
        abs_vals: list[float | None] = []
        rel_vals: list[float | None] = []
        for c_raw, b_raw in zip(merged[f"{m}__cur"], merged[f"{m}__base"]):
            c_val = _to_decimal_or_none(c_raw)
            b_val = _to_decimal_or_none(b_raw)
            abs_chg, rel_chg = _compute_deltas(c_val, b_val)
            cur_vals.append(c_val)
            base_vals.append(b_val)
            abs_vals.append(abs_chg)
            rel_vals.append(rel_chg)
        for suffix, values in (
            ("current", cur_vals), ("baseline", base_vals),
            ("abs_change", abs_vals), ("rel_change", rel_vals),
        ):
            has_decimal = any(isinstance(value, Decimal) for value in values)
            out_cols[f"{m}_{suffix}"] = (
                pd.array([float("nan") if value is None else value for value in values], dtype="object")
                if has_decimal else pd.array(values, dtype="float64")
            )

    return pd.DataFrame(out_cols)


def _compute_deltas(
    cur_val: Decimal | float | None, base_val: Decimal | float | None
) -> tuple[Decimal | float | None, Decimal | float | None]:
    if cur_val is None or base_val is None:
        return None, None
    abs_chg = cur_val - base_val
    if base_val == 0.0:
        return abs_chg, None
    return abs_chg, abs_chg / abs(base_val)


def compute_additive_contribution(
    current_df: pd.DataFrame,
    baseline_df: pd.DataFrame,
    by_dimension: str,
    metric: str,
) -> BreakdownResult:
    """Exact additive contribution breakdown across dimension slices."""
    cur_work = current_df[[by_dimension, metric]].rename(columns={metric: "__cur"})
    base_work = baseline_df[[by_dimension, metric]].rename(columns={metric: "__base"})

    merged = pd.merge(cur_work, base_work, on=by_dimension, how="outer")
    rows: list[dict[str, Any]] = []
    sum_base = 0.0
    sum_cur = 0.0

    for dim_val, c_raw, b_raw in zip(
        merged[by_dimension], merged["__cur"], merged["__base"]
    ):
        cur_v = _to_float_zero(c_raw)
        base_v = _to_float_zero(b_raw)
        sum_cur += cur_v
        sum_base += base_v
        delta = cur_v - base_v
        rows.append(
            {
                by_dimension: None if pd.isna(dim_val) else dim_val,
                "baseline_value": base_v,
                "current_value": cur_v,
                "delta": delta,
                "abs_delta": abs(delta),
            }
        )

    total_delta = sum_cur - sum_base
    for r in rows:
        r["contribution_share"] = (
            r["delta"] / total_delta if total_delta != 0.0 else None
        )

    rows.sort(
        key=lambda item: (-item["abs_delta"], str(item[by_dimension] or ""))
    )
    for r in rows:
        del r["abs_delta"]

    out_df = pd.DataFrame(
        rows,
        columns=[
            by_dimension,
            "baseline_value",
            "current_value",
            "delta",
            "contribution_share",
        ],
    )
    reconciliation_error = abs(
        sum(r["delta"] for r in rows) - total_delta
    )
    return BreakdownResult(
        metric=metric,
        by_dimension=by_dimension,
        method="additive",
        baseline_total=sum_base,
        current_total=sum_cur,
        total_delta=total_delta,
        reconciliation_error=float(reconciliation_error),
        note=EPISTEMIC_NOTE,
        df=out_df,
    )


def compute_rate_mix_contribution(
    current_df: pd.DataFrame,
    baseline_df: pd.DataFrame,
    by_dimension: str,
    metric: str,
    numerator: str,
    denominator: str,
    scale: float = 1.0,
) -> BreakdownResult:
    """Exact symmetric Rate/Mix + Entry/Exit decomposition reconciling to R_1 - R_0."""
    cur_work = current_df[[by_dimension, numerator, denominator]].rename(
        columns={numerator: "__num_cur", denominator: "__den_cur"}
    )
    base_work = baseline_df[[by_dimension, numerator, denominator]].rename(
        columns={numerator: "__num_base", denominator: "__den_base"}
    )

    merged = pd.merge(cur_work, base_work, on=by_dimension, how="outer")

    records: list[tuple[Any, float, float, float, float]] = []
    tot_num_0 = 0.0
    tot_den_0 = 0.0
    tot_num_1 = 0.0
    tot_den_1 = 0.0

    for dim_val, nc, dc, nb, db in zip(
        merged[by_dimension],
        merged["__num_cur"],
        merged["__den_cur"],
        merged["__num_base"],
        merged["__den_base"],
    ):
        n1 = _to_float_zero(nc)
        d1 = _to_float_zero(dc)
        n0 = _to_float_zero(nb)
        d0 = _to_float_zero(db)
        tot_num_1 += n1
        tot_den_1 += d1
        tot_num_0 += n0
        tot_den_0 += d0
        key = None if pd.isna(dim_val) else dim_val
        records.append((key, n0, d0, n1, d1))

    if tot_den_0 <= 0.0 or tot_den_1 <= 0.0:
        raise ExecutionError(
            code="ZERO_DENOMINATOR_IN_BREAKDOWN",
            message=(
                f"Cannot compute Rate/Mix decomposition for '{metric}': "
                f"total denominator '{denominator}' is {tot_den_0} (baseline) and {tot_den_1} (current)."
            ),
            received={"baseline_denominator": tot_den_0, "current_denominator": tot_den_1},
            repair_hint="Ensure both baseline and current windows have positive denominator volume.",
        )

    r_total_0 = (scale * tot_num_0) / tot_den_0
    r_total_1 = (scale * tot_num_1) / tot_den_1
    r_bar = 0.5 * (r_total_0 + r_total_1)
    total_delta = r_total_1 - r_total_0

    rows: list[dict[str, Any]] = []
    for key, n0, d0, n1, d1 in records:
        w0 = d0 / tot_den_0
        w1 = d1 / tot_den_1
        r0 = (scale * n0) / d0 if d0 > 0.0 else None
        r1 = (scale * n1) / d1 if d1 > 0.0 else None

        if d0 > 0.0 and d1 > 0.0:
            assert r0 is not None and r1 is not None
            status = "common"
            rate_eff = 0.5 * (w0 + w1) * (r1 - r0)
            mix_eff = (w1 - w0) * (0.5 * (r0 + r1) - r_bar)
            entry_exit_eff = 0.0
            total_eff = rate_eff + mix_eff
        elif d0 == 0.0 and d1 > 0.0:
            assert r1 is not None
            status = "entry"
            rate_eff = 0.0
            mix_eff = 0.0
            entry_exit_eff = w1 * (r1 - r_bar)
            total_eff = entry_exit_eff
        elif d0 > 0.0 and d1 == 0.0:
            assert r0 is not None
            status = "exit"
            rate_eff = 0.0
            mix_eff = 0.0
            entry_exit_eff = -w0 * (r0 - r_bar)
            total_eff = entry_exit_eff
        else:
            status = "zero_both"
            rate_eff = 0.0
            mix_eff = 0.0
            entry_exit_eff = 0.0
            total_eff = 0.0

        rows.append(
            {
                by_dimension: key,
                "status": status,
                "baseline_denominator": d0,
                "current_denominator": d1,
                "baseline_weight": w0,
                "current_weight": w1,
                "baseline_rate": r0,
                "current_rate": r1,
                "rate_effect": rate_eff,
                "mix_effect": mix_eff,
                "entry_exit_effect": entry_exit_eff,
                "total_effect": total_eff,
                "contribution_share": (
                    total_eff / total_delta if total_delta != 0.0 else None
                ),
            }
        )

    rows.sort(
        key=lambda item: (-abs(item["total_effect"]), str(item[by_dimension] or ""))
    )
    out_df = pd.DataFrame(
        rows,
        columns=[
            by_dimension,
            "status",
            "baseline_denominator",
            "current_denominator",
            "baseline_weight",
            "current_weight",
            "baseline_rate",
            "current_rate",
            "rate_effect",
            "mix_effect",
            "entry_exit_effect",
            "total_effect",
            "contribution_share",
        ],
    )
    reconciliation_error = abs(sum(r["total_effect"] for r in rows) - total_delta)
    return BreakdownResult(
        metric=metric,
        by_dimension=by_dimension,
        method="rate_mix",
        baseline_total=r_total_0,
        current_total=r_total_1,
        total_delta=total_delta,
        reconciliation_error=float(reconciliation_error),
        note=EPISTEMIC_NOTE,
        df=out_df,
    )
