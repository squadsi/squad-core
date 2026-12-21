"""Canonical feature-name glossary hint (2026-06-17).

When a user names a feature in a non-Latin language (رابطي = the LinkTree
feature), spec-gen rendered English machine text per-todo with no shared
term grounding → it transliterated رابطي to a made-up 'rabti' in one todo's
branch slug while correctly using 'linktree' in a sibling todo of the SAME
spec (live: spec_e035389ae). _build_term_glossary_hint feeds the code-
grounded canonical names from discovery into the spec-gen prompt so feature
names render consistently and never get romanized.
"""
from __future__ import annotations

from v2.agents.spec_generator import _build_term_glossary_hint


def _disc_linktree() -> dict:
    return {
        "discovery_component_inventory": [
            {
                "component": "linktree_contact_form",
                "status": "partial",
                "evidence": [
                    "acme/Views/LinkTreeController.cs",
                    "src/app/linktree/contact.component.ts",
                ],
            },
            {"component": "LinkTreeMessageField", "status": "missing", "evidence": []},
        ],
    }


def test_glossary_surfaces_canonical_code_names():
    hint = _build_term_glossary_hint(_disc_linktree())
    assert "linktree_contact_form" in hint
    assert "LinkTreeController" in hint          # from evidence basename
    assert "LinkTreeMessageField" in hint
    # the directive against transliteration is present
    assert "transliterate" in hint.lower() or "romanize" in hint.lower()
    assert "identically across every todo" in hint.lower()


def test_glossary_empty_when_no_discovery():
    assert _build_term_glossary_hint({}) == ""
    assert _build_term_glossary_hint(None) == ""


def test_glossary_skips_noise_terms():
    """Pure-digit / 1-char / non-Latin component tokens are not surfaced as
    canonical names (they're not usable identifiers)."""
    hint = _build_term_glossary_hint({
        "discovery_component_inventory": [
            {"component": "12", "status": "partial", "evidence": []},      # digits
            {"component": "x", "status": "partial", "evidence": []},        # too short
            {"component": "رابطي", "status": "partial", "evidence": []},    # non-Latin
            {"component": "ValidName", "status": "partial", "evidence": []},
        ],
    })
    assert "ValidName" in hint
    assert "\n  - 12\n" not in hint
    assert "\n  - x\n" not in hint
    assert "رابطي" not in hint


def test_glossary_dedupes_case_insensitively():
    hint = _build_term_glossary_hint({
        "discovery_component_inventory": [
            {"component": "LinkTree", "status": "partial",
             "evidence": ["linktree.py"]},  # 'linktree' dup of 'LinkTree'
        ],
    })
    # only one of the two casings is listed
    assert hint.lower().count("- linktree") == 1
