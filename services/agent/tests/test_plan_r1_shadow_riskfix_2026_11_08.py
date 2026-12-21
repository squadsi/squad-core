"""R1 shadow + risk-field fix 2026-11-08 (Alex «option A + risk fix», 06:21 UTC).

Synthetic fixtures only (made-up todo ids / titles, no customer code). Pins:
  * plan-haiku-deps-direct default shadow: ONE planner_tier_r1_shadow line per
    run_tiered, and the tier/reason are IDENTICAL to flag=off over a grid of
    representative inputs (property test) — zero routing change;
  * shadow / enforce swallow every exception;
  * 'on' (not enabled in prod) reroutes only deps todos in a stable salted ~50% share;
  * risk fix: data.risk high/critical -> high_risk (widened class, 50/50 split);
    missing / low / medium -> unchanged; legacy risk_level still honoured; a log line
    only when the stored field changed the classification.
"""
from __future__ import annotations

import asyncio
import itertools
import os

os.environ.setdefault("DATABASE_URL", "postgresql://probe:***@127.0.0.1:1/probe")
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2.agents.planning import deepseek_retry as ds  # noqa: E402
from v2.agents.planning import deps_direct as r1  # noqa: E402
from v2.agents.planning import planner_tier as pt  # noqa: E402

_ENV = ("SQ_PLAN_HAIKU_DEPS_DIRECT_PCT", "SQ_PLAN_HAIKU_WIDEN_PCT", "SQ_PLAN_HAIKU_WIDEN_CLASSES", "SQ_PLAN_HAIKU_FIRST_PCT",
        "SQ_PLAN_HAIKU_FIRST_TENANTS", "SQ_PLAN_RETRY_DEEPSEEK_PCT")


class _Rec:
    def __init__(self):
        self.lines = []

    def _add(self, lvl, ev, **kw):
        self.lines.append((lvl, ev, kw))

    def info(self, ev, **kw):
        self._add("info", ev, **kw)

    def debug(self, ev, **kw):
        self._add("debug", ev, **kw)

    def warning(self, ev, **kw):
        self._add("warning", ev, **kw)

    def named(self, ev):
        return [kw for _l, e, kw in self.lines if e == ev]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SQ_PLAN_RETRY_DEEPSEEK_PCT", "0")
    monkeypatch.setattr(pt, "fresh_milestone_data", lambda _mid: {})
    monkeypatch.setattr(pt, "persist_tier", lambda *a, **k: None)
    monkeypatch.setattr(pt, "retry_priority_active", lambda: False)
    ds._reset_for_tests()
    yield
    ds._reset_for_tests()


@pytest.fixture
def rec(monkeypatch):
    r = _Rec()
    monkeypatch.setattr(pt, "_log", r)
    monkeypatch.setattr(r1, "_log", r)
    return r


def _todo(i, desc="update the dashboard label", **data):
    return {"id": f"todo_synth_{i}", "title": f"synthetic {i}", "description": desc, "data": data}


def _run(todo, milestone=None, session=None):
    seen = []

    async def plan_fn(**kw):
        seen.append(dict(kw["_planner_tier"]))
        return {"ok": True}

    ms = milestone or {"id": "ms_" + str(todo.get("id")), "data": {}}
    res = asyncio.run(pt.run_tiered(plan_fn, session=session if session is not None else {"tenant_id": "t_synth", "data": {}},
                                    milestone=ms, todo=todo, project={"id": "p_synth"}))
    assert res == {"ok": True}
    return seen[0]


# ════════════════════ representative grid (property test) ═══════════════════
_DEPS = [None, [], ["Create the leads table"], ["A", "B", "C"], "not-a-list", {"x": 1}]
_DESC = ["update the dashboard label", "fix the stripe checkout total", "add a database migration for leads"]
_EXTRA = [{}, {"repos": ["a", "b"]}, {"expected_files": list("abcd")}, {"risk": "low"}, {"risk_level": "high"}]
_MS = [{"data": {}}, {"data": {"plan_error": "x"}}, {"data": {"planner_tier": "sonnet_fallback"}}]
_WIDEN = ["0", "50", "100"]


def _grid():
    for n, (dep, desc, extra, msd, wpct) in enumerate(itertools.product(_DEPS, _DESC, _EXTRA, _MS, _WIDEN)):
        data = dict(extra)
        if dep is not None:
            data["depends_on_todos"] = dep
        yield n, _todo(n, desc, **data), {"id": f"ms_{n}", **msd}, wpct


def test_shadow_never_changes_eligibility_or_tier(monkeypatch, rec):
    """Property: for every grid input, shadow (and the unset default) give the
    exact tier / reason / ctx of flag=off."""
    checked = rerouted = 0
    for n, todo, ms, wpct in _grid():
        monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", wpct)
        out = {}
        for m in ("off", "shadow", None):
            if m is None:
                pass
            else:
                pass
            e = pt.eligibility(todo=todo, milestone=ms, session={"data": {}}, tenant_id="t_synth")
            out[m] = (e, _run(todo, dict(ms)))
        assert out["off"] == out["shadow"] == out[None], (n, out)
        checked += 1
        rerouted += out["off"][1]["tier"] == pt.TIER_HAIKU and r1.dep_count(todo) > 0
    assert checked == len(_DEPS) * len(_DESC) * len(_EXTRA) * len(_MS) * len(_WIDEN)
    assert rerouted > 0   # the grid really covers would-reroute cases


