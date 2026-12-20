"""Evaluation-only, independently authored TPC-DS sales questions. No modeling inputs."""

from .business_evaluation import Question

CHANNELS = (("store_sales", "ss"), ("catalog_sales", "cs"), ("web_sales", "ws"))


def _lines(channels):
    # Retain a group even if all of its amounts are NULL. Missing channel
    # contributions are zero only for these additive sales measures.
    return "\nUNION ALL\n".join(f"""
        SELECT '{p}' AS channel, d.d_date AS sold_on, i.i_brand, i.i_category,
               s.{p}_ext_sales_price AS amount
        FROM {table} s
        JOIN date_dim d ON s.{p}_sold_date_sk = d.d_date_sk
        JOIN item i ON s.{p}_item_sk = i.i_item_sk""" for table, p in channels)


def _question(scope, year, groups, acceptance, coverage):
    channels = CHANNELS[:1] if scope == "store" else CHANNELS
    metrics = tuple(f"total_{p}_ext_sales_price" for _, p in channels)
    amounts = [f"COALESCE(SUM(amount) FILTER (WHERE channel = '{p}'), 0)" for _, p in channels]
    if scope == "all":
        metrics = ("all_sales", *metrics)
        amounts.insert(0, "COALESCE(SUM(amount), 0)")
    keys = ", ".join(groups)
    order = ", ".join(f"{field} ASC NULLS LAST" for field in groups)
    # Use the first half for every holdout, including leap years. Do not
    # override model range limits or change the year after seeing a result.
    start = f"{year}-01-01"
    end = f"{year}-07-01" if acceptance == "holdout" else f"{year+1}-01-01"
    sql = f"""WITH lines AS ({_lines(channels)}
    )
    SELECT {keys}, {', '.join(amounts)}
    FROM lines
    WHERE sold_on >= DATE '{start}' AND sold_on < DATE '{end}'
    GROUP BY {keys}
    ORDER BY {len(groups)+1} DESC NULLS LAST, {order}"""
    return Question(
        name=f"{scope}_{year}_{'_'.join(groups)}", scope=scope, year=year, start=start, end=end,
        dimensions=tuple("item." + g for g in groups), metrics=metrics, sql=sql,
        role="sold", date="date_dim.d_date", year_field="date_dim.d_year",
        acceptance=acceptance, observed_dates={p: coverage.get(year, {}).get(p) for _, p in channels},
        required_edges=tuple(
            (table, f"{p}_{key}_sk", target, column)
            for table, p in channels
            for key, target, column in (("item", "item", "i_item_sk"), ("sold_date", "date_dim", "d_date_sk"))
        ),
    )


def questions(conn):
    """Instantiate a distinct combination using actual dates only after freezing."""
    coverage, first_half = {}, {}
    for year, channel, first, last, days, last_h1, days_h1 in conn.execute(f"""
        WITH lines AS ({_lines(CHANNELS)}
        )
        SELECT YEAR(sold_on), channel, MIN(sold_on), MAX(sold_on), COUNT(DISTINCT sold_on),
               MAX(sold_on) FILTER (WHERE MONTH(sold_on) < 7),
               COUNT(DISTINCT sold_on) FILTER (WHERE MONTH(sold_on) < 7)
        FROM lines WHERE sold_on IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2
    """).fetchall():
        coverage.setdefault(year, {})[channel] = {
            "first": first.isoformat(), "last": last.isoformat(), "distinct_days": days,
        }
        if days_h1:
            first_half.setdefault(year, {})[channel] = {
                "first": first.isoformat(), "last": last_h1.isoformat(), "distinct_days": days_h1,
            }
    yield _question("store", 1998, ("i_brand",), "A5", coverage)
    yield _question("all", 1998, ("i_brand",), "A5", coverage)
    yield _question("all", 1999, ("i_category",), "A6", coverage)
    # Prefer a new year represented in all channels, then the widest observed
    # coverage. Even a two-year fixture gets a new joint grouping.
    if not coverage:
        raise ValueError("No observed sales dates for a holdout")
    year = max(coverage, key=lambda y: (
        y not in (1998, 1999), len(coverage[y]),
        min(c["distinct_days"] for c in coverage[y].values()), y,
    ))
    yield _question("all", year, ("i_category", "i_brand"), "holdout", first_half)
