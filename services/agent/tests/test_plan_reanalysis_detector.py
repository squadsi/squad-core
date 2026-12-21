"""Regression for 2026-05-24 (spec_fda8ba7a4ee44dfd / S-THXKVJ).

Acme funnel-endpoint fix: the planner produced 11000 chars that
first prescribed a `stepType = step.stepType` fix, then mid-document
admitted "the column does NOT exist on ACA_FUN_OptInSubmission, my
root cause hypothesis is wrong, we must re-analyze", then pivoted to
a lead-FK theory but never converged.

The executor read this contradicting plan, made 76-110 read tool
calls across 3 attempts, produced 0 file changes. GATE 3 blocked
each. Spec ended stuck `executing`.

Founder rule (2026-05-24): "counting on 'words' is very bad! the LLM
said 'my root cause hypothesis is wrong, we must re-analyze' — this
is good to inject and re-analyze".

`detect_plan_needs_reanalysis` uses v2.brain.classify (semantic, not
regex word lists) to recognize the signal, and returns the planner's
actual observations so the caller can inject them as context for a
fresh planning pass.

These tests pin:
1. Semantic detection contract — no regex words.
2. Findings extraction — the new evidence the planner uncovered.
3. Fail-open on classifier failure (must not deadlock planning).
4. Boundary inputs (empty, too-short, very long plans).
"""
from __future__ import annotations

import sys
import types
from typing import Any


def _install_fake_brain(monkeypatch, classify_return: Any):
    """Replace v2.brain.classify with a stub that returns
    `classify_return`. Use this in every test that exercises the
    detector — the real brain.classify routes to Bedrock and would
    burn tokens + take seconds per assertion.

    2026-05-28 — switched to `monkeypatch.setitem` / `monkeypatch.setattr`
    so the stub is auto-cleaned at test teardown. The raw
    `sys.modules['v2.brain'] = ...` form leaked across tests: every
    subsequent test that did `from v2.brain import _llm_structured_call`
    (notably test_spec_gen_duplicate_work_backstop) hit
    `ImportError: cannot import name '_llm_structured_call' from
    '<unknown module name>'` because the SimpleNamespace stub had
    neither `__name__` nor `_llm_structured_call`. Caller now has to
    pass `monkeypatch` in.
    """
    fake_brain = types.SimpleNamespace(classify=lambda **_kw: classify_return)
    monkeypatch.setitem(sys.modules, "v2.brain", fake_brain)
    # gates.py imports `classify` at module load: `from v2.brain import classify`.
    # Re-bind on the gates module too, in case it's already loaded.
    if "v2.gates" in sys.modules:
        monkeypatch.setattr(
            sys.modules["v2.gates"], "classify", fake_brain.classify,
            raising=False,
        )


# ── Detection: positive signal ────────────────────────────────────────


def test_detector_flags_planner_pivoting_between_root_causes(monkeypatch):
    """The exact S-THXKVJ shape: classifier returns needs_reanalysis=true
    with the planner's discovered facts. Detector surfaces both so the
    caller can inject and re-run."""
    _install_fake_brain(monkeypatch, {
        "needs_reanalysis": True,
        "what_the_planner_discovered": (
            "OptInSubmission table does NOT have a stepType column. "
            "Migration only adds finalRate. The original hypothesis "
            "of 'missing stepType assignment' is impossible."
        ),
        "reason": "planner pivoted from stepType theory to lead-FK theory",
    })
    from v2.gates import detect_plan_needs_reanalysis

    needs, findings, reason = detect_plan_needs_reanalysis(
        "## Root Cause\nstepType missing ...\n" + ("X " * 200)
        + "\n## Actually\nstepType does not exist, my hypothesis is wrong.",
        session_id="s1", tenant_id="t1",
    )
    assert needs is True
    assert "stepType column" in findings
    assert "pivoted" in reason or len(reason) > 0


def test_detector_passes_clean_single_hypothesis_plan(monkeypatch):
    """A confident single-hypothesis plan must NOT trigger re-analysis.
    False positives are expensive — every triggered re-analysis adds an
    LLM round."""
    _install_fake_brain(monkeypatch, {
        "needs_reanalysis": False,
        "what_the_planner_discovered": "",
        "reason": "single confident root cause + clean fix recipe",
    })
    from v2.gates import detect_plan_needs_reanalysis

    needs, findings, _ = detect_plan_needs_reanalysis(
        "## Root Cause\nMissing null-check in OrderService.\n"
        + "## Fix\nAdd `if (order == null) return Result.Fail();` "
          "at OrderService.cs:42." + (" " * 200),
        session_id="s1", tenant_id="t1",
    )
    assert needs is False
    assert findings == ""


