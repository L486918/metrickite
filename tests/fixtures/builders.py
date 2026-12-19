"""Deterministic synthetic DuckDB and Parquet builders for the MetricKite test suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import random

import duckdb


START_DATE = date(2026, 6, 1)
END_DATE = date(2026, 7, 31)  # inclusive (61 days total)
ANOMALY_START = date(2026, 7, 10)


def _store_specs() -> list[tuple[str, str, str, date, str, str, float]]:
    """Return 60 deterministic store metadata tuples."""
    specs: list[tuple[str, str, str, date, str, str, float]] = []

    def add_group(
        city_code: str,
        region: str,
        city: str,
        items: list[tuple[str, str, float]],
        start_idx: int = 1,
    ) -> None:
        for offset, (channel, tier, sqm) in enumerate(items):
            idx = start_idx + offset
            sid = f"ST_{city_code}_{idx:03d}"
            opened = date(2025, 1 + ((idx * 2) % 11), 1 + ((idx * 5) % 27))
            specs.append((sid, region, city, opened, channel, tier, sqm))

    # APAC - Tokyo (16 stores: 8 anomaly cohort ONLINE + FLAGSHIP, 4 other ONLINE, 4 RETAIL)
    tyo_items: list[tuple[str, str, float]] = [("ONLINE", "FLAGSHIP", 420.0)] * 8
    tyo_items.extend(
        [
            ("ONLINE", "STANDARD", 180.0),
            ("ONLINE", "STANDARD", 200.0),
            ("ONLINE", "OUTLET", 320.0),
            ("ONLINE", "OUTLET", 320.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 180.0),
        ]
    )
    add_group("TYO", "APAC", "Tokyo", tyo_items)

    # APAC - Osaka (10 stores)
    add_group(
        "OSA",
        "APAC",
        "Osaka",
        [
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "OUTLET", 320.0),
            ("ONLINE", "STANDARD", 180.0),
            ("ONLINE", "STANDARD", 200.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "OUTLET", 320.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 180.0),
        ],
    )

    # AMER - NewYork (10 stores)
    add_group(
        "NYC",
        "AMER",
        "NewYork",
        [
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "OUTLET", 320.0),
            ("ONLINE", "STANDARD", 180.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "OUTLET", 320.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 200.0),
        ],
    )

    # AMER - Austin (8 stores)
    add_group(
        "AUS",
        "AMER",
        "Austin",
        [
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "STANDARD", 180.0),
            ("ONLINE", "OUTLET", 320.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 200.0),
        ],
    )

    # EMEA - London (10 stores)
    add_group(
        "LDN",
        "EMEA",
        "London",
        [
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "OUTLET", 320.0),
            ("ONLINE", "STANDARD", 180.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "OUTLET", 320.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 200.0),
        ],
    )

    # EMEA - Berlin (6 stores, zero dispatches in July)
    add_group(
        "BER",
        "EMEA",
        "Berlin",
        [
            ("ONLINE", "FLAGSHIP", 420.0),
            ("ONLINE", "STANDARD", 180.0),
            ("ONLINE", "OUTLET", 320.0),
            ("RETAIL", "FLAGSHIP", 420.0),
            ("RETAIL", "STANDARD", 180.0),
            ("RETAIL", "STANDARD", 200.0),
        ],
    )

    return specs


def _iter_dates(start: date, end: date) -> list[date]:
    days = (end - start).days + 1
    return [start + timedelta(days=offset) for offset in range(days)]


def build_commerce_warehouse(db_path: Path | str) -> Path:
    """Create and populate a deterministic 4-table DuckDB commerce warehouse."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    wal = target.with_suffix(target.suffix + ".wal")
    if wal.exists():
        wal.unlink()

    rng = random.Random(2026)
    stores = _store_specs()
    all_dates = _iter_dates(START_DATE, END_DATE)

    order_rows: list[tuple[str, str, float, int, int]] = []
    shipment_rows: list[tuple[str, str, int, int, int, float]] = []

    for cur_date in all_dates:
        dt_str = cur_date.strftime("%Y%m%d")
        is_anomaly_window = cur_date >= ANOMALY_START
        is_july = cur_date.month == 7

        for sid, region, city, _, channel, tier, _ in stores:
            is_anomaly_cohort = (
                region == "APAC"
                and city == "Tokyo"
                and channel == "ONLINE"
                and tier == "FLAGSHIP"
            )

            if tier == "FLAGSHIP":
                orders = rng.randint(30, 40)
                aov = rng.uniform(32.0, 42.0)
            elif tier == "OUTLET":
                orders = rng.randint(16, 24)
                aov = rng.uniform(26.0, 34.0)
            else:
                orders = rng.randint(10, 16)
                aov = rng.uniform(14.0, 22.0)

            if is_anomaly_cohort and is_anomaly_window:
                target_rate = rng.uniform(0.75, 0.80)
            else:
                target_rate = rng.uniform(0.95, 0.975)
            fulfilled = max(1, min(orders, round(orders * target_rate)))

            gross_sales = round(orders * aov * (0.9 + 0.1 * (fulfilled / orders)), 2)
            order_rows.append((dt_str, sid, gross_sales, orders, fulfilled))

            if is_anomaly_cohort and is_anomaly_window:
                dispatches = rng.randint(4, 6)
                ontime = round(dispatches * rng.uniform(0.50, 0.60))
                incidents = rng.randint(8, 15)
                downtime = round(rng.uniform(45.0, 90.0), 1)
                shipment_rows.append((dt_str, sid, dispatches, ontime, incidents, downtime))
            elif city == "Berlin" and is_july:
                if sid.endswith("001") and cur_date.day in (5, 18, 25):
                    shipment_rows.append((dt_str, sid, 0, 0, 1, 12.0))
            else:
                if not sid.endswith("005") and rng.random() < 0.10:
                    dispatches = rng.randint(1, 3)
                    ontime = dispatches if rng.random() < 0.93 else max(0, dispatches - 1)
                    incidents = 1 if rng.random() < 0.15 else 0
                    downtime = round(incidents * rng.uniform(5.0, 15.0), 1)
                    if dispatches > 0 or incidents > 0:
                        shipment_rows.append((dt_str, sid, dispatches, ontime, incidents, downtime))

    # Orphan store row in dws_order_store_1d (absent from dim_store)
    order_rows.append(("20260715", "ST_ORPHAN_999", 420.5, 12, 11))

    conn = duckdb.connect(str(target))
    try:
        conn.execute("CREATE SCHEMA IF NOT EXISTS dim;")
        conn.execute("CREATE SCHEMA IF NOT EXISTS dws;")
        conn.execute("CREATE SCHEMA IF NOT EXISTS ads;")

        conn.execute(
            """
            CREATE TABLE dim.dim_store (
                store_id VARCHAR PRIMARY KEY,
                region VARCHAR NOT NULL,
                city VARCHAR NOT NULL,
                opened_date DATE NOT NULL,
                channel VARCHAR NOT NULL,
                tier VARCHAR NOT NULL,
                floor_area_sqm DOUBLE NOT NULL
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE dws.dws_order_store_1d (
                dt VARCHAR NOT NULL,
                store_id VARCHAR NOT NULL,
                gross_sales DOUBLE NOT NULL,
                order_cnt BIGINT NOT NULL,
                fulfilled_cnt BIGINT NOT NULL,
                PRIMARY KEY (dt, store_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE dws.dws_shipment_store_1d (
                dt VARCHAR NOT NULL,
                store_id VARCHAR NOT NULL,
                dispatch_cnt BIGINT NOT NULL,
                ontime_dispatch_cnt BIGINT NOT NULL,
                delay_incident_cnt BIGINT NOT NULL,
                downtime_min DOUBLE NOT NULL,
                PRIMARY KEY (dt, store_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE ads.ads_region_sales_1m (
                month_str VARCHAR NOT NULL,
                region VARCHAR NOT NULL,
                monthly_active_stores BIGINT NOT NULL,
                ads_monthly_fulfillment_rate DOUBLE NOT NULL,
                PRIMARY KEY (month_str, region)
            );
            """
        )

        conn.executemany(
            "INSERT INTO dim.dim_store VALUES (?, ?, ?, ?, ?, ?, ?);",
            stores,
        )
        conn.executemany(
            "INSERT INTO dws.dws_order_store_1d VALUES (?, ?, ?, ?, ?);",
            order_rows,
        )
        conn.executemany(
            "INSERT INTO dws.dws_shipment_store_1d VALUES (?, ?, ?, ?, ?, ?);",
            shipment_rows,
        )

        conn.execute(
            """
            INSERT INTO ads.ads_region_sales_1m
            SELECT
                CONCAT(SUBSTR(o.dt, 1, 4), '-', SUBSTR(o.dt, 5, 2)) AS month_str,
                d.region AS region,
                COUNT(DISTINCT o.store_id) AS monthly_active_stores,
                CAST(SUM(o.fulfilled_cnt) AS DOUBLE)
                    / NULLIF(CAST(SUM(o.order_cnt) AS DOUBLE), 0) AS ads_monthly_fulfillment_rate
            FROM dws.dws_order_store_1d AS o
            INNER JOIN dim.dim_store AS d
                ON o.store_id = d.store_id
            GROUP BY 1, 2
            ORDER BY 1, 2;
            """
        )
    finally:
        conn.close()

    return target


