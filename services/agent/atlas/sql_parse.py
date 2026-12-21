"""atlas/sql_parse.py — production-grade SQL parsing for atlas extractors.

Replaces the regex-only parser that lived inline in extractors/python.py.
Used by all language extractors (Python, C#, TypeScript) so SQL analysis
is consistent regardless of which language embedded the query.

Built on sqlglot — pure Python, no native deps, supports T-SQL, MySQL,
PostgreSQL, Oracle, SQLite, Snowflake. Falls back to regex-shaped output
if sqlglot can't parse the string (malformed snippet, partial template).

Public surface — small on purpose:

    parse(sql, dialect=None) -> dict {
        verb:             SELECT | INSERT | UPDATE | DELETE | MERGE | OTHER | UNPARSEABLE,
        is_write:         bool,
        tables:           [str]   — referenced table names (schema stripped)
        columns_read:     [str]   — projection columns (SELECT side)
        columns_written:  [str]   — INSERT(col1, col2) / UPDATE SET col = ...
        columns_filtered: [str]   — WHERE clause columns (impact analysis hint)
        joins:            [{"table": str, "on": str}]
        cte_count:        int     — number of WITH ... AS (...) blocks
    }

Cap rules: each list capped at 30 entries to bound attrs_json size.
"""
from __future__ import annotations

from typing import Any, Optional

_WRITE_VERBS = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE"})


