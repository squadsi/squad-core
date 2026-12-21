"""
test_discovery_intent_fidelity.py — discovery must stay on the user's stated
intent, in the user's own words.

A "build an MCP for Acme — user signs in to example, token stored
automatically" request came back with a clarify asking "where is the 'install
the MCP' screen in the Angular app" (a screen that never existed and was never
asked for) and surfaced the user's own product word ("example") as if it were a
foreign system. This guidance pins the intent first, forces questions to quote
the user's terms, and forbids inventing artifacts the user never named.
"""
from __future__ import annotations

from v2.agents.discovery.prompt_builder import (
    INTENT_FIDELITY_GUIDANCE,
    build_user_prompt,
)


def _prompt(**kw):
    base = dict(message="build an MCP; user signs in to example then token stored",
                projects=[], language="en")
    base.update(kw)
    return build_user_prompt(**base)


def test_guidance_pins_intent_quotes_terms_forbids_invented_artifacts():
    g = INTENT_FIDELITY_GUIDANCE
    # restate the core intent first
    assert "CORE INTENT" in g and "summary" in g.lower()
    # quote the user's own terms
    assert "QUOTE" in g and "quotes" in g.lower()
    # never invent an artifact the user didn't name (the exact "stupid clarify")
    assert "invent" in g.lower() and "screen/flow" in g
    assert "unknowns" in g
    # never re-ask the stated intent
    assert "already stated" in g or "already said" in g


def test_injected_by_default(monkeypatch):
    assert "INTENT FIDELITY" in _prompt()


def test_coexists_with_deploy_and_bug_guidance(monkeypatch):
    p = _prompt(scope_class="bug")
    assert "INTENT FIDELITY" in p
    assert "DEPLOYMENT AWARENESS" in p
    assert "SCOPE SIGNAL" in p
