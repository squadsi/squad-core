"""2026-10-14 — the Example trainer "English name" loop (spec_e4a920d5).

The per-todo planner `ask_user` path had NO per-conversation cap. Each customer
answer re-drove the todo, the planner re-emitted the SAME clarification, parked,
got answered, re-asked … unbounded — prod showed `planning_rounds_total=66`, the
customer answered ~4× and it kept repeating. The #602 conversation budget never
caught it because (a) it only gated the cold intake gate, and (b) planner
questions were never recorded, so `recent_question_count` was blind to them. The
English-regex self-serve/redundant guards also missed it: the question was Arabic.

Fix (language-agnostic loop-breaker):
  * `record_planner_question` — planner asks are now recorded (visible + counted).
  * `planner_asks_exhausted` — reuses the #602 budget on the planner path.
  * the ask_user block STOPS (fails clean, awaiting_user_input=False) once the
    budget is hit, so the resume can't re-park → the loop dies.
  * new `clarification_budget_exhausted` cause + honest blurb; exempt from
    cascade-abort (per-todo stop, not a whole-spec kill).
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── cause classification + honest customer copy ─────────────────────────────
def test_budget_exhausted_classifies_and_gets_honest_blurb():
    from v2.orchestration.spec_pipeline_v2 import (
        _CASCADE_CUSTOMER_BLURB,
        _classify_failure_cause,
        scrub_error_for_customer,
    )
    err = "clarification_budget_exhausted: asked 4 question(s) in window (>= 4); ..."
    assert _classify_failure_cause(err) == "clarification_budget_exhausted"
    assert "clarification_budget_exhausted" in _CASCADE_CUSTOMER_BLURB
    msg = scrub_error_for_customer(err)
    assert "didn't land on our end" not in msg          # not the generic fallback
    # final-msg-clarity (2026-10-21): honest reason + next step, no resend advice
    from v2.orchestration.failure_copy import CLEAR_NEXT, CLEAR_REASON
    assert msg == (f"{CLEAR_REASON['clarification_budget_exhausted']}. "
                   f"{CLEAR_NEXT['clarification_budget_exhausted']}")
    assert "resend" not in msg.lower()
    low = msg.lower()
    for jargon in ("budget", "clarification_", "planner", "round", "window"):
        assert jargon not in low


# ── owner mapping (imports without db — runs locally) ───────────────────────
def test_budget_exhausted_is_squad_owned():
    from observability.failure_ledger import CAUSE_OWNER, classify_owner
    assert CAUSE_OWNER.get("clarification_budget_exhausted") == ("planner", "squad")
    assert classify_owner("clarification_budget_exhausted") == ("planner", "squad")


# ── state.py helpers exist + are fail-open ──────────────────────────────────
def test_state_has_record_and_budget_helpers():
    p = os.path.join(_AGENT_DIR, "clarification", "state.py")
    src = open(p, encoding="utf-8").read()
    assert "def record_planner_question(" in src
    assert "def planner_asks_exhausted(" in src
    # budget reuses the #602 flags
    b = src.split("def planner_asks_exhausted", 1)[1].split("\ndef ", 1)[0]
    assert "clarification_conversation_budget" in b
    assert "clarification_budget_window_min" in b
    assert "recent_question_count(" in b
    # record inserts into the same table recent_question_count reads
    r = src.split("def record_planner_question", 1)[1].split("\ndef ", 1)[0]
    assert "INSERT INTO clarification_questions" in r
    # fable R1: round_number is CHECK (BETWEEN 1 AND 3) — must clamp or the
    # INSERT silently violates it past round 3 and the count saturates → loop
    # survives. The count rises by ROWS (round is audit-only), so clamping is safe.
    assert "min(max(rnd, 1), 3)" in r
    # fable R2: budget clamp so a 0/negative flag can't fail-closed fleet-wide.
    assert "max(1, min(20, budget))" in b


# ── the ask_user block gates on the budget BEFORE parking ───────────────────
def test_ask_user_block_stops_on_exhausted_budget():
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_pipeline_v2.py")
    src = open(p, encoding="utf-8").read()
    # locate the ask_user handling region (between the self-serve guard and park)
    assert "planner_asks_exhausted(" in src
    assert "record_planner_question(" in src
    region = src.split("planner_asks_exhausted(", 1)[1][:1200]
    # on exhaustion it must NOT re-park: fail clean with awaiting_user_input False
    assert '"awaiting_user_input": False' in region
    assert "clarification_budget_exhausted:" in region
    # and the budget check must come BEFORE the park_and_ask call
    i_budget = src.index("planner_asks_exhausted(")
    i_park = src.index("_pp.park_and_ask(", i_budget)
    i_record = src.index("record_planner_question(", i_budget)
    assert i_budget < i_record < i_park, "budget gate + record must precede park_and_ask"


# ── cascade-abort exemption (a per-todo stop, not a whole-spec kill) ────────
def test_budget_exhausted_is_cascade_exempt():
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_pipeline_v2.py")
    src = open(p, encoding="utf-8").read()
    # 2026-10-21: manual_settings (a non-code step, v2/orchestration/manual_steps.py)
    # is exempt for the same reason — a per-todo stop, never a whole-spec kill.
    # 2026-10-21: executor_docs_only (GATE 3 docs-only) is per-todo like no_writes.
    assert ('if _cause not in ("unknown", "executor_no_writes", "executor_docs_only", '
            '"clarification_budget_exhausted", "manual_step", "manual_settings"):') in src