def build_ecommerce_trap_duckdb(db_path: Path) -> Path:
    """Create a 5-table zero-DDL DuckDB database containing FK/PK modeling traps."""
    rng = random.Random(42)
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE dim_categories (category_id VARCHAR, category_name VARCHAR)")
        categories = [
            ("CAT_01", "Electronics"),
            ("CAT_02", "SmartHome"),
            ("CAT_03", "Wearables"),
            ("CAT_04", "Accessories"),
            ("CAT_05", "Outdoors"),
        ]
        conn.executemany("INSERT INTO dim_categories VALUES (?, ?)", categories)

        conn.execute(
            "CREATE TABLE dim_products (id INTEGER, sku_code VARCHAR, category_id VARCHAR, product_name VARCHAR)"
        )
        products = []
        for idx in range(1, 31):
            cat = categories[(idx - 1) % len(categories)][0]
            products.append((idx, f"SKU_{idx:03d}", cat, f"Product {idx}"))
        conn.executemany("INSERT INTO dim_products VALUES (?, ?, ?, ?)", products)

        conn.execute(
            "CREATE TABLE dim_users (user_id VARCHAR, legacy_seq_id INTEGER, country VARCHAR, tier VARCHAR)"
        )
        countries = ["US", "DE", "CN", "JP"]
        tiers = ["FREE", "PRO", "ENTERPRISE"]
        users = [
            (f"U_{idx:04d}", idx, countries[idx % len(countries)], tiers[idx % len(tiers)])
            for idx in range(1, 2001)
        ]
        conn.executemany("INSERT INTO dim_users VALUES (?, ?, ?, ?)", users)

        conn.execute("CREATE TABLE dim_cities (city_id VARCHAR, city_name VARCHAR, region VARCHAR)")
        cities = [
            ("CT_01", "Tokyo", "APAC"),
            ("CT_02", "Osaka", "APAC"),
            ("CT_03", "London", "EMEA"),
            ("CT_04", "Berlin", "EMEA"),
            ("CT_05", "Austin", "AMER"),
            ("CT_06", "Munich", "EMEA"),
        ]
        conn.executemany("INSERT INTO dim_cities VALUES (?, ?, ?)", cities)

        conn.execute(
            """
            CREATE TABLE fct_orders (
                order_id VARCHAR,
                buyer_uid VARCHAR,
                product_id INTEGER,
                billing_city_id VARCHAR,
                shipping_city_id VARCHAR,
                order_date DATE,
                paid_at TIMESTAMP,
                order_status VARCHAR,
                gross_amount DOUBLE,
                discount_amount DOUBLE
            )
            """
        )
        statuses = ["PAID"] * 75 + ["CANCELLED"] * 12 + ["REFUNDED"] * 8 + ["PENDING"] * 5
        orders = []
        base_d = date(2026, 5, 1)
        for idx in range(1, 301):
            buyer_num = rng.randint(1, 180)
            prod_id = rng.randint(1, 30)
            bill_city = cities[rng.randrange(len(cities))][0]
            ship_city = cities[rng.randrange(len(cities))][0]
            o_date = base_d + timedelta(days=rng.randrange(60))
            p_at = datetime(o_date.year, o_date.month, o_date.day, rng.randrange(24), rng.randrange(60))
            status = statuses[idx % len(statuses)]
            gross = round(rng.uniform(40.0, 500.0), 2)
            disc = round(gross * rng.uniform(0.0, 0.2), 2)
            orders.append(
                (
                    f"ORD_{idx:05d}",
                    f"U_{buyer_num:04d}",
                    prod_id,
                    bill_city,
                    ship_city,
                    o_date,
                    p_at,
                    status,
                    gross,
                    disc,
                )
            )
        conn.executemany("INSERT INTO fct_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", orders)
    finally:
        conn.close()
    return db_path


