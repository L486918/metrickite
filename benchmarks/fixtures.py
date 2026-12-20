"""Deterministic raw inputs. No FKs, reference answers or evaluation queries."""


def star(*, renamed: bool) -> str:
    if renamed:
        fact, product, calendar = "receipts", "product", "calendar"
        line, item, day, p, d = "rc_order_no", "rc_product_key", "rc_sold_calendar_key", "pr_", "cl_"
        sku, date = "pr_product_key", "cl_calendar_key"
        # Two versions of each business code, with a brand change mid-year.
        history = ", pr_code VARCHAR, pr_valid_to DATE"
        attributes = """
            CASE WHEN (i + i // 60) % 60 <> 0 THEN 'brand-' || ((i + i // 60) % 60) END,
            CASE WHEN i < 60 THEN DATE '1997-01-01' ELSE DATE '1998-07-01' END,
            10 + i * 0.15, 'sku-' || (i % 60), CASE WHEN i < 60 THEN DATE '1998-07-01' END
        """
        version = "i % 60 + CASE WHEN DATE '1997-01-01' + (i // 2)::INTEGER >= DATE '1998-07-01' THEN 60 ELSE 0 END"
    else:
        fact, product, calendar = "fact_receipts", "dim_product", "dim_calendar"
        line, item, day, p, d = "order_no", "product_id", "calendar_id", "", ""
        sku, date = item, day
        history = ""
        attributes = """
            CASE WHEN i % 60 <> 0 THEN 'brand-' || (i % 60) END,
            DATE '1995-01-01' + (i % 7)::INTEGER, 10 + i * 0.15
        """
        version = "i % 120"

    # Disjoint key ranges. More distinct fact dates than the default sample,
    # more dates than receipts, repeated brands, and one NULL brand group.
    return f"""
        CREATE TABLE {product} (
            {sku} INTEGER PRIMARY KEY, {p}brand VARCHAR, {p}valid_from DATE,
            {p}list_price DECIMAL(12,2){history}
        );
        INSERT INTO {product}
        SELECT i + 10000, {attributes}
        FROM range(120) r(i);
        CREATE TABLE {calendar} (
            {date} INTEGER PRIMARY KEY, {d}day DATE, {d}year INTEGER
        );
        INSERT INTO {calendar}
        SELECT i + 20000, dt, year(dt)
        FROM (SELECT i, DATE '1997-01-01' + i::INTEGER AS dt FROM range(3653) r(i));
        CREATE TABLE {fact} (
            {line} INTEGER, {item} INTEGER, {day} INTEGER, amount DECIMAL(12,2), booking_year INTEGER,
            PRIMARY KEY ({line}, {item})
        );
        INSERT INTO {fact}
        SELECT 30000 + i // 2, 10000 + {version}, 20000 + i // 2,
               1 + (i % 127) * 0.13, year(DATE '1997-01-01' + (i // 2)::INTEGER)
        FROM range(2400) r(i);
    """


AMBIGUOUS = """
    CREATE TABLE dim_member (actor_id INTEGER PRIMARY KEY, team VARCHAR, party_id INTEGER UNIQUE);
    CREATE TABLE dim_operator (actor_id INTEGER PRIMARY KEY, department VARCHAR, party_key INTEGER UNIQUE);
    INSERT INTO dim_member SELECT i, 'team-' || (i % 3), 1000 + i FROM range(24) r(i);
    INSERT INTO dim_operator SELECT CASE WHEN i < 12 THEN i ELSE i + 12 END,
        'dept-' || (i % 4), 1023 - i FROM range(24) r(i);

    CREATE TABLE dim_zone (zone_id INTEGER PRIMARY KEY, region VARCHAR, x INTEGER UNIQUE);
    INSERT INTO dim_zone SELECT 100 + i, 'area-' || (i % 5), 2000 + i FROM range(40) r(i);
    CREATE TABLE dim_flag AS SELECT 200 + i % 5 AS flag_id, 'flag-' || (i % 2) AS label
        FROM range(10) r(i);
    CREATE TABLE dim_segment (segment_id INTEGER, market_id INTEGER,
                              PRIMARY KEY (segment_id, market_id));
    -- The incomplete key happens to be unique in this snapshot.
    INSERT INTO dim_segment SELECT 300 + i, i // 7 FROM range(14) r(i);

    CREATE TABLE fact_events AS
        SELECT 500 + i AS event_id, i % 12 AS actor_id,
               1000 + i % 24 AS party_fk, 2000 + i % 40 AS x,
               100 + i % 40 AS batch_id, 200 + i % 5 AS flag_id,
               300 + i % 7 AS segment_id, 'source-' || (i % 3) AS channel,
               (i * 0.23)::DECIMAL(12,2) AS amount
        FROM range(240) r(i);
"""

DAILY = {"star": star(renamed=False), "renamed": star(renamed=True), "ambiguous": AMBIGUOUS}
