#!/usr/bin/env python3
"""scrub_mentions.py — remove mentions of retired SQ_* flags from comments, docstrings, docs and tests.

A retired flag is any SQ_* token that is not in services/agent/flags/registry.json (nor in
ALLOWED below). The code no longer reads it, so a comment that says "rollback: SQ_X=off" or
a test that sets it is wrong. This rewrites, per line:

  * "rollback / kill switch / opt back in ... SQ_X=..." clauses and sentences that set a
    retired flag              -> dropped;
  * a short parenthetical that names one "(SQ_X, default on)" -> dropped;
  * "Flag SQ_X" / "gated by SQ_X" / "SQ_X:" / "SQ_X —" lead-ins -> dropped;
  * any remaining bare SQ_X -> a plain name ("hold-info-only");
  * a comment line left empty -> deleted.

Python: only COMMENT tokens and STRING tokens (docstrings, messages) are edited; in tests,
statements that only set / clear a retired flag and retired names inside tuple / list / set /
dict literals are removed first (libcst). Markdown / MDX: every line. Shell / YAML / TOML /
Dockerfile: the comment part of the line.

    python scripts/flags/scrub_mentions.py [--dry-run] [paths...]   (default: whole repo)

Prints a JSON report (files changed, lines dropped, mentions left for a manual edit).
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import io
import json
import pathlib
import re
import subprocess
import sys
import tokenize

import libcst as cst

ROOT = pathlib.Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "services" / "agent" / "flags" / "registry.json"
TOKEN = re.compile(r"\bSQ_[A-Z0-9_]*[A-Z0-9]\b")
BT = "\x60"   # backtick
# synthetic names the flag machinery's own tests use (never real flags)
ALLOWED = {"SQ_X", "SQ_X_TEST", "SQ_TEST_FLAG", "SQ_FAKE_FLAG", "SQ_A", "SQ_B",
           # output markers the build offload prints (not settings)
           "SQ_OFFLOAD_RC", "SQ_OFFLOAD_PEAK_BYTES",
           # test-harness variables read only by the test suite
           "SQ_E2E_COMPOSE", "SQ_TEST_PG_DSN", "SQ_TEST_PGVECTOR_URL", "SQ_TG_REPLAY", "SQ_INTENTFIX_C2_FIXTURE",
           # prompt section markers of the protected planner context (text, not settings)
           "SQ_PROTECTED_CONTEXT", "SQ_PROTECTED_CONTEXT_END", "SQ_CLIPPED_CONTEXT_END"}
SKIP_PREFIXES = ("docs/status/", "scripts/flags/", "services/agent/flags/registry.json")
SKIP_FILES = {"STATUS.md"}
TEXT_EXT = {".md", ".mdx"}
HASH_COMMENT_EXT = {".sh", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".conf"}


NON_FLAG = REGISTRY.parent / "non_flag_tokens.json"


def known() -> set[str]:
    extra = set(json.loads(NON_FLAG.read_text())) if NON_FLAG.exists() else set()
    return set(json.loads(REGISTRY.read_text())) | ALLOWED | extra


def retired_in(text: str, keep: set[str]) -> set[str]:
    pats = [k for k in keep if "*" in k]
    return {t for t in TOKEN.findall(text) if t not in keep and not any(fnmatch.fnmatchcase(t, k) for k in pats)}


def human(flag: str) -> str:
    return flag[3:].lower().replace("_", "-")


_LEAD = (r"(?:(?:the\s+)?(?:feature\s+)?(?:flag|flags|env|env var|switch|gate|kill[- ]switch|rollback|mode)\s*:?\s*"
         r"|gated\s+(?:by|behind|on)\s+|behind\s+|via\s+|under\s+|with\s+)")


def scrub_text(line: str, keep: set[str]) -> str:
    flags = sorted(retired_in(line, keep), key=len, reverse=True)
    if not flags:
        return line
    s = line
    for f in flags:
        q = BT + "?" + re.escape(f) + BT + "?"
        # 1. rollback / kill switch / opt-in clauses naming the flag
        s = re.sub(r"(?i)[,;]?\s*\(?\b(?:rollback|roll back|kill[- ]switch|off[- ]switch|escape hatch|opt(?: back)? in|opt[- ]out|"
                   r"to revert|reverts?|to disable|disable with|set)\b[^.;\n\"'()]*?" + q
                   + r"(?:\s*=\s*[\w|./,-]+)?[^.;\n\"'()]*?\)?(?=[.;]|$)", "", s)
        # 1b. "SQ_X=on restores / reverts / re-enables the old ..." -> the sentence goes
        s = re.sub(r"(?i)[^.;\n\"']*?" + q + r"\s*=\s*[\w|./-]+\s+(?:restores?|reverts?|re-?enables?|brings back|"
                   r"turns? (?:it )?(?:back )?(?:on|off)|disables?|opts?)\b[^.;\n\"']*[.;]?", "", s)
        # 2. an assignment: "set SQ_X=off" -> dropped; "SQ_X=on + ..." -> "<name> on + ..."
        s = re.sub(r"(?i)\b(?:set|setting|with|export|unset|pass|use)\s+" + q + r"\s*=\s*[\w|./-]+[.;,]?", "", s)
        s = re.sub(q + r"\s*=\s*([\w|./-]+)", lambda m: human(f) + " " + m.group(1), s)
        # 3. short parenthetical naming it
        s = re.sub(r"\s*[\(\[][^()\[\]\n\"]{0,90}?" + q + r"[^()\[\]\n\"]{0,90}?[\)\]]", "", s)
        # 4. lead-ins: "Flag SQ_X", "gated by SQ_X", "SQ_X:", "SQ_X —"
        s = re.sub(r"(?i)\b" + _LEAD + q + r"\s*(?:[:—–-]\s+)?", "", s)
        s = re.sub(q + r"\s*(?:[:—–]|\s-)\s+", "", s)
        # 5. anything left: a plain name
        s = re.sub(q, human(f), s)
    s = re.sub(r"\(\s*[,;:]?\s*\)", "", s)
    s = re.sub(r"([,;])\s*([,;.])", r"\2", s)
    s = re.sub(r"(?<=\S)  +(?=\S)", " ", s)
    return s


def _comment_only(rest: str) -> bool:
    return not re.search(r"[A-Za-z0-9\u0600-\u06FF]{3,}", rest)


# ── python ────────────────────────────────────────────────────────────────

class _TestScrub(cst.CSTTransformer):
    """Tests: statements that only set / clear a retired flag; retired names in literals."""

    def __init__(self, keep: set[str]):
        self.keep = keep
        self.n = 0

    def _retired_str(self, node) -> bool:
        if not isinstance(node, cst.SimpleString):
            return False
        v = node.evaluated_value or ""
        return bool(TOKEN.fullmatch(v)) and v not in self.keep

    def leave_SimpleStatementLine(self, orig, upd):
        for small in upd.body:
            call = small.value if isinstance(small, cst.Expr) else None
            if isinstance(call, cst.Call) and isinstance(call.func, cst.Attribute) and call.args:
                name = call.func.attr.value
                if name in ("setenv", "delenv", "pop", "setdefault") and self._retired_str(call.args[0].value):
                    self.n += 1
                    return cst.RemoveFromParent()
            if isinstance(small, cst.Assign) and len(small.targets) == 1:
                t = small.targets[0].target
                if (isinstance(t, cst.Subscript) and len(t.slice) == 1 and isinstance(t.slice[0].slice, cst.Index)
                        and self._retired_str(t.slice[0].slice.value)):
                    self.n += 1
                    return cst.RemoveFromParent()
        return upd

    def _filter(self, upd):
        els = [e for e in upd.elements if not (isinstance(e, cst.Element) and self._retired_str(e.value))]
        if len(els) == len(upd.elements):
            return upd
        self.n += len(upd.elements) - len(els)
        if els:
            if isinstance(upd, cst.Tuple) and len(els) == 1:
                els[-1] = els[-1].with_changes(comma=cst.Comma())
            else:
                els[-1] = els[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
        return upd.with_changes(elements=els)

    def leave_Tuple(self, orig, upd):
        new = self._filter(upd)
        if not new.elements and new is not upd:
            return new.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
        return new

    def leave_List(self, orig, upd):
        return self._filter(upd)

    def leave_Set(self, orig, upd):
        new = self._filter(upd)
        return new if new.elements else cst.Call(func=cst.Name("set"))

    def leave_Dict(self, orig, upd):
        els = [e for e in upd.elements if not (isinstance(e, cst.DictElement) and self._retired_str(e.key))]
        if len(els) == len(upd.elements):
            return upd
        self.n += len(upd.elements) - len(els)
        if els:
            els[-1] = els[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
        return upd.with_changes(elements=els)

    def leave_For(self, orig, upd):
        it = upd.iter
        if isinstance(it, (cst.Tuple, cst.List)) and not it.elements:
            return cst.RemoveFromParent()
        return upd


def scrub_python(src: str, keep: set[str], is_test: bool) -> tuple[str, int]:
    dropped = 0
    if is_test and retired_in(src, keep):
        try:
            t = _TestScrub(keep)
            src = cst.parse_module(src).visit(t).code
            dropped += t.n
        except cst.ParserSyntaxError:
            pass
    if not retired_in(src, keep):
        return src, dropped
    lines = src.splitlines(keepends=True)
    edits = []
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
        tree = ast.parse(src)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return src, dropped
    # only docstrings / bare string statements are prose; any other string is runtime behaviour
    # (a message, an env name, a marker a test compares) and is never rewritten here
    prose = {(n.value.lineno, n.value.col_offset) for n in ast.walk(tree)
             if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}
    for tok in toks:
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        if not retired_in(tok.string, keep):
            continue
        (r0, c0), (r1, c1) = tok.start, tok.end
        if tok.type == tokenize.COMMENT:
            edits.append((r0, c0, c1, "#" + scrub_text(tok.string[1:], keep), "comment"))
            continue
        if (r0, c0) not in prose:
            continue
        for r in range(r0, r1 + 1):
            line = lines[r - 1]
            a = c0 if r == r0 else 0
            b = c1 if r == r1 else len(line.rstrip("\n"))
            seg = line[a:b]
            if retired_in(seg, keep):
                edits.append((r, a, b, scrub_text(seg, keep), "string"))
    for r, a, b, new, kind in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        line = lines[r - 1]
        nl = "\n" if line.endswith("\n") else ""
        if kind == "comment" and _comment_only(new.lstrip("#")):
            head = line[:a]
            if head.strip():
                lines[r - 1] = head.rstrip() + nl
            else:
                lines[r - 1] = ""
                dropped += 1
            continue
        body = line[:a] + new + line[b:].rstrip("\n")
        lines[r - 1] = body.rstrip() + nl
    return "".join(lines), dropped


def scrub_lines(src: str, keep: set[str], hash_comments: bool) -> tuple[str, int]:
    out, dropped = [], 0
    for line in src.splitlines(keepends=True):
        if not retired_in(line, keep):
            out.append(line)
            continue
        nl = "\n" if line.endswith("\n") else ""
        if hash_comments:
            i = line.find("#")
            if i < 0 or not retired_in(line[i:], keep):
                out.append(line)
                continue
            new = "#" + scrub_text(line[i + 1:].rstrip("\n"), keep)
            if _comment_only(new.lstrip("#")):
                if line[:i].strip():
                    out.append(line[:i].rstrip() + nl)
                else:
                    dropped += 1
                continue
            out.append(line[:i] + new + nl)
        else:
            new = scrub_text(line.rstrip("\n"), keep)
            if line.strip() and not new.strip(" -*>|" + BT):
                dropped += 1
                continue
            out.append(new + nl)
    return "".join(out), dropped


def files(paths: list[str]) -> list[pathlib.Path]:
    out = subprocess.run(["git", "ls-files", *paths], cwd=ROOT, capture_output=True, text=True).stdout.split()
    return [ROOT / p for p in out if not p.startswith(SKIP_PREFIXES) and p not in SKIP_FILES]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("paths", nargs="*")
    args = ap.parse_args()
    keep = known()
    report = {"changed": [], "dropped_lines": 0, "left": {}}
    for p in files(args.paths):
        rel = p.relative_to(ROOT).as_posix()
        try:
            src = p.read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if not retired_in(src, keep):
            continue
        ext = p.suffix.lower()
        if ext == ".py":
            new, d = scrub_python(src, keep, "/tests/" in rel or rel.startswith("tests/"))
        elif ext in TEXT_EXT:
            new, d = scrub_lines(src, keep, hash_comments=False)
        elif ext in HASH_COMMENT_EXT or p.name.startswith("Dockerfile"):
            new, d = scrub_lines(src, keep, hash_comments=True)
        else:
            new, d = src, 0
        if ext == ".py" and new != src:
            try:
                compile(new, rel, "exec")
            except SyntaxError as e:
                report["left"].setdefault(rel, []).append(f"SYNTAX after scrub: {e}")
                continue
        left = sorted(retired_in(new, keep))
        if left:
            report["left"][rel] = left
        if new != src:
            report["changed"].append(rel)
            report["dropped_lines"] += d
            if not args.dry_run:
                p.write_text(new)
    json.dump(report, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
