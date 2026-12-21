"""Shared types + helpers for endpoint -> table linkage (see atlas/links/__init__.py)."""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

READ, WRITE = "read", "write"
MAX_DEPTH = 4            # handler = depth 0; follow at most 4 call hops below it
MAX_VISITS = 400         # per-endpoint cap on analysed method bodies


@dataclass
class Access:
    """One provable data access reached from an endpoint handler."""
    table: str                 # physical table name (best effort: explicit mapping > convention)
    op: str                    # read | write
    file: str                  # evidence: file of the data-access expression
    line: int                  # evidence: 1-based line
    confidence: float
    entity: str = ""           # ORM model / entity class ('' for raw SQL)
    source: str = ""           # ef | sql | django | sqlalchemy | prisma | typeorm | sequelize | knex | repo
    via: tuple = ()            # handler -> ... -> method where the access happens

    def key(self) -> tuple:
        return (self.table.lower(), self.op)

    def to_dict(self) -> dict:
        d = {"table": self.table, "op": self.op, "file": self.file, "line": self.line,
             "confidence": round(float(self.confidence), 3), "source": self.source}
        if self.entity:
            d["entity"] = self.entity
        if self.via:
            d["via"] = list(self.via)[:6]
        return d


@dataclass
class EndpointLinks:
    status: str = "none"       # resolved | unresolved | none (handler analysed, no data access)
    accesses: list = field(default_factory=list)
    reason: str = ""
    unresolved: list = field(default_factory=list)   # call sites we could not follow (capped)

    def add(self, a: Access) -> None:
        for i, b in enumerate(self.accesses):
            if b.key() == a.key():
                if a.confidence > b.confidence or (a.confidence == b.confidence and len(a.via) < len(b.via)):
                    self.accesses[i] = a
                return
        self.accesses.append(a)

    def note_unresolved(self, what: str) -> None:
        if what and what not in self.unresolved and len(self.unresolved) < 16:
            self.unresolved.append(what)

    def finish(self) -> "EndpointLinks":
        if self.accesses:
            self.status = "resolved"
        elif self.unresolved or self.reason:
            self.status = "unresolved"
            if not self.reason:
                self.reason = "unfollowed calls: " + ", ".join(self.unresolved[:4])
        else:
            self.status = "none"
        self.accesses.sort(key=lambda a: (a.table.lower(), a.op))
        return self

    def to_attrs(self, cap: int = 40) -> dict:
        d = {"status": self.status, "tables": [a.to_dict() for a in self.accesses[:cap]],
             "analyzer": "atlas.links/1"}
        if len(self.accesses) > cap:
            d["truncated"] = True
        if self.reason:
            d["reason"] = self.reason[:200]
        if self.unresolved:
            d["unresolved_calls"] = self.unresolved[:8]
        return d


class Lines:
    def __init__(self, text: str):
        self.nl = [m.start() for m in re.finditer("\n", text)]

    def __call__(self, pos: int) -> int:
        return bisect.bisect_left(self.nl, pos) + 1


# ---------------------------------------------------------------------------
# SQL: tables + read/write per table (regex, deterministic, stdlib)
# ---------------------------------------------------------------------------

_SQL_START_RE = re.compile(
    r"^\s*\(?\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|REPLACE|TRUNCATE|UPSERT)\b", re.IGNORECASE)
_SQL_NAME = r"((?:[\[\]\"\x60\w$]+\.){0,2}[\[\]\"\x60\w$]+)"
_SQL_WRITE_RE = re.compile(
    r"\bINSERT\s+(?:IGNORE\s+)?(?:INTO\s+)?" + _SQL_NAME
    + r"|\bUPDATE\s+" + _SQL_NAME + r"(?:\s+(?:AS\s+)?\w+)?\s+SET\b"
    + r"|\bDELETE\s+(?:TOP\s*\(\s*\d+\s*\)\s+)?(?:FROM\s+)?" + _SQL_NAME
    + r"|\bMERGE\s+(?:INTO\s+)?" + _SQL_NAME
    + r"|\bREPLACE\s+INTO\s+" + _SQL_NAME
    + r"|\bTRUNCATE\s+(?:TABLE\s+)?" + _SQL_NAME,
    re.IGNORECASE)
_SQL_READ_RE = re.compile(r"\b(?:FROM|JOIN|USING)\s+" + _SQL_NAME, re.IGNORECASE)
_SQL_CTE_RE = re.compile(r"(?:\bWITH|,)\s*(?:RECURSIVE\s+)?(\w+)\s*(?:\([^()]*\))?\s+AS\s*\(", re.IGNORECASE)
_SQL_KEYWORDS = {
    "select", "where", "set", "values", "lateral", "unnest", "only", "table", "into", "from", "join",
    "inner", "left", "right", "outer", "cross", "on", "as", "and", "or", "not",
    "dual", "generate_series", "json_table", "openjson", "string_split", "inserted", "deleted",
    "excluded", "new", "old", "top", "distinct", "case", "when", "then", "else", "end", "null",
    "the", "a", "an", "your", "this", "that", "our", "my", "his", "her", "their", "its", "these", "those", "which",
}


