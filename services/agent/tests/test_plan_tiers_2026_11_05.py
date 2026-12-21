"""Planning tiers 2026-11-05 (Alex «الاثنين»): plan-haiku-widen (first-pass
multi_repo / migration_schema / high_risk todos may try Haiku, staged pct, judge
cap 6) + SQ_PLAN_RETRY_DEEPSEEK_PCT (DeepSeek before Sonnet on planning retries).

Synthetic fixtures only (made-up repos / todos, no customer code). Runs the REAL
_plan_milestone through the harness of test_planfix_haiku_first_2026_11_03.

Pins:
  * widened classes try Haiku only for the pct share (stable per todo id), tagged
    haiku_widened; excluded ones keep the exact legacy Sonnet-direct reason/tags;
  * existing eligible todos are unchanged by the widen pct; retries / owner
    removal steps never go to Haiku;
  * Haiku judge cap 6 (env-tunable), legacy 3
  * DeepSeek only for retries (never first pass), only for the pct share, the
    same judge minus the file cap + every downstream validator; ANY failure →
    Sonnet in the same planning attempt (milestone ok, no extra plan_fn call
    when DeepSeek never ran); billing/auth error → tier disabled for the process;
  * flag store is actually read (not env only); pct 0 → exact legacy.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("DATABASE_URL", "postgresql://probe:***@127.0.0.1:1/probe")
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from tests.test_planfix_haiku_first_2026_11_03 import (  # noqa: E402
    HAIKU,
    SONNET,
    _harness,
    _ok,
    _plan_args,
    _submit,
)
from v2.agents.planning import deepseek_retry as ds  # noqa: E402
from v2.agents.planning import planner_tier as pt  # noqa: E402

DS = ("openai/deepseek-v4-pro", "deepseek_direct")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("SQ_PLAN_HAIKU_WIDEN_PCT", "SQ_PLAN_HAIKU_WIDEN_CLASSES",
              "SQ_PLAN_HAIKU_MAX_FILES", "SQ_PLAN_RETRY_DEEPSEEK_PCT", "SQ_PLAN_RETRY_DEEPSEEK_TIMEOUT_S",
              "SQ_PLAN_RETRY_DEEPSEEK_MODEL", "SQ_PLAN_HAIKU_FIRST_PCT", "SQ_PLAN_HAIKU_FIRST_TENANTS"):
        monkeypatch.delenv(k, raising=False)
    ds._reset_for_tests()
    yield
    ds._reset_for_tests()


def _E(todo, milestone=None, **k):
    return pt.eligibility(todo=todo, milestone=milestone or {"id": "m1", "data": {}}, **k)


def _ds_ready(monkeypatch, outcomes=None):
    monkeypatch.setattr(ds, "provider_ready", lambda _p: "")
    rec = outcomes if outcomes is not None else []
    monkeypatch.setattr(ds, "record_outcome", lambda mid, tid, out, **k: rec.append((mid, tid, out)))
    return rec


# ════════════════════════ change 1: widen Haiku-first ══════════════════════
@pytest.mark.parametrize("desc,extra,cls", [
    ("add a database migration for the leads table", None, "migration_schema"),
    ("update the label", {"risk_level": "HIGH"}, "high_risk"),
    ("fix the stripe checkout total", None, "high_risk"),
    ("update the label", {"repos": ["a", "b"]}, "multi_repo"),
])
def test_widened_class_tries_haiku_when_in_share(monkeypatch, desc, extra, cls):
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        _submit(kw, _plan_args([f"src/app/f{i}.py" for i in range(5)]))   # 5 files: over the old cap
        return _ok()

    rec, run, _ = _harness(monkeypatch, llm=llm, todo_desc=desc, todo_extra=extra,
                           env={"SQ_PLAN_HAIKU_WIDEN_PCT": "100", "SQ_PLAN_RETRY_DEEPSEEK_PCT": "0"})
    res = run()
    assert res["ok"] is True
    assert rec.walks == 0 and [c[1] for c in rec.calls] == [HAIKU[0]]
    t = dict(rec.calls[0][3] or ())
    assert t["planner_tier"] == "haiku" and t["haiku_widened"] == cls


def test_widen_pct_is_stable_per_todo_and_about_half(monkeypatch):
    ids = [f"todo_synth_{i}" for i in range(400)]
    picks = [_E({"id": i, "description": "fix the stripe checkout total"})[0] for i in ids]
    again = [_E({"id": i, "description": "fix the stripe checkout total"})[0] for i in ids]
    assert picks == again
    assert 0.40 < sum(picks) / len(ids) < 0.60
    # existing eligible todos are NOT touched by the widen pct
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "0")
    assert all(_E({"id": i, "description": "update the dashboard label"}) == (True, "eligible") for i in ids[:50])


def test_widen_combined_classes_and_class_list(monkeypatch):
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "100")
    t = {"id": "t1", "description": "add a migration for the payments table", "data": {"repos": ["a", "b"]}}
    assert _E(t) == (True, "widened:migration_schema+high_risk+multi_repo")
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_CLASSES", "multi_repo")
    assert _E(t) == (False, "migration_schema")
    assert _E({"id": "t2", "description": "x", "data": {"repos": ["a", "b"]}}) == (True, "widened:multi_repo")


def test_widen_never_takes_retries_or_removals(monkeypatch):
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "100")
    t = {"id": "t1", "description": "add a migration for the leads table"}
    assert _E(t, {"id": "m1", "data": {"plan_error": "x"}}) == (False, "retry")
    assert _E(t, {"id": "m1", "data": {"planning_rounds_total": 4}}) == (False, "retry")
    assert _E(t, {"id": "m1", "data": {"planner_tier": "sonnet_fallback"}}) == (False, "sticky_escalated")
    from v2 import test_policy as tp
    assert _E({"id": "t1", "description": "remove the tests " + tp.MARK_REMOVE})[1] == "owner_removal"
    # >3 hinted files still Sonnet-direct
    assert _E({"id": "t1", "description": "x", "data": {"repos": ["a", "b"], "expected_files": list("abcd")}}) \
        == (False, "files_gt_3")


def test_widened_haiku_over_cap_escalates_sticky_to_sonnet(monkeypatch):
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        if model == HAIKU[0]:
            _submit(kw, _plan_args([f"src/f{i}.py" for i in range(7)]))
        else:
            _submit(kw, _plan_args(["src/app/sonnet.py"]))
        return _ok()

    rec, run, session = _harness(monkeypatch, llm=llm, todo_desc="update the label",
                                 todo_extra={"repos": ["a", "b"]},
                                 env={"SQ_PLAN_HAIKU_WIDEN_PCT": "100", "SQ_PLAN_RETRY_DEEPSEEK_PCT": "0"})
    res = run()
    assert res["ok"] is True and "src/app/sonnet.py" in res["plan_text"]
    t = dict(rec.calls[-1][3] or ())
    assert t["planner_tier"] == "sonnet_fallback" and t["escalation_reason"] == "plan_over_6_files"
    assert t["haiku_widened"] == "multi_repo"
    assert "ms_probe_0001" in session["data"]["_planner_tier_sticky"]


# ════════════════════════ change 2: DeepSeek on retries ════════════════════
def _retry_harness(monkeypatch, llm, *, env=None, reanalysis=False):
    rec, run, session = _harness(monkeypatch, llm=llm, reanalysis=reanalysis,
                                 env={"SQ_PLAN_RETRY_DEEPSEEK_PCT": "100", **(env or {})})
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {"planning_rounds_total": 6})
    return rec, run, session


def test_retry_deepseek_accepted(monkeypatch):
    outs = _ds_ready(monkeypatch)
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        _submit(kw, _plan_args([f"src/app/f{i}.py" for i in range(8)]))   # no file cap for DeepSeek
        return _ok()

    rec, run, _ = _retry_harness(monkeypatch, llm)
    res = run()
    assert res["ok"] is True
    assert rec.walks == 0 and [c[1] for c in rec.calls] == [DS[0]]
    t = dict(rec.calls[0][3] or ())
    assert t["planner_tier"] == "deepseek_retry" and t["direct_reason"] == "retry" and t["tier_try"]
    assert [o[2] for o in outs] == ["accepted"] and outs[0][1] == t["tier_try"]


async def _slow(*_a, **_k):
    await asyncio.sleep(5)
    return _ok()


_DS_FAILS = {
    "provider_error": lambda kw: (_ for _ in ()).throw(RuntimeError("upstream 500")),
    "billing_auth": lambda kw: (_ for _ in ()).throw(RuntimeError("Error code: 402 - Insufficient Balance")),
    "timeout": lambda kw: _slow(),
    "no_submit_plan": lambda kw: _ok(rounds=3, analysis="prose plan " * 50),
    "gate_reject": lambda kw: _ok(rounds=3, ok=False, analysis="short"),
    "empty_plan": lambda kw: (_submit(kw, _plan_args([])), _ok())[1],
    "marker_no_changes_needed": lambda kw: (_submit(kw, _plan_args([], summary="NO_CHANGES_NEEDED: done")), _ok())[1],
    "marker_blocked": lambda kw: (_submit(kw, _plan_args([], summary="BLOCKED: no source")), _ok())[1],
    "invalid_path": lambda kw: (_submit(kw, _plan_args(["src/*.py"])), _ok())[1],
    "missing_files": lambda kw: (_submit(kw, _plan_args(["src/ghost.py"])), _ok())[1],
}


@pytest.mark.parametrize("mode", sorted(_DS_FAILS))
def test_each_deepseek_failure_falls_through_to_sonnet_same_attempt(monkeypatch, mode):
    outs = _ds_ready(monkeypatch)
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: mode != "missing_files"))

    def llm(kw, model, rec):
        if model == DS[0]:
            return _DS_FAILS[mode](kw)
        _submit(kw, _plan_args(["src/app/sonnet.py"]))
        return _ok()

    env = {"SQ_PLAN_RETRY_DEEPSEEK_TIMEOUT_S": "1"} if mode == "timeout" else {}
    rec, run, _ = _retry_harness(monkeypatch, llm, env=env)
    res = run()
    assert res["ok"] is True, (mode, res.get("error"))
    assert "src/app/sonnet.py" in res["plan_text"]
    assert [c[1] for c in rec.calls][0] == DS[0] and rec.calls[-1][1] == SONNET[0]
    assert rec.walks == 1, mode
    t = dict(rec.calls[-1][3] or ())
    assert t["planner_tier"] == "sonnet_after_deepseek" and t["escalation_reason"] == mode
    assert [o[2] for o in outs] == [mode]
    if mode == "billing_auth":
        assert ds.disabled_reason()
        assert ds.choose(reason="retry", todo={"id": "x"}, milestone={"id": "m"}) == (False, "disabled_for_process")
    else:
        assert not ds.disabled_reason()


def test_deepseek_plan_needing_validator_pass_replans_on_sonnet(monkeypatch):
    outs = _ds_ready(monkeypatch)
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        _submit(kw, _plan_args(["src/app/ds.py" if model == DS[0] else "src/app/sonnet.py"]))
        return _ok()

    rec, run, _ = _retry_harness(monkeypatch, llm, reanalysis=True)
    res = run()
    assert res["ok"] is True and "src/app/sonnet.py" in res["plan_text"]
    assert dict(rec.calls[-1][3] or ())["escalation_reason"] == "followup_reanalysis"
    assert [o[2] for o in outs] == ["followup_reanalysis"]
    assert not any(c[1] == DS[0] and "re-analysis pass" in c[2].get("context", "") for c in rec.calls)


def test_first_pass_never_goes_to_deepseek(monkeypatch):
    _ds_ready(monkeypatch)
    monkeypatch.setattr(pt, "make_file_exists", lambda _pid: (lambda p: True))

    def llm(kw, model, rec):
        _submit(kw, _plan_args(["src/app/x.py"]))
        return _ok()

    for desc, extra in (("update the label", None), ("fix the stripe checkout total", None),
                        ("update the label", {"repos": ["a", "b"]})):
        rec, run, _ = _harness(monkeypatch, llm=llm, todo_desc=desc, todo_extra=extra,
                               env={"SQ_PLAN_RETRY_DEEPSEEK_PCT": "100", "SQ_PLAN_HAIKU_WIDEN_PCT": "0"})
        assert run()["ok"] is True
        assert all(c[1] != DS[0] for c in rec.calls), desc


def test_pct_zero_is_legacy_and_does_not_touch_provider(monkeypatch):
    def boom(_p):
        raise AssertionError("provider_ready must not run at pct 0")
    monkeypatch.setattr(ds, "provider_ready", boom)

    def llm(kw, model, rec):
        _submit(kw, _plan_args(["src/app/sonnet.py"]))
        return _ok()

    rec, run, _ = _retry_harness(monkeypatch, llm, env={"SQ_PLAN_RETRY_DEEPSEEK_PCT": "0"})
    assert run()["ok"] is True
    assert [c[1] for c in rec.calls] == [SONNET[0]]
    assert dict(rec.calls[0][3] or ()) == {"planner_tier": "sonnet_direct", "direct_reason": "retry"}


def test_choose_rules(monkeypatch):
    _ds_ready(monkeypatch)
    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "100")
    m = {"id": "m1", "data": {}}
    assert ds.choose(reason="eligible", todo={"id": "t"}, milestone=m) == (False, "not_retry")
    assert ds.choose(reason="multi_repo", todo={"id": "t"}, milestone=m) == (False, "not_retry")
    assert ds.choose(reason="retry", todo={"id": "t"}, milestone=m) == (True, "chosen")
    assert ds.choose(reason="sticky_escalated", todo={"id": "t"}, milestone=m) == (True, "chosen")
    assert ds.choose(reason="retry", todo={"id": "t"},
                     milestone={"id": "m1", "data": {"deepseek_retry_failed": True}}) == (False, "sticky_failed")
    monkeypatch.setattr(ds, "provider_ready", lambda _p: "provider_no_key")
    assert ds.choose(reason="retry", todo={"id": "t"}, milestone=m) == (False, "provider_no_key")
    monkeypatch.setattr(ds, "provider_ready", lambda _p: "")
    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "25")
    picks = [ds.choose(reason="retry", todo={"id": f"todo_synth_{i}"}, milestone=m)[0] for i in range(400)]
    assert 0.17 < sum(picks) / 400 < 0.33
    assert picks == [ds.choose(reason="retry", todo={"id": f"todo_synth_{i}"}, milestone=m)[0] for i in range(400)]


def test_deepseek_not_tried_means_no_extra_plan_call(monkeypatch):
    """A retry that never reached the DeepSeek call (resume short-circuit / early
    budget return) is NOT re-run — exactly the legacy single call."""
    _ds_ready(monkeypatch)
    seen = []

    async def fake_pm(**kw):
        seen.append(dict(kw["_planner_tier"]))
        return {"ok": False, "error": "planning budget exhausted"}

    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "100")
    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {"plan_error": "x"})
    res = asyncio.run(pt.run_tiered(fake_pm, session={"id": "s", "data": {}}, milestone={"id": "ms_z", "data": {}},
                                    todo={"id": "t_z", "description": "x"}, project={}, wa_send=None))
    assert res["ok"] is False and len(seen) == 1 and seen[0]["tier"] == "deepseek_retry"


def test_deepseek_late_reject_reruns_on_sonnet(monkeypatch):
    outs = _ds_ready(monkeypatch)
    seen = []

    async def fake_pm(**kw):
        tier = kw["_planner_tier"]
        seen.append(tier["tier"])
        if tier["tier"] == "deepseek_retry":
            tier["tried"] = True
            return {"ok": False, "error": "plan contract strict reject"}
        return {"ok": True}

    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "100")
    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda *a, **k: {"plan_error": "x"})
    res = asyncio.run(pt.run_tiered(fake_pm, session={"id": "s", "data": {}}, milestone={"id": "ms_z", "data": {}},
                                    todo={"id": "t_z", "description": "x"}, project={}, wa_send=None))
    assert res["ok"] is True and seen == ["deepseek_retry", "sonnet_after_deepseek"]
    assert [o[2] for o in outs] == ["late_reject"]


def test_classify_and_disable_logs_once(monkeypatch):
    assert ds.classify_exception(RuntimeError("Error code: 402 - Insufficient Balance")) == "billing_auth"
    assert ds.classify_exception(RuntimeError("AuthenticationError: invalid api key")) == "billing_auth"
    assert ds.classify_exception(TimeoutError()) == "timeout"
    assert ds.classify_exception(RuntimeError("upstream 500")) == "provider_error"
    calls = []
    monkeypatch.setattr(ds._log, "warning", lambda *a, **k: calls.append(a))
    ds.disable("a")
    ds.disable("b")
    assert len(calls) == 1 and ds.disabled_reason() == "a"


def test_record_outcome_never_raises(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_cursor", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    ds.record_outcome("ms_x", "try1", "accepted", latency_s=1.0)
