"""Architecture rule: squad-core's core never imports add-on or cloud-only code.

Core = every Python module under services/agent except addons/, tests/,
scripts/ and alembic/. It talks to chat platforms only through
channels.ChannelAdapter (channels/base.py). Add-ons (addons/, or separately
installed packages registered under the `squad_core.channels` entry point)
may import core; never the other way round.

The check walks EVERY import (top-level and function-local, including dead
code after a raise) so a lazily imported hosted module cannot sneak back.
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOT_CORE = {"addons", "tests", "scripts", "alembic", ".venv", "node_modules", "__pycache__"}

# Add-on packages and hosted/cloud-only modules that are not part of squad-core.
FORBIDDEN = (
    "addons",
    "cloud",
    "billing",
    "slack_sdk",
    "slack_bolt",
    "telegram",
    "api.slack_events",
    "api.slack_oauth",
    "api.slack_socket",
    "api.slack_click_ack",
    "api.slack_inbox",
    "api.slack_spool",
    "api.ops_internal",
    "api.initiatives_portal",
    "api.web_intake",
    "chat.telegram",
    "chat.slack_actions",
    "commands.adapters.slack",
    "commands.adapters.whatsapp",
    "v2.email_channel",
    "v2.approver_telegram",
)


def _core_files():
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if rel.parts and rel.parts[0] in NOT_CORE:
            continue
        if any(part in NOT_CORE for part in rel.parts):
            continue
        yield rel, p


def _imports(tree: ast.AST):
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                yield n.lineno, a.name
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            yield n.lineno, n.module
            for a in n.names:   # `from chat import telegram` / `from api import slack_events`
                yield n.lineno, f"{n.module}.{a.name}"


def _forbidden(mod: str) -> bool:
    return any(mod == f or mod.startswith(f + ".") for f in FORBIDDEN)


def test_core_never_imports_addons_or_cloud_modules():
    bad = []
    for rel, p in _core_files():
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as e:  # pragma: no cover - ruff/compile catch this first
            bad.append(f"{rel}: syntax error {e}")
            continue
        for line, mod in _imports(tree):
            if _forbidden(mod):
                bad.append(f"{rel}:{line} imports {mod}")
    assert not bad, ("core must not import add-on / cloud-only modules "
                     "(use channels.ChannelAdapter hooks):\n  " + "\n  ".join(sorted(set(bad))))


def test_addons_may_import_core_but_are_not_core():
    """The add-on package exists and is excluded from core (documents the split)."""
    assert (ROOT / "addons" / "__init__.py").exists()
    assert "addons" in NOT_CORE


def test_rule_catches_a_violation(tmp_path):
    tree = ast.parse("def f():\n    from chat.telegram import sender\n    import addons.slack.render\n")
    found = [m for _l, m in _imports(tree) if _forbidden(m)]
    assert "chat.telegram" in found and "addons.slack.render" in found
