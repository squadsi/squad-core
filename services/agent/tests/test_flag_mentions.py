"""test_flag_mentions.py — no file names a SQ_* setting that does not exist.

The flags cleanup (docs/status/flags-audit.md) retired ~650 inherited flags; comments like
"rollback: SQ_X=off", docs and tests that set a retired flag kept pointing operators at
switches the code no longer reads. Every SQ_* token in the repository — code, comments,
docstrings, docs, tests, compose / CI files — must be either

  * an entry of services/agent/flags/registry.json (a setting some code reads), or
  * listed in services/agent/flags/non_flag_tokens.json (prompt markers, output markers,
    synthetic names in tests, test-suite-only switches) with a reason.

Exempt: docs/status/** and STATUS.md (the audit record of what was removed) and
scripts/flags/** (the tooling that retires flags). Fix a failure by deleting / rewriting the
mention (scripts/flags/scrub_mentions.py does most of it), never by adding a dead entry.
"""
from __future__ import annotations

import fnmatch
import json
import pathlib
import re
import subprocess

_REPO = pathlib.Path(__file__).resolve().parents[3]
_FLAGS = _REPO / "services" / "agent" / "flags"
_TOKEN = re.compile(r"\bSQ_[A-Z0-9_]*[A-Z0-9]\b")
_EXEMPT = ("docs/status/", "scripts/flags/")
_BINARY = (".png", ".webp", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff", ".woff2", ".lock", ".zip")


def _known() -> set[str]:
    reg = json.loads((_FLAGS / "registry.json").read_text())
    extra = json.loads((_FLAGS / "non_flag_tokens.json").read_text())
    assert all(len(str(v)) >= 10 for v in extra.values()), "non_flag_tokens.json: every entry needs a reason"
    return set(reg) | set(extra)


def test_every_sq_token_is_a_known_setting():
    known = _known()
    files = subprocess.run(["git", "ls-files"], cwd=_REPO, capture_output=True, text=True, check=True).stdout.split()
    bad: dict[str, list[str]] = {}
    for rel in files:
        if rel.startswith(_EXEMPT) or rel == "STATUS.md" or rel.endswith(_BINARY):
            continue
        try:
            text = (_REPO / rel).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if "SQ_" not in text:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for tok in set(_TOKEN.findall(line)) - known:
                if any(fnmatch.fnmatchcase(tok, k) for k in known if "*" in k):
                    continue
                bad.setdefault(tok, []).append(f"{rel}:{i}")
    assert not bad, ("SQ_* names that are not a setting any more (rewrite / delete the mention):\n  "
                     + "\n  ".join(f"{t}: {', '.join(v[:3])}" for t, v in sorted(bad.items())))


def test_non_flag_tokens_are_not_registry_flags():
    reg = set(json.loads((_FLAGS / "registry.json").read_text()))
    extra = set(json.loads((_FLAGS / "non_flag_tokens.json").read_text()))
    assert not (reg & extra), sorted(reg & extra)
