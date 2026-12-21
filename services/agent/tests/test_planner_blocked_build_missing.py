"""2026-09-13: spec_f6a9918f (CUZ certificate download) FAILED with no PR because
the planner declared `BLOCKED: I was not able to open and verify the actual
certificate download code` — on a NEW endpoint (`GET /api/certificates/{id}/
download`, discovery-'missing'). It's a BUILD target, not a block.

The ASK_USER hatch already forbade this ("a missing endpoint … is something you
BUILD"), but the SAME give-up was reachable via three other seams. fable
adversarial review flagged all of them; these pin the closure across every seam
and keep the fix from backfiring into blind builds on READ failures:

  1. BLOCKED escape hatch (unified.py) — missing/NEW = build; but a failed READ
     of code that SHOULD exist is NOT a build license (re-resolve first);
     BLOCKED reserved for genuine EXTERNAL blockers.
  2. NO_CHANGES_NEEDED hatch (unified.py) — can't be used to escape a build
     (the balloon-squeeze exit once ASK_USER + BLOCKED are guarded).
  3. read-first RECOVERY rule 4 (spec_pipeline.py) — 'it does not exist' is
     EXPECTED for a discovery-'missing' target → build, don't re-block.
  4. auto-retry feedback (spec_pipeline_v2.py) — a NEW/absent endpoint is not a
     block."""
import inspect
import os

from v2.agents import unified

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(_AGENT, rel), encoding="utf-8") as fh:
        return fh.read()


def test_blocked_hatch_builds_missing_but_not_on_read_failure():
    src = inspect.getsource(unified.run_unified_analysis)
    assert "`BLOCKED: <reason>`" in src
    blocked = src[src.index("`BLOCKED: <reason>`"):][:1200]
    # a missing / not-yet-existing endpoint is a BUILD target, never a block
    assert "plan to CREATE it" in blocked
    # must-fix 2: BLOCKED still reserved for genuine external blockers
    assert "EXTERNAL blocker" in blocked
    # must-fix 3: a failed READ of code that SHOULD exist is NOT a build license
    assert "genuinely absent" in blocked and "not merely unread" in blocked


def test_no_changes_hatch_cannot_escape_a_build():
    src = inspect.getsource(unified.run_unified_analysis)
    assert "escape a build" in src and "changes ARE required" in src


def test_ask_user_build_guard_not_regressed():
    src = inspect.getsource(unified.run_unified_analysis)
    assert "something you BUILD from the existing service" in src


def test_recovery_rule4_exempts_a_missing_build_target():
    # the read-first recovery pass must NOT re-block on an expected-absent target
    src = _read("v2/orchestration/spec_pipeline.py")
    assert "its absence is EXPECTED" in src
    assert "that is a BUILD target" in src


def test_retry_feedback_new_endpoint_is_not_a_block():
    src = _read("v2/orchestration/spec_pipeline_v2.py")
    # (assert within one string literal — source keeps concatenation breaks)
    assert "you BUILD it from the existing sibling" in src
