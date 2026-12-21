#!/usr/bin/env python3
"""Denylist gate: customer / tenant names, personal identifiers, account ids.

The repository is meant to be published, so the list of names it must NOT contain cannot be
stored in plain text. Entries:

* scripts/ci/denylist.txt — generic, public regular expressions (case-insensitive), e.g.
  AWS ARNs with a real account id. A line "launch: <regex>" is only enforced with --launch.
* scripts/ci/denylist.hashes — salted, truncated BLAKE2b digests of normalised terms
  (casefolded, letters and digits only). Each line: <digest> <length> <scope> <mode>;
  scope "ci" (always) or "launch" (only with --launch); mode "sub" (the term anywhere inside a
  word) or "tok" (a whole word). With --launch two adjacent words are also checked joined
  ("Acme Corp" -> "acmecorp"). The digests are truncated on purpose: many strings share one
  digest, so the list does not reveal its terms.
* scripts/ci/denylist.allow — the documented exceptions of the --launch scan: "<path glob> <literal>"
  per line (fnmatch glob on the repository path, then the exact text). The literal is blanked out of
  a matching file's lines before the checks, so it is allowed ONLY in those files; the same text
  anywhere else is still a hit. Allowed occurrences are counted in the report.

With --launch the scan also skips the paths that never ship in the public snapshot
(scripts/release/public-exclude.txt, used by scripts/release/make_public_snapshot.sh), so
"check_denylist.sh . --launch" on main gives the same verdict as the strict snapshot gate.
Backslash escapes in source (\\n, \\t, ...) are word separators: "\\nOur" is the word "Our".

Usage:
  scripts/ci/denylist_check.py [ROOT] [--launch]          exit 1 on any hit
  scripts/ci/denylist_check.py --hash TERM [--scope launch] [--mode tok]
                                                          print the line to add to denylist.hashes
Reports print file:line and the matched word, never the term list.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import re
import subprocess
import sys

SALT = b"squad-core-denylist-v1"
DIGEST_HEX = 9  # 36 bits: unambiguous enough for a gate, too short to identify a term
HERE = os.path.dirname(os.path.abspath(__file__))
EXCLUDE_FILE = os.path.join(HERE, "..", "release", "public-exclude.txt")
WORD = re.compile(r"[^\W_]+")
ESCAPE = re.compile(r"\\[nrtfvbae0]")
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "assets", ".ruff_cache"}
SKIP_FILES = {"denylist.txt", "denylist.hashes", "denylist.allow", "denylist_check.py", "check_denylist.sh",
              "package-lock.json", "pnpm-lock.yaml"}


def norm(term: str) -> str:
    return "".join(WORD.findall(term.casefold()))


def digest(s: str) -> str:
    return hashlib.blake2b(s.encode("utf-8"), key=SALT, digest_size=16).hexdigest()[:DIGEST_HEX]


def load_regexes(launch: bool) -> list[re.Pattern]:
    out = []
    with open(os.path.join(HERE, "denylist.txt"), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("launch:"):
                if not launch:
                    continue
                line = line[len("launch:"):].strip()
            out.append(re.compile(line, re.IGNORECASE))
    return out


def load_hashes(launch: bool) -> dict[tuple[int, str], set[str]]:
    """{(length, mode): {digest}} for the active scopes."""
    out: dict[tuple[int, str], set[str]] = {}
    with open(os.path.join(HERE, "denylist.hashes"), encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            dg, length, scope, mode = line.split()
            if scope == "launch" and not launch:
                continue
            out.setdefault((int(length), mode), set()).add(dg)
    return out


def load_allow() -> list[tuple[str, str]]:
    """[(path glob, literal)] from denylist.allow."""
    out = []
    path = os.path.join(HERE, "denylist.allow")
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            glob, _, literal = line.strip().partition(" ")
            if literal.strip():
                out.append((glob, literal.strip()))
    return out


def load_excludes() -> list[str]:
    """Path prefixes that are not part of the public snapshot ("dir/" = the whole directory)."""
    out = []
    if os.path.exists(EXCLUDE_FILE):
        with open(EXCLUDE_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if line:
                    out.append(line)
    return out


def excluded(rel: str, excludes: list[str]) -> bool:
    return any(rel == e or (e.endswith("/") and rel.startswith(e)) for e in excludes)


def files(root: str) -> list[str]:
    try:
        res = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True)
        paths = [p for p in res.stdout.decode("utf-8", "replace").split("\0") if p]
    except (subprocess.CalledProcessError, FileNotFoundError):
        paths = []
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            paths += [os.path.relpath(os.path.join(d, n), root) for n in names]
    keep = []
    for p in paths:
        parts = p.split("/")
        if any(x in SKIP_DIRS for x in parts[:-1]) or parts[-1] in SKIP_FILES or p.endswith(".min.js"):
            continue
        keep.append(p)
    return keep


def read_text(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def word_hits(word: str, table: dict[tuple[int, str], set[str]], cache: dict[str, bool]) -> bool:
    hit = cache.get(word)
    if hit is not None:
        return hit
    hit = False
    n = len(word)
    for (length, mode), digests in table.items():
        if mode == "tok":
            if n == length and digest(word) in digests:
                hit = True
                break
        elif n >= length:
            if any(digest(word[i:i + length]) in digests for i in range(n - length + 1)):
                hit = True
                break
    cache[word] = hit
    return hit


def scan(root: str, launch: bool, allowed: dict[str, int] | None = None) -> list[str]:
    regexes = load_regexes(launch)
    table = load_hashes(launch)
    allow = load_allow() if launch else []
    excludes = load_excludes() if launch else []
    cache: dict[str, bool] = {}
    hits: list[str] = []
    for rel in files(root):
        if excluded(rel, excludes):
            continue
        text = read_text(os.path.join(root, rel))
        if text is None:
            continue
        lits = [lit for glob, lit in allow if fnmatch.fnmatchcase(rel, glob)]
        for no, line in enumerate(text.splitlines(), 1):
            for lit in lits:
                if lit in line:
                    if allowed is not None:
                        allowed[rel] = allowed.get(rel, 0) + line.count(lit)
                    line = line.replace(lit, " " * len(lit))
            for rx in regexes:
                m = rx.search(line)
                if m:
                    hits.append(f"{rel}:{no}: pattern match {m.group(0)!r}")
            words = WORD.findall(ESCAPE.sub(" ", line).casefold())
            cands = list(words)
            if launch:
                cands += [a + b for a, b in zip(words, words[1:])]
            for w in cands:
                if word_hits(w, table, cache):
                    hits.append(f"{rel}:{no}: denylisted term in {w[:40]!r}")
                    break
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--launch", action="store_true", help="also enforce launch-scope entries (public release)")
    ap.add_argument("--hash", metavar="TERM", help="print a denylist.hashes line for TERM and exit")
    ap.add_argument("--scope", choices=["ci", "launch"], default="ci")
    ap.add_argument("--mode", choices=["sub", "tok"], default="sub")
    ap.add_argument("--max", type=int, default=100, help="hits to list (0 = all)")
    a = ap.parse_args()
    if a.hash is not None:
        t = norm(a.hash)
        if not t:
            print("empty term after normalisation", file=sys.stderr)
            return 2
        print(f"{digest(t)} {len(t)} {a.scope} {a.mode}")
        return 0
    allowed: dict[str, int] = {}
    hits = scan(os.path.abspath(a.root), a.launch, allowed)
    label = "denylist (launch)" if a.launch else "denylist"
    if allowed:
        print(f"{label}: allowlisted (scripts/ci/denylist.allow): {sum(allowed.values())} occurrences in "
              f"{len(allowed)} files: " + ", ".join(f"{k} ({v})" for k, v in sorted(allowed.items())))
    if hits:
        print(f"{label}: blocked terms found:")
        print("\n".join(hits[:a.max] if a.max > 0 else hits))
        print(f"({len(hits)} hits). Rename to neutral placeholders (acme / example) or remove the material.")
        return 1
    print(f"{label}: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
