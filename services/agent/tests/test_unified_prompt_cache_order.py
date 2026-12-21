"""Regression for the 2026-06-06 prompt-cache-poison bug.

DeepSeek / GLM / Kimi all auto-cache the system prompt prefix at
1024-token block granularity. The cache breaks the instant a single
byte changes vs the prior call's prefix.

Pre-fix: SYSTEM_PROMPT had `{context}` substituted INSIDE the prompt
(after `## 5. Tools`, before `## 6. Communication`). `{context}`
carries atlas + vibe + prior_analysis — varies per milestone. So
the cache died at section 5 and EVERY block appended after (analysis
mode instructions, stack hints, migration rule, workspace snapshot)
was downstream of variable bytes and could not cache.

Result: prod showed 0% cache hit rate across 22M planning input
tokens / 48h. ~$10 burned that should have been ~$1.50 with a
prefix-cache hit rate of 80%+.

Live test against api.deepseek.com confirmed the hypothesis:
  Variable IN MIDDLE  → 0% / 0% / 54% over 3 calls
  Variable AT END     → 54% / 54% / 81% over 3 calls

These tests lock the fix:
  1. The literal `{context}` placeholder must be REMOVED before
     SYSTEM_PROMPT is used (replace with empty string in run_unified
     _analysis), so no per-milestone substitution sits mid-prompt.
  2. The per-milestone `_ctx` string must be APPENDED after every
     stable block (migration rule + analysis instructions + stack
     hints + workspace snapshot), so the cache prefix stretches as
     long as possible.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_UNIFIED_SRC = _AGENT_ROOT / "v2/agents/unified.py"


def _read_unified() -> str:
    return _UNIFIED_SRC.read_text(encoding="utf-8")


def test_context_placeholder_substituted_with_empty_string():
    """The first SYSTEM_PROMPT.replace must zero out `{context}` so
    no per-milestone bytes land mid-prompt and break the cache for
    every block appended later."""
    src = _read_unified()
    # The exact pattern the fix establishes.
    assert 'SYSTEM_PROMPT.replace("{context}", "")' in src, (
        "SYSTEM_PROMPT.replace must substitute empty string for "
        "{context} so the per-milestone _ctx doesn't sit mid-prompt"
    )
    # The OLD pattern (substituting _ctx mid-prompt) must NOT appear.
    assert 'SYSTEM_PROMPT.replace("{context}", _ctx)' not in src, (
        "Found the cache-poisoning legacy substitution — every "
        "block appended after this line is downstream of variable "
        "bytes and cannot cache. Move _ctx to the END of system "
        "construction."
    )


def test_per_milestone_context_appended_after_stable_blocks():
    """`_ctx` (per-milestone Project Context) must be appended AFTER
    the stable blocks: migration rule + expertise instructions +
    stack hints + workspace snapshot. We anchor on the load-bearing
    `if _ctx: system += _ctx` placed past the stack-detect except."""
    src = _read_unified()
    # The append must exist.
    assert "if _ctx:\n        system += _ctx" in src, (
        "Per-milestone _ctx must be appended to `system` so the "
        "stable prefix above it caches"
    )
    # And it must come AFTER the workspace snapshot block (which
    # itself comes after stack hints + migration rule). Use source-
    # order check.
    snap_idx = src.find('print(f"[unified] workspace snapshot:')
    append_idx = src.find("if _ctx:\n        system += _ctx")
    assert snap_idx > 0 and append_idx > 0, "anchor strings missing"
    assert append_idx > snap_idx, (
        "_ctx append happens BEFORE workspace snapshot — that "
        "puts the variable bytes mid-prompt again and re-breaks "
        "the cache."
    )


def test_system_prompt_template_still_has_context_placeholder():
    """The SYSTEM_PROMPT literal must still contain the `{context}`
    placeholder somewhere — otherwise the `replace("{context}", "")`
    is a no-op and there's nothing to clean up. The placeholder is
    the documented spot in the template where per-milestone context
    USED to be inlined; we keep it for clarity even though it's now
    always emptied."""
    src = _read_unified()
    # SYSTEM_PROMPT is a triple-quoted string. The placeholder must
    # appear in that block at least once.
    sysprompt_start = src.find('SYSTEM_PROMPT = """')
    assert sysprompt_start > 0, "SYSTEM_PROMPT triple-quoted assign not found"
    sysprompt_end = src.find('"""', sysprompt_start + 30)
    sysprompt_body = src[sysprompt_start:sysprompt_end]
    assert "{context}" in sysprompt_body, (
        "SYSTEM_PROMPT lost its {context} placeholder — either "
        "restore it (so the empty-string replace is meaningful) "
        "OR drop the replace call entirely. Don't leave dead code."
    )