# "SELECT <projection>": rejects English UI strings ("Select the best option from the list")
_SELECT_HEAD_RE = re.compile(
    r"^\s*\(?\s*SELECT\s+(?:DISTINCT\s+|ALL\s+|TOP\s*\(?\s*\d+\s*\)?\s+(?:PERCENT\s+)?)?"
    r"(?:\*|\d|\(|'|CASE\b|[\w.\[\]\"\x60@$]+\s*(?:,|\(|\bFROM\b|\bAS\b|[-+*/=|]|$)"
    r"|[\w.\[\]\"\x60]+\s+[\w\[\]\"\x60]+\s*(?:,|\bFROM\b))",
    re.IGNORECASE)


def sql_clean_name(raw: str) -> str:
    s = raw.strip().rstrip(",;)")
    s = s.split(".")[-1]
    return s.strip("[]\"\x60")


def looks_like_sql(s: str) -> bool:
    if not s or len(s) < 12 or len(s) > 40_000:
        return False
    m = _SQL_START_RE.match(s)
    if not m:
        return False
    verb = m.group(1).upper()
    if verb == "SELECT":
        return bool(_SELECT_HEAD_RE.match(s)) and bool(re.search(r"\bFROM\s+[\[\]\"\x60\w]", s, re.IGNORECASE))
    if verb == "UPDATE":
        return bool(re.search(r"\bSET\b", s, re.IGNORECASE))
    if verb == "DELETE":
        return bool(re.search(r"^\s*\(?\s*DELETE\s+(?:TOP\s*\(\s*\d+\s*\)\s+)?(?:FROM\s+[\[\]\"\x60\w.]+\s*(?:$|;|\bWHERE\b|\bAS\b|\bUSING\b|\bOUTPUT\b|\bRETURNING\b|\w+\s+WHERE\b|\bFROM\b|\bJOIN\b)"
                              r"|[\[\]\"\x60\w.]+\s+(?:FROM|WHERE|OUTPUT)\b)", s, re.IGNORECASE))
    if verb == "INSERT":
        return bool(re.search(r"\bINSERT\s+(IGNORE\s+)?INTO\s+[\[\]\"\x60\w]", s, re.IGNORECASE))
    if verb == "WITH":
        return bool(re.search(r"\bAS\s*\(\s*SELECT\b", s, re.IGNORECASE))
    return True


def sql_tables(sql: str) -> list[tuple[str, str]]:
    """[(table, read|write)] referenced by one SQL string. Write targets win over
    reads of the same table; CTE names, table variables and keywords are dropped."""
    if not looks_like_sql(sql):
        return []
    text = re.sub(r"--[^\n]*|/\*[\s\S]*?\*/", " ", sql)
    ctes = {m.group(1).lower() for m in _SQL_CTE_RE.finditer(text)}
    out: dict[str, str] = {}
    spans = []
    for m in _SQL_WRITE_RE.finditer(text):
        raw = next(g for g in m.groups() if g)
        name = sql_clean_name(raw)
        spans.append(m.span())
        if _ok_table(name, ctes):
            out[name] = WRITE
    for m in _SQL_READ_RE.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        name = sql_clean_name(m.group(1))
        if _ok_table(name, ctes) and name not in out:
            out[name] = READ
    return sorted(out.items())


def _ok_table(name: str, ctes: set) -> bool:
    if not name or not re.match(r"^[A-Za-z_][\w$]*$", name):
        return False
    low = name.lower()
    return low not in _SQL_KEYWORDS and low not in ctes


# ---------------------------------------------------------------------------
# Verb classification for repository-style method names
# ---------------------------------------------------------------------------

_WRITE_NAME_RE = re.compile(
    r"^(?:add|insert|create|update|delete|remove|save|upsert|put|patch|bulk|attach|modify|edit|"
    r"store|persist|archive|restore|increment|decrement|purge|truncate|destroy|softdelete|"
    r"merge|replace)",
    re.IGNORECASE)
_READ_NAME_RE = re.compile(
    r"^(?:get|find|list|all|query|search|fetch|load|read|count|exists|any|first|single|where|select|"
    r"page|paged|filter|lookup|has|contains|sum|max|min|average|retrieve|browse|by|table|entities|"
    r"queryable|as|include|top|last|distinct|group|aggregate|check|view|show|to)",
    re.IGNORECASE)


def op_from_method_name(name: str):
    n = (name or "").lstrip("_")
    if _WRITE_NAME_RE.match(n):
        return WRITE
    if _READ_NAME_RE.match(n):
        return READ
    return None


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    return s.lower()


def norm_table(name: str) -> str:
    return (name or "").strip().strip("[]\"\x60").split(".")[-1].lower()