# ── Fail-open on classifier failure ────────────────────────────────────


def test_detector_fails_open_when_classifier_crashes(monkeypatch):
    """Brain outage must NOT block planning. The detector returns
    needs_reanalysis=False so the (possibly-confused) plan flows
    through. Better to ship a marginal plan than deadlock the spec."""
    def _boom(**_kw):
        raise RuntimeError("Bedrock 503")

    monkeypatch.setitem(
        sys.modules, "v2.brain",
        types.SimpleNamespace(classify=_boom),
    )
    if "v2.gates" in sys.modules:
        monkeypatch.setattr(
            sys.modules["v2.gates"], "classify", _boom, raising=False,
        )
    from v2.gates import detect_plan_needs_reanalysis

    needs, findings, reason = detect_plan_needs_reanalysis(
        "## Root Cause\n" + ("X " * 200),
        session_id="s1", tenant_id="t1",
    )
    assert needs is False
    assert findings == ""
    assert "unavailable" in reason.lower()


def test_detector_fails_open_on_empty_classifier_result(monkeypatch):
    """Classifier returned None/{} — treat as 'cannot decide', fail open."""
    _install_fake_brain(monkeypatch, None)
    from v2.gates import detect_plan_needs_reanalysis

    needs, findings, reason = detect_plan_needs_reanalysis(
        "## Root Cause\n" + ("X " * 200),
        session_id="s1", tenant_id="t1",
    )
    assert needs is False
    assert findings == ""


# ── Boundary inputs ───────────────────────────────────────────────────


def test_detector_skips_too_short_plans(monkeypatch):
    """A 50-char plan can't be self-contradictory — there's not enough
    text. Skip the classifier (saves a Bedrock round per validation)."""
    # If classifier IS called, raise — that proves the short-circuit fired.
    monkeypatch.setitem(
        sys.modules, "v2.brain",
        types.SimpleNamespace(
            classify=lambda **_kw: (_ for _ in ()).throw(
                AssertionError("classifier called for too-short plan")
            ),
        ),
    )
    from v2.gates import detect_plan_needs_reanalysis

    needs, findings, _ = detect_plan_needs_reanalysis(
        "## Root Cause\nSmall fix.",
        session_id="s1", tenant_id="t1",
    )
    assert needs is False
    assert findings == ""


def test_detector_truncates_very_long_plans(monkeypatch):
    """A 50KB plan must not blow the classifier's context window. The
    detector truncates to 12KB — verify by checking the call args."""
    captured: dict = {}

    def _spy(**kw):
        captured["user_prompt_len"] = len(kw.get("user_prompt", ""))
        return {"needs_reanalysis": False, "what_the_planner_discovered": "",
                "reason": "ok"}

    monkeypatch.setitem(
        sys.modules, "v2.brain",
        types.SimpleNamespace(classify=_spy),
    )
    if "v2.gates" in sys.modules:
        monkeypatch.setattr(
            sys.modules["v2.gates"], "classify", _spy, raising=False,
        )
    from v2.gates import detect_plan_needs_reanalysis

    huge = "X" * 50_000
    detect_plan_needs_reanalysis(huge, session_id="s1", tenant_id="t1")
    # 12KB snippet + "PLAN:\n\n" prefix
    assert captured["user_prompt_len"] < 13_000


# ── Findings extraction has reasonable bounds ─────────────────────────


def test_detector_truncates_huge_findings(monkeypatch):
    """If the classifier returns 50KB of findings (it shouldn't, but
    defensive), the caller must get a bounded payload — otherwise the
    re-analysis prompt blows up."""
    _install_fake_brain(monkeypatch, {
        "needs_reanalysis": True,
        "what_the_planner_discovered": "X" * 50_000,
        "reason": "test",
    })
    from v2.gates import detect_plan_needs_reanalysis

    _, findings, _ = detect_plan_needs_reanalysis(
        "## Root Cause\n" + ("Y " * 200),
        session_id="s1", tenant_id="t1",
    )
    assert len(findings) <= 4000


# ── Recovery integration smoke ────────────────────────────────────────


def test_plan_milestone_uses_detect_plan_needs_reanalysis():
    """`_plan_milestone` MUST call the detector before it accepts a
    plan. Catches a future refactor that drops the recovery branch."""
    import inspect

    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    assert "detect_plan_needs_reanalysis" in src, (
        "_plan_milestone must invoke detect_plan_needs_reanalysis "
        "and re-run on positive signal"
    )
    assert "REANALYSIS REQUIRED" in src, (
        "re-analysis log line is missing — the recovery branch was "
        "dropped"
    )
