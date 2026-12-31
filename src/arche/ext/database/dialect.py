"""Small SQL dialect helpers shared by SQLite and Postgres adapters."""

from __future__ import annotations

import re

_AUTOINC = re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.IGNORECASE)
_WITHOUT_ROWID = re.compile(r"\s*\bWITHOUT\s+ROWID\b", re.IGNORECASE)
_REAL_TYPE = re.compile(r"\bREAL\b", re.IGNORECASE)


def adapt_placeholders(sql: str, dialect: str) -> str:
    """Convert unquoted ``?`` parameter placeholders to ``%s`` when targeting Postgres."""
    if dialect != "postgres" or "?" not in sql:
        return sql
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'" and not in_double:
            out.append(ch)
            if in_single and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "?" and not in_single and not in_double:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def adapt_ddl(sql: str, dialect: str) -> str:
    """Adjust portable SQLite-flavoured DDL statements for Postgres execution."""
    if dialect != "postgres":
        return sql
    updated = _AUTOINC.sub("BIGSERIAL PRIMARY KEY", sql)
    updated = _WITHOUT_ROWID.sub("", updated)
    updated = _REAL_TYPE.sub("DOUBLE PRECISION", updated)
    return updated
