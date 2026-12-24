"""Phase 4 acceptance tests: DuckDBExecutor, SessionStore recovery, and operators."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import math
import pandas as pd
import pytest

from metrickite.analysis.operators import (
    EPISTEMIC_NOTE,
    compare_periods_df,
    compute_additive_contribution,
    compute_rate_mix_contribution,
)
from metrickite.runtime.engine import AnalysisEngine
from metrickite.runtime.executor import DuckDBExecutor
from metrickite.runtime.session import SessionStore
from metrickite.semantic.loader import load_catalog


def test_session_parquet_cold_recovery_without_db(
    model_yaml_path: Path, warehouse_db: Path, tmp_path: Path
) -> None:
    catalog = load_catalog(model_yaml_path)
    executor = DuckDBExecutor(warehouse_db)
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    engine = AnalysisEngine(catalog, executor, store)

    res = engine.query_metrics(
        metrics=["gross_sales", "fulfillment_rate"],
        dimensions=["dim_store.region"],
        start_date="2026-07-01",
        end_date="2026-08-01",
    )
    assert res["ok"] is True
    sid = res["session_id"]
    fid = res["frame_id"]

    assert (sessions_dir / sid / f"{fid}.parquet").is_file()
    assert (sessions_dir / sid / f"{fid}.meta.json").is_file()

    # Cold recovery using a brand-new SessionStore and broken DuckDBExecutor
    cold_store = SessionStore(sessions_dir)
    broken_executor = DuckDBExecutor(tmp_path / "missing_db.duckdb")
    cold_engine = AnalysisEngine(catalog, broken_executor, cold_store)

    with patch.object(DuckDBExecutor, "execute", side_effect=AssertionError("DB must not be touched")):
        history = cold_engine.inspect_session(sid)
        assert history["ok"] is True
        assert history["frame_count"] == 1
        assert history["frames"][0]["frame_id"] == fid

        frame = cold_engine.inspect_session(sid, frame_id=fid)
        assert frame["ok"] is True
        assert frame["compiled_sql"] == res["compiled_sql"]
        assert frame["catalog_version"] == catalog.version_hash
        assert frame["row_count"] == res["row_count"]
        assert frame["rows"] == res["rows"]


def test_compare_periods_missing_groups_zero_baseline_and_null_distinction() -> None:
    cur_df = pd.DataFrame(
        [
            {"dim_store.city": "Tokyo", "dispatch_cnt": 100, "ontime_dispatch_rate": 0.55},
            {"dim_store.city": "Berlin", "dispatch_cnt": 0, "ontime_dispatch_rate": None},
            {"dim_store.city": "NewCity", "dispatch_cnt": 10, "ontime_dispatch_rate": 0.90},
        ]
    )
    base_df = pd.DataFrame(
        [
            {"dim_store.city": "Tokyo", "dispatch_cnt": 0, "ontime_dispatch_rate": None},
            {"dim_store.city": "Berlin", "dispatch_cnt": 0, "ontime_dispatch_rate": None},
            {"dim_store.city": "ExitCity", "dispatch_cnt": 20, "ontime_dispatch_rate": 0.95},
        ]
    )

    cmp_df = compare_periods_df(
        cur_df,
        base_df,
        on_dims=["dim_store.city"],
        metrics=["dispatch_cnt", "ontime_dispatch_rate"],
    ).set_index("dim_store.city")

    # Tokyo: present in both, baseline dispatch_cnt == 0 -> abs_change = 100, rel_change = None/NaN
    assert bool(cmp_df.loc["Tokyo", "present_current"]) is True
    assert bool(cmp_df.loc["Tokyo", "present_baseline"]) is True
    assert cmp_df.loc["Tokyo", "dispatch_cnt_abs_change"] == pytest.approx(100.0)
    assert math.isnan(cmp_df.loc["Tokyo", "dispatch_cnt_rel_change"])

    # Berlin: row exists in both (present=True), rate is NULL (NaN) -> distinguished from missing row
    assert bool(cmp_df.loc["Berlin", "present_current"]) is True
    assert bool(cmp_df.loc["Berlin", "present_baseline"]) is True
    assert math.isnan(cmp_df.loc["Berlin", "ontime_dispatch_rate_current"])

    # NewCity: only in current
    assert bool(cmp_df.loc["NewCity", "present_current"]) is True
    assert bool(cmp_df.loc["NewCity", "present_baseline"]) is False
    assert math.isnan(cmp_df.loc["NewCity", "dispatch_cnt_abs_change"])

    # ExitCity: only in baseline
    assert bool(cmp_df.loc["ExitCity", "present_current"]) is False
    assert bool(cmp_df.loc["ExitCity", "present_baseline"]) is True


def test_compare_periods_preserves_decimal_arithmetic() -> None:
    from decimal import Decimal

    current = pd.DataFrame([{"account": "A", "amount": Decimal("1013281.51")}])
    baseline = pd.DataFrame([{"account": "A", "amount": Decimal("877359.05")}])
    result = compare_periods_df(current, baseline, ["account"], ["amount"])
    assert result.iloc[0]["amount_abs_change"] == Decimal("135922.46")
    assert result.iloc[0]["amount_current"] == Decimal("1013281.51")
    assert result.iloc[0]["amount_baseline"] == Decimal("877359.05")


def test_rate_mix_synthetic_entry_exit_reconciliation() -> None:
    base_df = pd.DataFrame(
        [
            {"seg": "A_common", "num": 90.0, "den": 100.0},
            {"seg": "B_common", "num": 40.0, "den": 100.0},
            {"seg": "C_exit", "num": 45.0, "den": 50.0},
        ]
    )
    cur_df = pd.DataFrame(
        [
            {"seg": "A_common", "num": 60.0, "den": 100.0},
            {"seg": "B_common", "num": 60.0, "den": 150.0},
            {"seg": "D_entry", "num": 48.0, "den": 50.0},
        ]
    )
    res = compute_rate_mix_contribution(
        cur_df,
        base_df,
        by_dimension="seg",
        metric="rate",
        numerator="num",
        denominator="den",
    )
    assert res.reconciliation_error < 1e-9
    assert res.note == EPISTEMIC_NOTE
    statuses = dict(zip(res.df["seg"], res.df["status"]))
    assert statuses["C_exit"] == "exit"
    assert statuses["D_entry"] == "entry"
    assert statuses["A_common"] == "common"


def test_breakdown_additive_and_rate_mix_on_warehouse(
    model_yaml_path: Path, warehouse_db: Path, tmp_path: Path
) -> None:
    catalog = load_catalog(model_yaml_path)
    engine = AnalysisEngine(
        catalog, DuckDBExecutor(warehouse_db), SessionStore(tmp_path / "sessions")
    )

    # 1. Additive metric breakdown: gross_sales in APAC (July vs June)
    sales_bd = engine.breakdown_contribution(
        metric="gross_sales",
        current_start="2026-07-01",
        current_end="2026-08-01",
        baseline_start="2026-06-01",
        baseline_end="2026-07-01",
        by_dimension="dim_store.city",
        filters=[{"field": "dim_store.region", "op": "=", "value": "APAC"}],
    )
    assert sales_bd["ok"] is True
    assert sales_bd["method"] == "additive"
    assert sales_bd["reconciliation_error"] < 1e-9
    assert sales_bd["note"] == EPISTEMIC_NOTE

    # 2. Ratio metric breakdown (Rate/Mix): fulfillment_rate in APAC by channel
    rate_bd = engine.breakdown_contribution(
        metric="fulfillment_rate",
        current_start="2026-07-01",
        current_end="2026-08-01",
        baseline_start="2026-06-01",
        baseline_end="2026-07-01",
        by_dimension="dim_store.channel",
        filters=[{"field": "dim_store.region", "op": "=", "value": "APAC"}],
        session_id=sales_bd["session_id"],
    )
    assert rate_bd["ok"] is True
    assert rate_bd["method"] == "rate_mix"
    assert rate_bd["reconciliation_error"] < 1e-9
    assert rate_bd["note"] == EPISTEMIC_NOTE
    assert rate_bd["total_delta"] < -0.04  # Significant drop in APAC

    top_dragger = rate_bd["rows"][0]
    assert top_dragger["dim_store.channel"] == "ONLINE"
    assert top_dragger["total_effect"] < 0
    assert top_dragger["rate_effect"] < 0
    assert top_dragger["contribution_share"] > 0.85

    # 3. Non-additive ADS metric without ratio_components rejected gracefully
    bad_bd = engine.breakdown_contribution(
        metric="ads_monthly_fulfillment_rate",
        current_start="2026-07-01",
        current_end="2026-08-01",
        baseline_start="2026-06-01",
        baseline_end="2026-07-01",
        by_dimension="ads_region_sales_1m.region",
    )
    assert bad_bd["ok"] is False
    assert bad_bd["code"] == "BREAKDOWN_NOT_SUPPORTED"
    assert "fulfillment_rate" in bad_bd["candidates"]


def test_additive_operator_reconciliation_unit() -> None:
    base_df = pd.DataFrame([{"city": "A", "sales": 100.0}, {"city": "B", "sales": 50.0}])
    cur_df = pd.DataFrame([{"city": "A", "sales": 130.0}, {"city": "C", "sales": 25.0}])
    res = compute_additive_contribution(cur_df, base_df, by_dimension="city", metric="sales")
    assert res.reconciliation_error < 1e-9
    assert res.total_delta == pytest.approx(5.0)
