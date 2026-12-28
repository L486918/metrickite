"""SQL and dbt JOIN lineage hint extraction for candidate relationship discovery."""

from __future__ import annotations

from pathlib import Path
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


JoinHints = dict[tuple[str, str, str, str], set[str]]

_DBT_REF_RE = re.compile(r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
_DBT_SOURCE_RE = re.compile(
    r"\{\{\s*source\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}"
)


def extract_sql_join_hints(sql_dir: Path) -> JoinHints:
    """Keep the provenance of each equi-join, including joins seen in both sources."""
    hints: JoinHints = {}
    if not sql_dir.is_dir():
        return hints

    for sql_file in sorted(sql_dir.rglob("*.sql")):
        try:
            text = sql_file.read_text(encoding="utf-8")
        except OSError:
            continue
        # Tag template references before parsing. One file can contain both plain
        # SQL and dbt joins, even for the same pair of tables.
        dbt_tables: dict[str, str] = {}

        def tag_reference(match: re.Match[str]) -> str:
            tag = f"__mk_dbt_ref_{len(dbt_tables)}"
            dbt_tables[tag] = match.group(1).lower()
            return tag

        cleaned = _DBT_REF_RE.sub(tag_reference, text)
        cleaned = _DBT_SOURCE_RE.sub(tag_reference, cleaned)
        # Skip remaining Jinja blocks while still attempting SQL parsing when clean
        cleaned = re.sub(r"\{\%.*?\%\}", " ", cleaned, flags=re.DOTALL)
        cleaned = re.sub(r"\{\{.*?\}\}", " ", cleaned, flags=re.DOTALL)
        try:
            statements = sqlglot.parse(cleaned, read="duckdb")
        except ParseError:
            continue

        for stmt in statements:
            if stmt is None:
                continue
            alias_map: dict[str, tuple[str, bool]] = {}
            for tbl in stmt.find_all(exp.Table):
                t_name = tbl.name
                if not t_name:
                    continue
                raw = t_name.lower()
                name = dbt_tables.get(raw, raw)
                alias_map[tbl.alias_or_name.lower()] = (name, raw in dbt_tables)
                alias_map.setdefault(name, (name, raw in dbt_tables))

            for join in stmt.find_all(exp.Join):
                on_expr = join.args.get("on")
                if on_expr is None:
                    continue
                for eq in on_expr.find_all(exp.EQ):
                    left = eq.left
                    right = eq.right
                    if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                        continue
                    if not (left.table and right.table and left.name and right.name):
                        continue
                    l_alias, r_alias = left.table.lower(), right.table.lower()
                    lt, l_dbt = alias_map.get(l_alias, (l_alias, False))
                    rt, r_dbt = alias_map.get(r_alias, (r_alias, False))
                    lc = left.name.lower()
                    rc = right.name.lower()
                    if lt != rt:
                        source = "dbt" if l_dbt or r_dbt else "sql"
                        hints.setdefault((lt, lc, rt, rc), set()).add(source)
                        hints.setdefault((rt, rc, lt, lc), set()).add(source)
    return hints
