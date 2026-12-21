"""test_flag_registry_schema.py — every SQ_* flag is documented and actually read.

squad-core inherited ~1,060 undocumented flags from the hosted product; the cleanup
(the internal flags audit) removed the dead, hosted-only and settled ones. These
checks keep the registry honest from now on:

  * every entry has a category (operator | internal), an area and a one-sentence
    description; operator flags also state their allowed values / units;
  * every entry is read by code somewhere in the repository (python reads are a
    quoted "SQ_X"; compose / Dockerfile / admin UI reads count too) — a flag nobody
    reads is deleted, not documented;
  * the configuration reference is generated from this file (docs-site/scripts/
    gen-config.mjs --check runs in CI), so an undocumented flag cannot ship.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

from flags.registry import FLAGS

_REPO = pathlib.Path(__file__).resolve().parents[3]
_AREAS = {"models", "embeddings", "channels", "git", "builder", "admin", "security", "observability",
          "cost", "extensions", "planning", "execution", "build", "journey", "contracts", "chat",
          "indexing", "queue", "projects", "storage", "other"}


def test_every_flag_has_category_area_and_description():
    bad = []
    for name, e in FLAGS.items():
        d = (e.get("description") or "").strip()
        if e.get("category") not in ("operator", "internal"):
            bad.append(f"{name}: category must be operator|internal")
        if e.get("area") not in _AREAS:
            bad.append(f"{name}: area {e.get('area')!r} not in {sorted(_AREAS)}")
        if len(d) < 25 or "TODO" in d:
            bad.append(f"{name}: needs a one-sentence description (what it does + when to change it)")
        if e.get("category") == "operator" and not (e.get("values") or "").strip():
            bad.append(f"{name}: operator flag needs 'values' (allowed values / unit / default)")
        if not set(e) <= {"type", "default", "category", "area", "description", "values"}:
            bad.append(f"{name}: unknown keys {sorted(set(e) - {'type', 'default', 'category', 'area', 'description', 'values'})}")
    assert not bad, "FLAG REGISTRY SCHEMA:\n  " + "\n  ".join(bad)


def _code_files() -> dict[str, str]:
    out = subprocess.run(["git", "ls-files"], cwd=_REPO, capture_output=True, text=True, check=True).stdout.split()
    texts = {}
    for p in out:
        name = p.rsplit("/", 1)[-1]
        if (p.startswith(("docs", "scripts/flags/")) or p.endswith((".md", ".mdx", ".csv", ".json", ".lock"))
                or "/tests/" in p or p.startswith("tests/") or name == "conftest.py"):
            continue
        try:
            t = (_REPO / p).read_text()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        if "SQ_" in t:
            texts[p] = t
    return texts


def test_every_flag_has_a_reader():
    texts = _code_files()
    dead = []
    for name in FLAGS:
        quoted = re.compile(r"[\"']" + name + r"[\"']")
        word = re.compile(r"\b" + name + r"\b")
        found = False
        for p, t in texts.items():
            if name not in t:
                continue
            if p.endswith(".py"):
                found = bool(quoted.search(t))
            else:
                found = any(word.search(ln) and not ln.lstrip().startswith("#") for ln in t.splitlines())
            if found:
                break
        if not found:
            dead.append(name)
    assert not dead, ("FLAG REGISTRY — entries no code reads (delete them, do not document them):\n  "
                      + "\n  ".join(dead))