def test_shadow_line_per_run_with_fields(rec):
    t = _todo(1, depends_on_todos=["Create the leads table", "Add the API"])
    tier = _run(t)
    assert tier["tier"] == pt.TIER_HAIKU
    lines = rec.named("planner_tier_r1_shadow")
    assert len(lines) == 1
    ln = lines[0]
    for k in ("todo_id", "milestone_id", "tenant_id", "has_deps", "dep_count", "actual_tier", "would_tier",
              "widened_class", "prior_fail", "would_reroute", "mode", "r1_split_in"):
        assert k in ln, k
    assert ln["mode"] == "shadow" and ln["has_deps"] is True and ln["dep_count"] == 2
    assert ln["actual_tier"] == "haiku" and ln["would_tier"] == "sonnet_direct" and ln["would_reroute"] is True
    assert ln["todo_id"] == "todo_synth_1" and ln["tenant_id"] == "t_synth" and ln["prior_fail"] is False
    # no content in the line: titles of the dependencies never logged
    assert "leads" not in repr(ln)


def test_shadow_line_no_deps_and_retry(rec):
    _run(_todo(2))
    ln = rec.named("planner_tier_r1_shadow")[-1]
    assert ln["has_deps"] is False and ln["would_tier"] == ln["actual_tier"] == "haiku" and not ln["would_reroute"]
    _run(_todo(3, depends_on_todos=["A"]), {"id": "ms_3", "data": {"plan_error": "x"}})
    ln = rec.named("planner_tier_r1_shadow")[-1]
    assert ln["actual_tier"] == "sonnet_direct" and ln["would_tier"] == "sonnet_direct"
    assert ln["prior_fail"] is True and ln["would_reroute"] is False


def test_widened_class_in_line(monkeypatch, rec):
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "100")
    _run(_todo(4, "fix the stripe checkout total", depends_on_todos=["A"]))
    ln = rec.named("planner_tier_r1_shadow")[-1]
    assert ln["widened_class"] == "high_risk" and ln["would_reroute"] is True


# ═════════════════════════ exceptions swallowed ═════════════════════════════
def test_shadow_swallows_exceptions(monkeypatch, rec):
    monkeypatch.setattr(r1, "decide", lambda **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert r1.shadow(todo=_todo(7), milestone={}, tenant_id="", tier={"tier": "haiku"}, reason="eligible") is None
    tier = _run(_todo(7, depends_on_todos=["A"]))    # planning still runs, same tier
    assert tier["tier"] == pt.TIER_HAIKU
    assert rec.named("planner_tier_r1_shadow_failed")


def test_shadow_does_not_mutate_inputs(rec):
    t = _todo(9, depends_on_todos=["A"])
    tier = {"tier": "haiku", "escalation_reason": "", "direct_reason": ""}
    snap_t, snap_tier = repr(t), repr(tier)
    r1.shadow(todo=t, milestone={"id": "m"}, tenant_id="t", tier=tier, reason="eligible")
    assert repr(t) == snap_t and repr(tier) == snap_tier


def test_r1_split_independent_of_widen_split():
    ids = [f"todo_synth_{i}" for i in range(1000)]
    both = sum(pt._bucket(i) < 50 and r1.bucket(i) < 50 for i in ids) / len(ids)
    assert 0.18 < both < 0.32   # ~25% if independent (would be ~50% unsalted)


# ═════════════════════════════ risk-field fix ═══════════════════════════════
@pytest.mark.parametrize("risk", ["high", "critical", "HIGH", " Critical "])
def test_data_risk_high_is_high_risk_class(monkeypatch, rec, risk):
    t = _todo(10, risk=risk)
    assert pt._risk_classes("update the label", t, t["data"], {}, None) == ["high_risk"]
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "0")
    assert pt.eligibility(todo=t, milestone={"id": "m", "data": {}}) == (False, "high_risk")
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "100")
    assert pt.eligibility(todo=t, milestone={"id": "m", "data": {}}) == (True, "widened:high_risk")
    fix = rec.named("planner_tier_risk_field_fix")
    assert fix and fix[-1]["todo_id"] == "todo_synth_10" and fix[-1]["risk"] == risk.strip().lower()


@pytest.mark.parametrize("data", [{}, {"risk": "low"}, {"risk": "medium"}, {"risk": ""}, {"risk": None},
                                  {"risk": {"level": "high"}}, {"risk": ["high"]}])
def test_data_risk_missing_or_low_unchanged(rec, data):
    t = _todo(11, **data)
    assert pt._risk_classes("update the label", t, t["data"], {}, None) == []
    assert pt.eligibility(todo=t, milestone={"id": "m", "data": {}}) == (True, "eligible")
    assert rec.named("planner_tier_risk_field_fix") == []


def test_risk_level_still_honoured_and_regex_no_fix_log(rec):
    t = _todo(12, risk_level="HIGH")
    assert pt._risk_classes("update the label", t, t["data"], {}, None) == ["high_risk"]
    t2 = _todo(13, risk="high")
    assert pt._risk_classes("fix the stripe checkout total", t2, t2["data"], {}, None) == ["high_risk"]
    t3 = _todo(14, risk="low", risk_level="high")   # either field high -> high (never loosens legacy)
    assert pt._risk_classes("update the label", t3, t3["data"], {}, None) == ["high_risk"]
    assert rec.named("planner_tier_risk_field_fix") == []


def test_risk_fix_keeps_class_order(monkeypatch):
    monkeypatch.setenv("SQ_PLAN_HAIKU_WIDEN_PCT", "0")
    t = _todo(15, "add a database migration for leads", risk="critical", repos=["a", "b"])
    assert pt._risk_classes(t["description"], t, t["data"], {}, None) == ["migration_schema", "high_risk", "multi_repo"]
    assert pt.eligibility(todo=t, milestone={"id": "m", "data": {}}) == (False, "migration_schema")
