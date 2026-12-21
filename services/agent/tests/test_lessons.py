"""Learning-memory pure cores (v2/lessons.py).

DB/LLM wrappers are best-effort + flag-gated; here we unit-test the pure logic
that decides what a lesson is, when it promotes, how it ranks/decays/retires,
how it becomes a constraint, and the repeat-mistake metric.
"""
from __future__ import annotations

from v2 import lessons as L

_DAY = 86_400_000


def _ev(situation, correction="", kind="feature_correct", **kw):
    return {"situation": situation, "correction": correction, "kind": kind,
            "tenant_id": "t1", "project_id": "p1", **kw}


# ── distill / key / merge ────────────────────────────────────────────
def test_trigger_key_is_order_independent():
    # token-based key → same significant tokens (any order) collapse to one key
    a = L.trigger_key("Coach summary endpoint wrong format")
    b = L.trigger_key("format wrong endpoint summary Coach")
    assert a == b and a
    # a different topic gets a different key
    assert L.trigger_key("button color css") != a


def test_distill_event_shapes_candidate():
    d = L.distill_event(_ev("Coach used OpenAI", "use Bedrock", kind="approval_reject"))
    assert d["status"] == "candidate"
    assert d["support_count"] == 1
    assert d["polarity"] == "negative"
    assert d["correction"] == "use Bedrock"
    assert d["trigger_key"]


def test_positive_kind_is_positive_polarity():
    d = L.distill_event(_ev("worked great", kind="positive"))
    assert d["polarity"] == "positive"


def test_merge_increments_support_and_confidence():
    c1 = L.distill_event(_ev("Coach used OpenAI", "use Bedrock"))
    merged = L.merge_or_new(c1, c1, now_ms=10 * _DAY)
    assert merged["support_count"] == 2
    assert merged["confidence"] > c1["confidence"]
    # brand new when no existing
    fresh = L.merge_or_new(None, c1, now_ms=_DAY)
    assert fresh["support_count"] == 1 and fresh["last_seen"] == _DAY


# ── promotion (anti-overfit) ─────────────────────────────────────────
def test_should_promote_needs_support_k():
    c = L.distill_event(_ev("x y z"))           # support 1
    assert L.should_promote(c, k=2) is False    # one-off never promotes
    c["support_count"] = 2
    assert L.should_promote(c, k=2) is True
    c["status"] = "active"
    assert L.should_promote(c, k=2) is False    # already active


# ── decay / staleness / retire ───────────────────────────────────────
def test_decay_halves_over_half_life():
    now = 100 * _DAY
    assert L.decay_confidence(0.8, now, now) == 0.8          # fresh
    decayed = L.decay_confidence(0.8, now - 30 * _DAY, now, half_life_days=30)
    assert abs(decayed - 0.4) < 0.01                          # one half-life


def test_is_stale_on_atlas_churn():
    ls = {"evidence": ["p1/app/coach.py"]}
    assert L.is_stale(ls, ["p1/app/coach.py"]) is True
    assert L.is_stale(ls, ["p1/other.py"]) is False
    assert L.is_stale(ls, []) is False


def test_should_retire_dead_candidate():
    now = 1000 * _DAY
    dead = {"status": "candidate", "confidence": 0.3,
            "last_seen": now - 400 * _DAY, "support_count": 1}
    assert L.should_retire(dead, now) is True
    strong = {"status": "active", "confidence": 0.9,
              "last_seen": now, "support_count": 5}
    assert L.should_retire(strong, now) is False


# ── retrieval ranking ────────────────────────────────────────────────
def test_rank_lessons_relevance_and_filters():
    now = 10 * _DAY
    a = {"trigger_key": "coach provider", "antipattern": "used OpenAI provider",
         "correction": "use Bedrock", "confidence": 0.8, "status": "active",
         "last_seen": now}
    b = {"trigger_key": "css button", "antipattern": "button color wrong",
         "correction": "", "confidence": 0.8, "status": "active", "last_seen": now}
    retired = {"trigger_key": "coach provider", "antipattern": "openai provider",
               "confidence": 0.9, "status": "retired", "last_seen": now}
    out = L.rank_lessons([a, b, retired], "which provider for coach",
                         now_ms=now, top_n=5)
    assert a in out and b not in out and retired not in out


