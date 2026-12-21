"""Source-level lint: admin endpoints must read DB rows by name, not index.

Background
----------
db.py configures the connection with `cursor_factory=RealDictCursor`,
so every `cur.fetchone()` / `cur.fetchall()` returns dict-like rows
keyed by COLUMN NAME. Positional access (`row[0]`, `r[1]`) raises
`KeyError: <integer>` — every call. This is exactly what broke
`/api/admin/specs/{id}/cost` until 2026-06-07 (returned
`{"ok": false, "error": "KeyError: 0"}` for every spec).

The integration test in `test_admin_specs_endpoints_integration.py`
catches drift against a real Postgres. This source-level test catches
drift against `git diff` — it runs with zero infrastructure and fails
the second a positional access pattern reappears in any admin handler.

Scope
-----
Just the admin-spec endpoints that talk to costs / specs / todos /
milestones / audit_log via `cur.fetch*` and `RealDictCursor`. Other
modules (notably `db.py` itself, where cursor-factory choice matters
and `_psycopg2.connect` returns a different shape under some
test-time mocks) are exempt.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

# Files where positional cursor access is BANNED.
_GUARDED_FILES = [
    "api/admin.py",
    "api/admin_specs_lifecycle.py",
    "api/admin_spec_timeline.py",
    "api/admin_costs.py",
    "api/admin_benchmark.py",
]


# A "positional access" pattern is `row[<int>]` or `r[<int>]` where the
# var on the left was bound by `for <var> in cur.fetchall()`,
# `<var> = cur.fetchone()`, or `<var>, ... = cur.fetchone()`. Rather
# than full data-flow analysis, we use a conservative grep: any
# `<word>[<int>]` access where the word matches one of the common
# row-binding names (`r`, `row`, `rec`, `_r`, `_row`) in a file that
# also uses RealDictCursor (transitively via `db.get_cursor()`).
_AGENT_ROOT = Path(__file__).resolve().parents[1]
_POSITIONAL_RE = re.compile(
    r"\b(row|r|rec|_r|_row|hit)\[(\d+)\]"
)


def _strip_strings_and_comments(src: str) -> str:
    """Drop string literals and comments so a SQL comment like
    `SELECT 1::int -- row[0] is fine` doesn't trigger the check."""
    # Drop # comments.
    src = re.sub(r"#[^\n]*", "", src)
    # Drop triple-quoted strings (SQL blocks live here).
    src = re.sub(r"'''[\s\S]*?'''", "''", src)
    src = re.sub(r'"""[\s\S]*?"""', '""', src)
    # Drop single-quoted and double-quoted strings on ONE line. The pattern
    # must not cross newlines: an apostrophe inside a double-quoted string
    # (e.g. "workspace's") used to open a fake single-quoted "string" running
    # to the next apostrophe hundreds of lines later, silently hiding real
    # positional accesses (W1 2026-10-20: 20 atlas sites were masked).
    src = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', src)
    src = re.sub(r"'(?:[^'\\\n]|\\.)*'", "''", src)
    return src


# `(x.get("k") if isinstance(x, dict) else x[0])` reads by name for dict rows
# and only falls back to the index for tuple cursors - safe either way.
_DUAL_SHAPE_RE = re.compile(r"isinstance\((\w+),\s*dict\)\s*else\s*(\w+)\[\d+\]")


@pytest.mark.parametrize("rel_path", _GUARDED_FILES)
def test_admin_handler_has_no_positional_cursor_access(rel_path: str):
    """Fail the build if any guarded admin handler reads cursor rows
    by integer index. RealDictCursor returns dicts; positional access
    raises KeyError at request time.

    To silence a false positive (e.g. on a numpy array slice), rename
    the binding away from `row` / `r` / `rec` — this guard only catches
    the common row-loop names."""
    src_path = _AGENT_ROOT / rel_path
    if not src_path.exists():
        pytest.skip(f"{rel_path} not present in this checkout — skipping")

    src_clean = _strip_strings_and_comments(src_path.read_text(encoding="utf-8"))

    # Only enforce on files that go through db.get_cursor() — that's
    # what configures RealDictCursor. A handler that doesn't touch the
    # DB at all (or uses a different cursor) is exempt.
    if "db.get_cursor" not in src_clean and "_db.get_cursor" not in src_clean:
        pytest.skip(f"{rel_path} doesn't use db.get_cursor — guard not applicable")

    hits = []
    for lineno, line in enumerate(src_clean.splitlines(), 1):
        dual = {a for a, b in _DUAL_SHAPE_RE.findall(line) if a == b}
        for m in _POSITIONAL_RE.finditer(line):
            if m.group(1) in dual:
                continue
            hits.append((lineno, m.group(0), line.strip()[:120]))

    assert not hits, (
        f"\n{rel_path} contains positional cursor access on what looks "
        f"like a RealDictCursor row. RealDictCursor returns dicts; "
        f"row[0] raises KeyError at request time. This is the C4 bug "
        f"that broke /api/admin/specs/{{id}}/cost on 2026-06-07.\n\n"
        f"Hits:\n" + "\n".join(
            f"  line {ln}: {match}  →  {ctx}" for ln, match, ctx in hits[:10]
        ) + (
            f"\n  ... and {len(hits) - 10} more" if len(hits) > 10 else ""
        ) + "\n\nFix: read by name. Add a SQL alias to each projection "
        "(e.g. `COUNT(*) AS rows_n`) and access with `row.get(\"rows_n\")`."
    )
