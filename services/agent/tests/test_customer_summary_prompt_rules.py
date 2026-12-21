"""test_customer_summary_prompt_rules — 2026-05-27, rewritten 2026-06-10.

The post-merge spec summary the customer sees on Slack is built from
each milestone's `customer_summary` field. The planner prompt must
forbid engineering jargon (file paths, table names, migration names,
raw URLs/endpoints, framework names) and show a GOOD example so the
LLM produces product-language summaries, not engineering changelogs.

2026-06-10: the planner USER prompt was rewritten (audit fix #1,
3500→900 tokens). The verbose BAD/GOOD/heading structure was
consolidated, but the load-bearing customer_summary contract — the
forbidden-token list + a GOOD example in both languages — is
preserved. These tests pin the NEW shape so a future simplification
can't silently drop the contract.
"""
from __future__ import annotations

import inspect


def _planner_prompt_src() -> str:
    """The planner user-prompt is assembled inside _plan_milestone."""
    from v2.orchestration import spec_pipeline
    return inspect.getsource(spec_pipeline._plan_milestone)


def test_customer_summary_forbidden_tokens_present():
    """The forbidden-token guidance must name the concrete categories
    that leaked in prod (file paths, table/column names, migration
    names, raw URLs, API endpoints, framework names)."""
    src = _planner_prompt_src()
    assert "forbidden tokens" in src.lower(), (
        "customer_summary forbidden-token guidance dropped from planner prompt"
    )
    # Categories (post-rewrite wording is terser but must still name these)
    assert "File paths" in src or "file paths" in src.lower()
    assert "table" in src.lower(), "table/column names must be forbidden"
    assert "migration" in src.lower(), "migration names must be forbidden"
    assert "endpoint" in src.lower() or "API" in src, "API endpoints must be forbidden"
    assert "framework" in src.lower(), "framework names must be forbidden"


def test_customer_summary_good_examples_present():
    """A GOOD example in BOTH Arabic and English must be in the prompt —
    concrete samples beat abstract rules for LLM behavior shaping."""
    src = _planner_prompt_src()
    assert "GOOD (Arabic)" in src or "GOOD (English)" in src, (
        "GOOD customer_summary examples dropped from planner prompt"
    )
    # The exact English GOOD example anchor.
    assert "You can now assign a rating to each lead" in src, (
        "English GOOD customer_summary example dropped"
    )
    # The Arabic GOOD example anchor.
    assert "أصبح بإمكانك الآن تعيين تقييم" in src, (
        "Arabic GOOD customer_summary example dropped"
    )


def test_customer_summary_is_product_language_not_engineering():
    """The prompt must frame customer_summary as product/user-facing
    language, in the customer's own language."""
    src = _planner_prompt_src()
    assert "customer_summary" in src
    # Must reference the customer's language + plain prose framing.
    assert "customer's language" in src or "customer language" in src.lower()
    assert "plain prose" in src.lower() or "what they will SEE" in src or "user-visible" in src.lower()
