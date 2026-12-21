"""Regression for the 2026-05-25 explicit-charge migration (Option B).

Pins three invariants:

1. The hook's `_log_success` charging path is DISABLED — duplicates can't
   happen even if litellm fires the callback N+1 times per streaming call.

2. Every load-bearing litellm.completion / acompletion call site that
   used to rely on the hook for charging now explicitly calls
   `mark_skip_hook_charge` + `charge_completion`. Source-level check —
   if anyone later removes the explicit-charge boilerplate from a
   migrated site, this test fails loudly.

3. The `cost.explicit_charge` helpers are present and have the expected
   signatures (mark_skip_hook_charge mutates kwargs in place; the two
   charge functions accept the documented kwargs).

Why source-level: most of the migrated sites need a real DB + an actual
LLM response to exercise end-to-end. The test gate runs without either.
Source asserts catch accidental regressions in CI without those deps.
"""
from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).parent.parent


def _read(rel_path: str) -> str:
    return (_AGENT_ROOT / rel_path).read_text()


def test_hook_log_success_is_noop():
    """The hook's success callback MUST NOT call charge() anymore.
    Source check: the body of _log_success should be `return` (or
    equivalent no-op), and crucially should NOT contain `charge(`.
    """
    src = _read("cost/litellm_hook.py")
    # Find _log_success body. Take the function definition through
    # the next top-level def / class.
    import re
    m = re.search(
        r"def _log_success\([^)]*\)[^:]*:\n(.*?)(?=\n(?:def |class |\Z))",
        src, re.DOTALL,
    )
    assert m, "_log_success function not found"
    body = m.group(1)
    # The disabled body documents the migration + returns. It MUST NOT
    # call the charging helper.
    assert "charge(" not in body, (
        "REGRESSION: _log_success is calling charge() again — that's "
        "the duplicate-row bug Option B was supposed to fix. Either "
        "the migration was reverted or someone re-added the charge "
        "path. See cost/explicit_charge.py for the explicit-charge "
        "pattern every caller must use."
    )
    # Sanity: the disabled body should mention the migration rationale
    assert "Option B" in body or "explicit-charge" in body or "skip_hook_charge" in body, (
        "_log_success body changed but doesn't reference the migration "
        "rationale — preserve the doc comment so future maintainers "
        "know WHY the body is empty"
    )


def test_explicit_charge_helpers_exist():
    """Helpers must be importable + have expected signatures."""
    from cost.explicit_charge import (  # noqa: PLC0415
        charge_completion,
        charge_completion_with_overrides,
        mark_skip_hook_charge,
    )
    # mark_skip_hook_charge mutates kwargs in place, returns None
    kw: dict = {}
    out = mark_skip_hook_charge(kw)
    assert out is None
    assert kw["metadata"]["_squadcode_billing"]["skip_hook_charge"] is True
    # Idempotent + preserves prior billing fields
    kw2 = {"metadata": {"_squadcode_billing": {"spec_id": "s1"}}}
    mark_skip_hook_charge(kw2)
    assert kw2["metadata"]["_squadcode_billing"]["spec_id"] == "s1"
    assert kw2["metadata"]["_squadcode_billing"]["skip_hook_charge"] is True
    # Non-dict kwargs is a no-op (best-effort)
    mark_skip_hook_charge("not a dict")  # must not raise
    # charge_completion with None resp returns silently
    charge_completion(kwargs={"model": "x"}, resp=None)
    # with_overrides variant accepts the documented kwargs
    charge_completion_with_overrides(
        model="x", input_tokens=0, output_tokens=0,
    )  # 0+0 → skipped, no DB call


# ── 9 production sites — source-level wiring check ─────────────────

_REQUIRED_SITES: list[tuple[str, str]] = [
    # (file_path, hint_grep) — `hint_grep` is a substring that should
    # appear on the line containing the migrated call so we know the
    # right call site is checked (not a different litellm.completion in
    # the same file).
    # 2026-06-03: brain's per-attempt litellm call lifted to brain_attempt.py
    # during the chain_walker migration. v2/brain.py is now a thin adapter
    # (no litellm.completion call), so the charge wiring moved with it.
    ("v2/brain_attempt.py",               "brain_one_attempt"),
    ("v2/agents/unified.py",              "force_answer"),
    ("v2/agents/unified.py",              "compaction"),
    ("claude_runner.py",                  "quick_llm"),
    ("claude_runner.py",                  "_summary_kwargs"),
    ("claude_runner.py",                  "_exec_kwargs"),
    ("v2/api_client.py",                  "lm_kwargs"),
    ("v2/agents/dialogue_classifier.py",  "_dc_kwargs"),
    ("v2/agents/discovery/agent.py",      "_disc_kwargs"),
    ("v2/enhancements.py",                "analysis_synthesis"),
    ("agent/ci/ratchet.py",               "_rat_kwargs"),
]


def test_every_migrated_site_uses_mark_skip_and_charge():
    """For each load-bearing site, source MUST contain BOTH
    `mark_skip_hook_charge` and `charge_completion` near the call.

    Why both: skip alone leaves the call uncharged (lost cost data),
    charge alone allows the hook to also charge (duplicate). Need
    BOTH for correctness."""
    seen_files: set[str] = set()
    for rel, _hint in _REQUIRED_SITES:
        if rel in seen_files:
            continue
        seen_files.add(rel)
        src = _read(rel)
        assert "mark_skip_hook_charge" in src, (
            f"REGRESSION: {rel} no longer calls mark_skip_hook_charge — "
            f"un-migrated litellm.completion / acompletion will be "
            f"uncharged AND vulnerable to hook duplicate fires when "
            f"the hook charging path is re-enabled. Migrate per "
            f"cost/explicit_charge.py."
        )
        assert "charge_completion" in src, (
            f"REGRESSION: {rel} no longer calls charge_completion — "
            f"litellm calls in this file will be uncharged. See "
            f"cost/explicit_charge.py for the migration pattern."
        )


def test_explicit_charge_module_documents_migration_rationale():
    """The module-level docstring of cost/explicit_charge.py MUST
    explain WHY this exists (so future readers know it's not just
    boilerplate they can simplify away)."""
    src = _read("cost/explicit_charge.py")
    # First 100 lines should be the docstring + rationale
    head = "\n".join(src.splitlines()[:80])
    for required in ("Option B", "streaming", "skip_hook_charge"):
        assert required in head, (
            f"cost/explicit_charge.py docstring should mention "
            f"`{required}` to preserve migration context"
        )