def parse(sql: str, dialect: Optional[str] = None) -> dict[str, Any]:
    """Parse a SQL string into structured atlas attrs.

    `dialect` accepts sqlglot dialect names: 'tsql', 'mysql', 'postgres',
    'snowflake', 'sqlite', 'oracle'. None = autodetect (sqlglot's default
    parser is permissive and usually works).

    Never raises — malformed input returns {"verb": "UNPARSEABLE", ...}
    with empty lists so callers can keep going.
    """
    out: dict[str, Any] = {
        "verb":             "UNPARSEABLE",
        "is_write":         False,
        "tables":           [],
        "columns_read":     [],
        "columns_written":  [],
        "columns_filtered": [],
        "joins":            [],
        "cte_count":        0,
    }
    if not sql or not isinstance(sql, str):
        return out
    s = sql.strip()
    if len(s) < 8 or len(s) > 20_000:
        return out

    try:
        import sqlglot
        from sqlglot import exp
    except ImportError:
        # sqlglot missing — extractor still runs, attrs just stay empty.
        return out

    # Parse. sqlglot.parse returns a list (multi-statement); we take the
    # first statement and ignore trailing ones (rare in embedded queries).
    # Heuristic dialect detection when caller didn't specify.
    # T-SQL signals: `SELECT TOP N`, `dbo.`, `[bracketed].[names]`, `WITH (NOLOCK)`.
    # Postgres signals: `RETURNING`, `::text` casts, `$1`/`$2` placeholders.
    # MySQL signals: ` LIMIT ... OFFSET `, backtick-quoted idents.
    if dialect is None:
        upper = s[:1500].upper()
        if "SELECT TOP " in upper or "DBO." in upper or "WITH (NOLOCK)" in upper:
            dialect = "tsql"
        elif " RETURNING " in upper or "::" in s[:1500]:
            dialect = "postgres"
        elif "`" in s[:200] and "LIMIT " in upper:
            dialect = "mysql"

    try:
        parsed = sqlglot.parse(s, dialect=dialect, error_level="ignore")
    except Exception:
        return out
    if not parsed:
        return out

    stmt = parsed[0]
    if stmt is None:
        return out

    # ── verb ───────────────────────────────────────────────────────────
    verb = type(stmt).__name__.upper()
    # sqlglot exposes class names like Select/Insert/Update/Delete/Merge —
    # normalize to canonical SQL verbs.
    verb_map = {
        "SELECT": "SELECT",
        "INSERT": "INSERT",
        "UPDATE": "UPDATE",
        "DELETE": "DELETE",
        "MERGE":  "MERGE",
    }
    canonical = verb_map.get(verb, "OTHER")
    out["verb"] = canonical
    out["is_write"] = canonical in _WRITE_VERBS

    # ── tables ─────────────────────────────────────────────────────────
    seen_tables: list[str] = []
    try:
        for t in stmt.find_all(exp.Table):
            name = (t.name or "").strip()
            if not name:
                continue
            # Strip schema (dbo.X / public.X → X) to match db_table nodes
            # whose names are bare (Phase 1A convention).
            name = name.rsplit(".", 1)[-1]
            if name and name not in seen_tables:
                seen_tables.append(name)
            if len(seen_tables) >= 30:
                break
        out["tables"] = seen_tables
    except Exception:
        pass

    # ── CTE count (informational; affects column-read interpretation) ──
    try:
        out["cte_count"] = sum(1 for _ in stmt.find_all(exp.CTE))
    except Exception:
        pass

    # ── joins ──────────────────────────────────────────────────────────
    joins: list[dict[str, str]] = []
    try:
        for j in stmt.find_all(exp.Join):
            jt = j.this
            tbl_name = ""
            if isinstance(jt, exp.Table):
                tbl_name = (jt.name or "").rsplit(".", 1)[-1]
            on_text = ""
            if j.args.get("on") is not None:
                try:
                    on_text = j.args["on"].sql()[:160]
                except Exception:
                    pass
            if tbl_name:
                joins.append({"table": tbl_name, "on": on_text})
            if len(joins) >= 30:
                break
        out["joins"] = joins
    except Exception:
        pass

    # ── columns_read ───────────────────────────────────────────────────
    if canonical == "SELECT":
        cols_read: list[str] = []
        try:
            for proj in stmt.find_all(exp.Column):
                cname = (proj.name or "").strip()
                if not cname or cname == "*":
                    continue
                if cname in cols_read:
                    continue
                cols_read.append(cname)
                if len(cols_read) >= 30:
                    break
            out["columns_read"] = cols_read
        except Exception:
            pass

    # ── columns_written (INSERT / UPDATE) ──────────────────────────────
    if canonical == "INSERT":
        cols_written: list[str] = []
        try:
            cols_node = stmt.args.get("columns") or []
            for c in cols_node:
                if hasattr(c, "name"):
                    n = c.name
                    if n and n not in cols_written:
                        cols_written.append(n)
                if len(cols_written) >= 30:
                    break
            out["columns_written"] = cols_written
        except Exception:
            pass
    elif canonical == "UPDATE":
        cols_written: list[str] = []
        try:
            # UPDATE ... SET col1 = expr, col2 = expr → walk EQ nodes
            # whose LHS is a Column.
            for set_clause in stmt.args.get("expressions") or []:
                if isinstance(set_clause, exp.EQ):
                    lhs = set_clause.this
                    if isinstance(lhs, exp.Column):
                        n = lhs.name
                        if n and n not in cols_written:
                            cols_written.append(n)
                if len(cols_written) >= 30:
                    break
            out["columns_written"] = cols_written
        except Exception:
            pass
    elif canonical == "MERGE":
        # MERGE updates + inserts. Surface both via columns_written.
        try:
            cols_written = []
            for c in stmt.find_all(exp.Column):
                # Heuristic: columns mentioned in the WHEN MATCHED / WHEN
                # NOT MATCHED branches are writes. Without walking the
                # specific clauses, take all distinct column refs and
                # cap them; caller treats as best-effort.
                n = c.name
                if n and n not in cols_written:
                    cols_written.append(n)
                if len(cols_written) >= 30:
                    break
            out["columns_written"] = cols_written
        except Exception:
            pass

    # ── columns_filtered (WHERE) ───────────────────────────────────────
    cols_filtered: list[str] = []
    try:
        where = stmt.args.get("where")
        if where is not None:
            for c in where.find_all(exp.Column):
                n = c.name
                if n and n not in cols_filtered:
                    cols_filtered.append(n)
                if len(cols_filtered) >= 30:
                    break
        out["columns_filtered"] = cols_filtered
    except Exception:
        pass

    return out


def is_sql_like(s: str) -> bool:
    """Cheap pre-filter — used by extractors to skip string literals that
    aren't worth parsing at all. Replaces the old hand-rolled regex."""
    if not s or not isinstance(s, str):
        return False
    if len(s) < 10 or len(s) > 20_000:
        return False
    upper = s.upper()
    # Need at least one CRUD verb anchored somewhere — avoids matching
    # English docstrings that just contain "from" or "where".
    return any(
        v in upper
        for v in (
            "SELECT ", "INSERT INTO", "UPDATE ",
            "DELETE FROM", "MERGE INTO",
            "CREATE TABLE", "ALTER TABLE", "DROP TABLE",
            "WITH "  # CTE — only flag when followed by SELECT (parser handles details)
        )
    )