def build_saas_parquet_dir(parquet_dir: Path) -> Path:
    """Create a 3-table zero-DDL Parquet directory for :memory: discovery & query."""
    parquet_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(7)
    conn = duckdb.connect(":memory:")
    try:
        conn.execute("CREATE TABLE dim_accounts (account_id VARCHAR, segment VARCHAR, country VARCHAR)")
        conn.executemany(
            "INSERT INTO dim_accounts VALUES (?, ?, ?)",
            [
                (f"ACC_{i:03d}", "ENT" if i % 3 == 0 else "SMB", ["US", "UK", "DE", "SG"][i % 4])
                for i in range(1, 41)
            ],
        )
        conn.execute(
            f"COPY dim_accounts TO '{(parquet_dir / 'dim_accounts.parquet').as_posix()}' (FORMAT PARQUET)"
        )

        conn.execute("CREATE TABLE dim_plans (plan_id VARCHAR, plan_tier VARCHAR, list_price DOUBLE)")
        plans = [("PLN_FREE", "FREE", 0.0), ("PLN_PRO", "PRO", 49.0), ("PLN_ENT", "ENTERPRISE", 299.0)]
        conn.executemany("INSERT INTO dim_plans VALUES (?, ?, ?)", plans)
        conn.execute(
            f"COPY dim_plans TO '{(parquet_dir / 'dim_plans.parquet').as_posix()}' (FORMAT PARQUET)"
        )

        conn.execute(
            "CREATE TABLE fct_subscriptions (sub_id VARCHAR, account_id VARCHAR, plan_id VARCHAR, bill_date DATE, mrr_amount DOUBLE, seats INTEGER)"
        )
        subs = []
        start = date(2026, 4, 1)
        for i in range(1, 161):
            acc = f"ACC_{rng.randint(1, 40):03d}"
            plan = plans[rng.randrange(len(plans))][0]
            b_date = start + timedelta(days=rng.randrange(90))
            mrr = round(rng.uniform(50.0, 900.0), 2)
            seats = rng.randint(1, 25)
            subs.append((f"SUB_{i:04d}", acc, plan, b_date, mrr, seats))
        conn.executemany("INSERT INTO fct_subscriptions VALUES (?, ?, ?, ?, ?, ?)", subs)
        conn.execute(
            f"COPY fct_subscriptions TO '{(parquet_dir / 'fct_subscriptions.parquet').as_posix()}' (FORMAT PARQUET)"
        )
    finally:
        conn.close()
    return parquet_dir
