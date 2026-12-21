"""Architecture rule: core code paths never name a chat platform.

squad-core's core talks to chat platforms only through channels.ChannelAdapter.
Whatever differs between chats (threads, reply quotes, markup dialect, reaction
tables, message limits, display names, who a person is on that chat) is an
adapter capability or hook declared by an add-on (addons/, or an installed
package). So in core (every module under services/agent except addons/,
tests/, scripts/, alembic/):

1. no string constant equal to a platform name ("slack", "whatsapp", ...)
   — no `channel == "slack"` branch, no `or "whatsapp"` default, no
   per-platform dict key;
2. no SQL / text constant quoting one (`channel = 'slack'`, DEFAULT 'whatsapp');
3. no identifier (function, class, variable, attribute, argument, keyword)
   and no module file named after one.

Docstrings and comments may still mention platforms (history, examples).
The only exceptions are vocabulary lists about the CUSTOMER'S code or text
(words a customer's app may contain), listed in VOCABULARY with the reason;
they are never consulted to decide how Squad talks to people.
"""
from __future__ import annotations

import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOT_CORE = {"addons", "tests", "scripts", "alembic", ".venv", "node_modules", "__pycache__"}
PLATFORMS = ("slack", "whatsapp", "telegram", "discord")
_NAME = re.compile(r"(" + "|".join(PLATFORMS) + r")", re.I)
_QUOTED = re.compile(r"'(" + "|".join(PLATFORMS) + r")'", re.I)

# (file, platform word) -> why it is not a channel code path
VOCABULARY = {
    ("v2/owner_dialect_guard.py", "slack"): "English product words allowed inside Arabic prose",
    ("v2/owner_dialect_guard.py", "telegram"): "English product words allowed inside Arabic prose",
    ("v2/owner_dialect_guard.py", "whatsapp"): "English product words allowed inside Arabic prose",
    ("v2/external_services/discover.py", "whatsapp"): "external services a customer's repo uses",
    ("v2/orchestration/feature_domain_map.py", "whatsapp"): "keywords of a customer's notification feature",
    ("indexer/deep_analysis.py", "slack"): "env-var prefixes found in a customer's repo (SLACK_*)",
}


def _core_files():
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT)
        if any(part in NOT_CORE for part in rel.parts):
            continue
        yield rel.as_posix(), p


def _docstring_ids(tree: ast.AST) -> set[int]:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body:
            first = n.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def _identifiers(n: ast.AST):
    if isinstance(n, ast.Name):
        yield n.id
    elif isinstance(n, ast.Attribute):
        yield n.attr
    elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield n.name
    elif isinstance(n, ast.arg):
        yield n.arg
    elif isinstance(n, ast.keyword) and n.arg:
        yield n.arg
    elif isinstance(n, ast.alias):
        yield n.asname or n.name


def violations() -> list[str]:
    out = []
    for rel, p in _core_files():
        if _NAME.search(p.stem):
            out.append(f"{rel}: module named after a chat platform")
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        docs = _docstring_ids(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                v = n.value.strip().lower()
                word = v if v in PLATFORMS else ""
                if not word:
                    m = _QUOTED.search(n.value)
                    word = m.group(1).lower() if m else ""
                if word and (rel, word) not in VOCABULARY:
                    out.append(f"{rel}:{n.lineno}: string names a chat platform: {n.value[:60]!r}")
            for ident in _identifiers(n):
                if _NAME.search(ident or ""):
                    out.append(f"{rel}:{getattr(n, 'lineno', 0)}: identifier names a chat platform: {ident}")
    return out


def test_core_never_names_a_chat_platform():
    bad = violations()
    assert not bad, "core must ask ChannelAdapter capabilities, not name platforms:\n" + "\n".join(bad[:80])


def test_vocabulary_exceptions_are_still_needed():
    """Every exception must still exist (stale entries hide nothing and get removed)."""
    seen = set()
    for rel, p in _core_files():
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.strip().lower() in PLATFORMS:
                seen.add((rel, n.value.strip().lower()))
    assert set(VOCABULARY) <= seen, sorted(set(VOCABULARY) - seen)


def test_capabilities_replace_platform_branches():
    """The adapter contract carries what used to be platform branches."""
    from channels.base import ChannelAdapter, MarkupDialect

    for cap in ("threads", "reply_quotes", "person_chat", "phone_addressed", "project_prefix",
                "single_card_digits", "replies_via_send", "markup", "max_message_chars",
                "status_reactions", "step_reactions", "stage_reactions", "display_name"):
        assert hasattr(ChannelAdapter, cap), cap
    assert MarkupDialect().links == "keep"
