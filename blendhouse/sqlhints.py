"""Hints about SQL that runs but probably doesn't say what was meant.

``SELECT host os FROM hosts`` is valid SQL: with no comma, ``os`` is an *alias* — the query returns one column
called ``os`` holding the hosts, and the real ``os`` column seems to vanish. :func:`missing_commas` finds a bare
column followed by a name with no ``AS`` between them, so the SQL tab and the notebook's SQL cells can say so
next to the result. Writing ``AS`` (``host AS os``) keeps a rename on purpose and silences the hint.
"""
from __future__ import annotations

import re
from typing import Dict, List

_AS = re.compile(r"\bas\b", re.IGNORECASE)


def missing_commas(sql: str) -> List[Dict[str, str]]:
    """``[{column, alias, text, message}]`` for every ``<column> <name>`` written without ``AS`` in a SELECT
    list. Never raises: SQL sqlglot can't read gives no hints."""
    try:
        import sqlglot
        from sqlglot import exp
    except ImportError:  # pragma: no cover — sqlglot is a dependency
        return []
    try:
        trees = sqlglot.parse(sql or "", read="duckdb")
    except Exception:  # noqa: BLE001 — a hint is optional; DuckDB reports real syntax errors itself
        return []
    hints: List[Dict[str, str]] = []
    seen = set()
    for tree in trees:
        if tree is None:
            continue
        for select in tree.find_all(exp.Select):
            for item in select.expressions:
                if not isinstance(item, exp.Alias) or not isinstance(item.this, exp.Column):
                    continue
                alias = item.args.get("alias")
                column = item.this.args.get("this")
                start = (getattr(alias, "meta", None) or {}).get("start")
                end = (getattr(column, "meta", None) or {}).get("end")
                if start is None or end is None or start <= end:
                    continue
                between = sql[end + 1:start]
                if _AS.search(between) or between.strip(" \t\r\n\"`"):
                    continue  # written with AS, or something else sits between them
                starts = [i.meta["start"] for i in item.this.find_all(exp.Identifier) if (i.meta or {}).get("start") is not None]
                stop = (alias.meta or {}).get("end", start + len(alias.name) - 1) + 1
                written = sql[min(starts, default=start):stop]
                key = (item.this.sql(dialect="duckdb"), alias.name, start)
                if key in seen:
                    continue
                seen.add(key)
                text = " ".join(written.split())
                hints.append({
                    "column": item.this.sql(dialect="duckdb"),
                    "alias": alias.name,
                    "text": text,
                    "message": (f"“{text}” reads as {item.this.sql(dialect='duckdb')} AS {alias.name} — one column "
                                f"named {alias.name}. A missing comma? Write AS to keep the rename."),
                })
    return hints


__all__ = ["missing_commas"]
