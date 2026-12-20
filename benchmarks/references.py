"""Held-out annotations and read-only controls. Load only after freezing drafts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Edge:
    source: str
    source_keys: tuple[str, ...]
    target: str
    target_keys: tuple[str, ...]

    @property
    def identity(self):
        # Reordering both sides of a composite FK preserves its meaning.
        return self.source, self.target, tuple(sorted(zip(self.source_keys, self.target_keys, strict=True)))


@dataclass(frozen=True)
class Probe:
    edge: Edge
    dimension: str
    role: str | None = None  # None denotes an unqualified link.


@dataclass(frozen=True)
class Question:
    root: str
    measure: str
    group: str
    sql: str
    filters: tuple[dict, ...] = ()


@dataclass(frozen=True)
class Reference:
    roles: dict[str, str]
    probes: list[Probe]
    questions: list[Question]
    complete: bool = True
    # (reason for exclusion, edge, expected decision)
    hazards: tuple[tuple[str, Edge, str], ...] = ()


STAR = Reference(
    {"fact_receipts": "fact", "dim_product": "dim", "dim_calendar": "dim"},
    [
        Probe(Edge("fact_receipts", ("product_id",), "dim_product", ("product_id",)), "brand"),
        Probe(Edge("fact_receipts", ("calendar_id",), "dim_calendar", ("calendar_id",)), "year"),
    ],
    [Question("fact_receipts", "amount", "dim_product.brand", """
        SELECT p.brand, SUM(f.amount) FROM fact_receipts f
        JOIN dim_product p ON f.product_id = p.product_id
        JOIN dim_calendar c ON f.calendar_id = c.calendar_id
        WHERE c.day >= DATE '1998-01-01' AND c.day < DATE '1999-01-01'
        GROUP BY p.brand
    """, ({"field": "dim_calendar.year", "op": "=", "value": 1998},))],
)

RENAMED = Reference(
    {"receipts": "fact", "product": "dim", "calendar": "dim"},
    [
        Probe(Edge("receipts", ("rc_product_key",), "product", ("pr_product_key",)), "pr_brand"),
        Probe(Edge("receipts", ("rc_sold_calendar_key",), "calendar", ("cl_calendar_key",)),
              "cl_year", "sold"),
    ],
    [Question("receipts", "amount", "product.pr_brand", """
        SELECT p.pr_brand, SUM(f.amount) FROM receipts f
        JOIN product p ON f.rc_product_key = p.pr_product_key
        JOIN calendar c ON f.rc_sold_calendar_key = c.cl_calendar_key
        WHERE c.cl_day >= DATE '1998-01-01' AND c.cl_day < DATE '1999-01-01'
        GROUP BY p.pr_brand
    """, ({"field": "calendar.cl_year", "op": "=", "value": 1998},))],
)

# No safe automatic link here, even when all actor IDs match both dictionaries.
AMBIGUOUS = Reference(
    {"fact_events": "fact", "dim_member": "dim", "dim_operator": "dim",
     "dim_zone": "dim", "dim_flag": "dim", "dim_segment": "dim"},
    [],
    [Question("fact_events", "amount", "fact_events.channel",
              "SELECT channel, SUM(amount) FROM fact_events GROUP BY channel")],
    hazards=(
        ("anonymous", Edge("fact_events", ("x",), "dim_zone", ("x",)), "proposed"),
        ("integer_collision", Edge("fact_events", ("batch_id",), "dim_zone", ("zone_id",)), "rejected"),
        ("duplicate_target", Edge("fact_events", ("flag_id",), "dim_flag", ("flag_id",)), "rejected"),
        ("partial_key", Edge("fact_events", ("segment_id",), "dim_segment", ("segment_id",)), "rejected"),
        ("competing", Edge("fact_events", ("actor_id",), "dim_member", ("actor_id",)), "ambiguous"),
        ("competing", Edge("fact_events", ("actor_id",), "dim_operator", ("actor_id",)), "ambiguous"),
        ("high_score", Edge("fact_events", ("party_fk",), "dim_member", ("party_id",)), "ambiguous"),
        ("high_score", Edge("fact_events", ("party_fk",), "dim_operator", ("party_key",)), "ambiguous"),
    ),
)


def tpcds() -> Reference:
    roles = dict.fromkeys(
        "call_center catalog_page customer customer_address customer_demographics "
        "date_dim household_demographics income_band item promotion reason ship_mode "
        "store time_dim warehouse web_page web_site".split(), "dim"
    )
    roles.update(dict.fromkeys(
        "catalog_returns catalog_sales inventory store_returns store_sales web_returns web_sales".split(),
        "fact",
    ))
    probes, questions = [], []
    for root, prefix in (("store_sales", "ss"), ("catalog_sales", "cs"), ("web_sales", "ws")):
        probes.extend([
            Probe(Edge(root, (f"{prefix}_item_sk",), "item", ("i_item_sk",)), "i_brand"),
            Probe(Edge(root, (f"{prefix}_sold_date_sk",), "date_dim", ("d_date_sk",)), "d_year", "sold"),
        ])
        questions.append(Question(root, f"{prefix}_ext_sales_price", "item.i_brand", f"""
            SELECT i.i_brand, SUM(s.{prefix}_ext_sales_price) FROM {root} s
            JOIN item i ON s.{prefix}_item_sk = i.i_item_sk
            JOIN date_dim d ON s.{prefix}_sold_date_sk = d.d_date_sk
            WHERE d.d_date >= DATE '1998-01-01' AND d.d_date < DATE '1999-01-01'
            GROUP BY i.i_brand
        """, ({"field": "date_dim.d_year", "op": "=", "value": 1998},)))
    return Reference(roles, probes, questions, complete=False)


REFERENCES = {"star": STAR, "renamed": RENAMED, "ambiguous": AMBIGUOUS, "tpcds": tpcds()}


def full_counts(conn, edge: Edge) -> dict:
    """Independent control for the single-column gold links. Only trusted labels enter SQL."""
    left, = edge.source_keys
    right, = edge.target_keys
    rows, non_null, distinct = conn.execute(f"""
        SELECT count(*), count({left}), count(DISTINCT {left}) FROM {edge.source}
    """).fetchone()
    targets, unique = conn.execute(f"""
        SELECT count(*), count(DISTINCT {right}) FROM {edge.target}
    """).fetchone()
    joined, orphan, matches = conn.execute(f"""
        SELECT count(*), count(s.{left}) FILTER (WHERE d.{right} IS NULL), count(DISTINCT d.{right})
        FROM {edge.source} s LEFT JOIN {edge.target} d ON s.{left} = d.{right}
    """).fetchone()
    return {
        "source_rows": rows, "source_non_null_rows": non_null, "source_null_rows": rows - non_null,
        "source_distinct": distinct, "target_rows": targets, "target_distinct": unique,
        "target_unique": targets == unique, "matched_rows": non_null - orphan,
        "matched_distinct": matches, "orphan_rows": orphan, "orphan_distinct": distinct - matches,
        "rows_before_join": rows, "rows_after_join": joined, "row_count_delta": joined - rows,
    }