# ── application: constraints + inject block ──────────────────────────
def test_lessons_to_constraints_active_negative_only():
    active = {"status": "active", "polarity": "negative",
              "antipattern": "used OpenAI", "correction": "use Bedrock"}
    cand = {"status": "candidate", "polarity": "negative", "antipattern": "x"}
    pos = {"status": "active", "polarity": "positive", "antipattern": "y"}
    out = L.lessons_to_constraints([active, cand, pos])
    assert out == ["AVOID: used OpenAI — INSTEAD: use Bedrock"]


def test_render_inject_block_empty():
    assert L.render_inject_block([], lang="en") == ""
    assert L.render_inject_block([{"antipattern": ""}], lang="en") == ""


def test_render_inject_block_tiers_active_vs_candidate():
    ls = [
        {"antipattern": "used OpenAI", "correction": "use Bedrock", "status": "active"},
        {"antipattern": "skipped tests", "status": "candidate"},
    ]
    en = L.render_inject_block(ls, lang="en")
    # active → hard constraint framing; candidate → softer hint
    assert "MUST AVOID" in en and "used OpenAI" in en
    assert "Consider" in en and "skipped tests" in en
    ar = L.render_inject_block(ls, lang="ar")
    assert "ممنوع تكرارها" in ar and "للاعتبار" in ar


def test_maintenance_plan_retires_dead_and_flags_stale():
    now = 1000 * _DAY
    dead = {"trigger_key": "a", "status": "candidate", "confidence": 0.3,
            "last_seen": now - 400 * _DAY, "support_count": 1, "evidence": []}
    strong = {"trigger_key": "b", "status": "active", "confidence": 0.9,
              "last_seen": now, "support_count": 5, "evidence": ["p1/x.py"]}
    plan = L.maintenance_plan([dead, strong], now_ms=now, changed_paths=["p1/x.py"])
    assert "a" in plan["retire"]
    assert "b" in plan["stale"] and "b" not in plan["retire"]
    assert set(plan["decayed"]) == {"a", "b"}


# ── north-star metric ────────────────────────────────────────────────
def test_repeat_mistake_rate():
    evs = [
        {"trigger_key": "a"}, {"trigger_key": "b"},
        {"trigger_key": "a"},                     # a recurred
    ]
    assert L.repeat_mistake_rate(evs) == round(1 / 2, 3)   # 1 of 2 distinct
    assert L.repeat_mistake_rate([]) == 0.0


def test_flags_default_on():
    # 2026-09-18: the learning loop is ENABLED fleet-wide by default (founder
    # directive "فعّل للكل"); day-1-safe (empty store → reads/blocks no-op).
    # An explicit off still opts a tenant/env out.
    import os
    os.environ.pop("SQ_LESSONS_ENABLED", None)
    assert L.lessons_enabled() is True
    os.environ["SQ_LESSONS_ENABLED"] = "off"
    assert L.lessons_enabled() is False
    os.environ.pop("SQ_LESSONS_ENABLED", None)
    assert L.promote_threshold() >= 1


def test_run_maintenance_guards_no_db(monkeypatch):
    # both paths short-circuit BEFORE any DB access
    monkeypatch.setenv("SQ_LESSONS_ENABLED", "off")
    assert L.run_maintenance(tenant_id="t1").get("skipped") is True   # flag off
    monkeypatch.setenv("SQ_LESSONS_ENABLED", "true")
    assert L.run_maintenance(tenant_id="").get("skipped") is True     # no tenant


def test_lesson_violations_flags_repeated_antipattern():
    active = [{"status": "active", "polarity": "negative",
               "antipattern": "used OpenAI provider directly"}]
    spec = "the spec will use OpenAI provider directly in the controller"
    assert L.lesson_violations(spec, active)            # strong echo → flagged
    assert L.lesson_violations("unrelated css change", active) == []
    # candidates are NOT enforced (only active negative lessons)
    cand = [{"status": "candidate", "polarity": "negative",
             "antipattern": "used OpenAI provider directly"}]
    assert L.lesson_violations(spec, cand) == []


def test_tenant_repeat_mistake_rate_flag_off(monkeypatch):
    monkeypatch.setenv("SQ_LESSONS_ENABLED", "off")
    assert L.tenant_repeat_mistake_rate("t1") is None
