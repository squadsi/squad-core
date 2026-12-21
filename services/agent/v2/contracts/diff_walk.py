"""Unified-diff line walk shared by the context-aware language extractors.

The C# adapter's 2026-09-06 rewrite walked every line of the diff (added +
context) so a class-level prefix outside the hunk still reaches the added
method. The Java / Go / Ruby / PHP adapters need the same walk (a Spring
`@RequestMapping` on a context line, a chi `r.Route("/prefix", …)` opened
above the hunk), so the walk lives here instead of being copied per adapter.

Hardened against the shapes the extractor audit found (2026-09-06, PR 461):

  * CRLF line endings — `\\r` is stripped from every line, so an attribute /
    route literal never carries a trailing carriage return into the regexes.
  * `@@ -a,b +c,d @@ <trailing text>` — the header is parsed with a STRICT
    regex (not a first-`+digits` search) and the trailing function-context
    text is surfaced as a kind-`"@"` row so a walker can seed its enclosing
    class / block from it.
  * `\\ No newline at end of file` markers and `diff --git` / `index` /
    `+++` / `---` metadata rows are skipped, never mistaken for code.
"""

from __future__ import annotations

import re

_TRUTHY = {"1", "true", "yes", "on"}


# `@@ -a[,b] +c[,d] @@[ trailing text]`
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<new>\d+)(?:,\d+)? @@(?P<ctx>.*)$")
_META_PREFIXES = ("+++", "---", "diff ", "index ", "\\ ", "new file mode",
                  "deleted file mode", "similarity index", "rename from",
                  "rename to", "old mode", "new mode", "Binary files")


def _split(diff_text: str) -> list[str]:
    return [ln.rstrip("\r") for ln in (diff_text or "").splitlines()]


def diff_lines(diff_text: str) -> list[tuple[str, str, int]]:
    """[(kind, text, new_line_no)] over a unified diff — kind in
    '+' (added), ' ' (context), '-' (removed; line_no 0) and '@' (hunk header:
    `text` is the trailing function-context text, line_no the hunk's first
    NEW line). Input with no hunk header is a whole-file blob: every line
    counts as added — unless the lines already carry `+`/`-`/` ` markers
    (header-less partial captures), which are honoured."""
    lines = _split(diff_text)
    if not any(_HUNK_RE.match(ln) for ln in lines):
        body = [ln for ln in lines if ln.strip() and not ln.startswith(("+++", "---"))]
        if body and all(ln[:1] in "+- " for ln in body) and any(ln[:1] in "+-" for ln in body):
            out: list[tuple[str, str, int]] = []
            n = 0
            for ln in lines:
                if ln.startswith(("+++", "---")):
                    continue
                kind = ln[:1] if ln[:1] in "+- " else "+"
                text = ln[1:] if ln[:1] in "+- " else ln
                if kind != "-":
                    n += 1
                out.append((kind, text, n if kind != "-" else 0))
            return out
        return [("+", ln, i + 1) for i, ln in enumerate(lines)]
    out = []
    new_no = 0
    in_hunk = False
    for ln in lines:
        hm = _HUNK_RE.match(ln)
        if hm:
            new_no = int(hm.group("new")) - 1
            in_hunk = True
            out.append(("@", hm.group("ctx").strip(), new_no + 1))
            continue
        if not in_hunk or ln.startswith(_META_PREFIXES):
            continue
        kind = ln[:1] if ln[:1] in "+- " else " "
        text = ln[1:] if ln[:1] in "+- " else ln
        if kind != "-":
            new_no += 1
        out.append((kind, text, new_no if kind != "-" else 0))
    return out


def is_deleted_file(diff_text: str) -> bool:
    """`+++ /dev/null` — the diff DELETES the file; nothing in it is served or
    called any more."""
    return any(ln.rstrip() == "+++ /dev/null" for ln in _split(diff_text))


def added_lines_for(file_path: str, diff_text: str) -> list[tuple[int, str]]:
    """[(new_line_no, text)] of the ADDED lines of ONE file's diff — the one
    entry point every adapter's "parse the unified diff, else treat the blob as
    a whole new file" fallback should go through.

      * `+++ /dev/null` → the file was DELETED: nothing was added. The old
        per-adapter fallback saw no `+++ b/` header, fell back to "every line
        is added" and RESURRECTED the removed calls as consumer facts
        (2026-09-06 extractor audit, PR 461).
      * `+++ b/<path>` header → the per-file parse (any single-file header
        counts even when the header path differs from the dict key).
      * `@@` hunks or `+`/`-`/` ` marker lines without a header → the marker
        walk (`diff_lines`).
      * plain source with neither → every line is added.
    """
    text = diff_text or ""
    if not text.strip():
        return []
    lines = _split(text)
    if any(ln.startswith("+++ ") for ln in lines):
        if is_deleted_file(text):
            return []
        from .typescript import _added_lines_per_file  # noqa: PLC0415  (lazy: typescript imports this module)
        per_file = _added_lines_per_file(text)
        if file_path in per_file:
            return list(per_file[file_path])
        if len(per_file) == 1:
            return list(next(iter(per_file.values())))
        return list(per_file.get(file_path) or [])
    return [(no, t) for k, t, no in diff_lines(text) if k == "+"]


def brace_delta(text: str) -> int:
    """Net `{` minus `}` on a code line with string literals and line comments
    blanked — the block-nesting signal the prefix-stack walkers use."""
    code = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`[^`]*`", "", text)
    code = re.sub(r"//.*$|#.*$", "", code)
    return code.count("{") - code.count("}")


__all__ = ["added_lines_for", "brace_delta", "diff_lines", "is_deleted_file"]
