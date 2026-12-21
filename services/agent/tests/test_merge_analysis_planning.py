"""Merge analysis+planning (cost lever, 2026-07-16). The gate is flag-OFF by
default (zero prod change) and scoped to single-project todos.
"""
import flags
from v2.orchestration import merge_analysis_planning as m


def test_default_off(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert m.is_enabled() is False
    assert m.should_merge([{"project_id": "a"}]) is False   # off ⇒ never merge


def test_single_project_merges_when_on(monkeypatch):
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert m.should_merge([{"project_id": "a"}]) is True     # 1 project
    assert m.should_merge([]) is True                        # 0 (degenerate) ok


def test_multi_project_needs_scope_flag(monkeypatch):
    # main flag on but multiproject scope OFF ⇒ 2 projects do NOT merge
    monkeypatch.setattr(flags, "is_on",
                        lambda k, **kw: k == "merge_analysis_planning")
    assert m.should_merge([{"project_id": "a"}, {"project_id": "b"}]) is False
    # single-project still merges on the main flag alone
    assert m.should_merge([{"project_id": "a"}]) is True


def test_multi_project_merges_when_scope_on(monkeypatch):
    # both flags on ⇒ multi-project merges
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert m.should_merge([{"project_id": "a"}, {"project_id": "b"}]) is True


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "is_on", boom)
    # 2026-07-18 lock-in: swallowed flag error → the locked-in default (ON).
    assert m.is_enabled() is True
    assert m.should_merge([{"project_id": "a"}]) is True
    # Multiproject is still a canary (default OFF) — a 2-project todo must
    # NOT merge when the flag store is down.
    assert m.should_merge([{"project_id": "a"}, {"project_id": "b"}]) is False


def test_synthetic_analysis_shape():
    r = m.synthetic_skipped_analysis()
    assert r["ok"] is True
    assert r["analysis"] == ""
    assert r["merged_into_planning"] is True
    assert r["rounds"] == 0


def test_merged_planner_extra_is_byte_stable():
    a = m.merged_planner_extra()
    b = m.merged_planner_extra()
    assert a == b and "submit_plan" in a and len(a) > 50


def test_merged_prompt_enforces_devin_grounding_discipline():
    # Root fix for PLAN_PARSE_FAILED (2026-07-17): the merged planner must ground
    # EVERY concrete file (Devin-style), emit ONLY a structured submit_plan, and
    # must NOT be told to stop investigating early (that caused vague/empty
    # plans on hard todos). Lock the discipline so it can't regress.
    t = m.merged_planner_extra()
    assert "submit_plan" in t
    assert "repo-relative" in t                 # concrete file paths required
    assert "INVALID" in t                        # prose plan is rejected
    assert "reference" in t or "callers" in t    # trace references (Devin LSP-style)
    # the exact anti-pattern that broke it must be gone:
    assert "stop investigating" not in t
    assert "do NOT re-read" not in t and "Do NOT re-read" not in t
