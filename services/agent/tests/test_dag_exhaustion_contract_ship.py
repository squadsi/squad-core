"""2026-10-14 — the Example "English course title" incident (spec_984af46a0).

A cross-service spec (Admin Panel consumer + Backend v1 .NET producer) shipped a
BROKEN HALF: the frontend PR landed a call to POST /api/courses/course, the
backend todo FAILED after 3 identical attempts (executor burned 18-36 rounds and
wrote ZERO files — telemetry atlas=0/grep=0/read=0/write=0), and the customer saw
a useless generic "didn't land — send it again" plus a soft "double-check these
calls line up".

Three root defects, pinned from prod + code, fixed together:

  #1  The DAG-parallel driver never escalated the executor model across its 3
      attempts (the SERIAL path does — "three independent shots"), so a model
      that couldn't emit parseable tool calls failed identically all 3 times.
  #2  "execution produced 0 file changes" had no cause pattern → classified
      `unknown` → the customer got the generic blurb AND exhaustion_error's stash
      refused to preserve it (unknown is _SKIP_CAUSES) → collapsed to the literal
      "exhausted retries".
  #3  The cross-service honest note said "The changes are in — please
      double-check" (falsely reassuring) and leaked the raw ('POST','/path')
      tuple, even when the producer side never landed at all.
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── #1 — DAG path escalates the executor model per attempt ──────────────────
def test_dag_retry_escalates_executor_model_per_attempt():
    """Source assertion (py3.9 standalone can't import v2/__init__): the
    DAG-parallel attempt loop wraps each execution in `_dag_retry_model_rung`,
    and that helper sets `_retry_priority_var` to the attempt offset so attempt N
    runs on the Nth chain model (the resolver honours SQ_CROSS_MODEL_RETRY)."""
    p = os.path.join(_AGENT_DIR, "v2", "orchestration", "spec_pipeline_v2.py")
    src = open(p, encoding="utf-8").read()
    # (1) the parallel driver uses the rung CM around the execution call —
    # scoped to _run_one_todo_parallel_v2 so a serial-only wiring can't satisfy it
    assert "async def _run_one_todo_parallel_v2" in src
    body = src.split("async def _run_one_todo_parallel_v2", 1)[1]
    body = body.split("\nasync def ", 1)[0].split("\ndef ", 1)[0]
    assert "_dag_retry_model_rung(attempt)" in body, "DAG loop must wrap exec in the rung CM"
    # (2) the CM sets the retry-priority var to the attempt offset (N → rung N-1)
    assert "def _dag_retry_model_rung" in src
    cm = src.split("def _dag_retry_model_rung", 1)[1].split("\nasync def ", 1)[0]
    assert "_retry_priority_var" in cm
    assert "max(0, attempt - 1)" in cm


# ── #2 — the 0-file failure is a classified cause, not `unknown` ────────────
def test_zero_file_change_classifies_as_executor_no_writes():
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    assert _classify_failure_cause("execution produced 0 file changes") == "executor_no_writes"
    assert _classify_failure_cause("executor produced 0 files after 30 rounds") == "executor_no_writes"
    # a genuine empty PLAN is still planner_blocked (distinct cause, matched first)
    assert _classify_failure_cause("planner_emitted_empty_plan") == "planner_blocked"


def test_zero_file_change_gets_honest_blurb_not_generic():
    from v2.orchestration.spec_pipeline_v2 import (
        _CASCADE_CUSTOMER_BLURB,
        scrub_error_for_customer,
    )
    assert "executor_no_writes" in _CASCADE_CUSTOMER_BLURB
    msg = scrub_error_for_customer("execution produced 0 file changes")
    # NOT the generic unknown-cause fallback
    assert "didn't land on our end" not in msg
    # final-msg-clarity (2026-10-21): honest reason + next step, no resend advice
    from v2.orchestration.failure_copy import CLEAR_REASON, NEXT_PLAIN  # verifyfix 2026-11-12: never «by hand»
    assert msg == f"{CLEAR_REASON['executor_no_writes']}. {NEXT_PLAIN}"
    assert "resend" not in msg.lower() and "send it again" not in msg.lower()
    # the blurb owns the failure ("a Squad-side problem") and never leaks jargon
    low = msg.lower()
    assert "squad-side problem" in low
    for jargon in ("write_file", "0 file", "tool call", "round", "executor"):
        assert jargon not in low


def test_exhaustion_error_now_preserves_the_zero_write_cause():
    """The whole point of #2's classification: a classifiable cause is kept in
    the cross-attempt stash, so an empty FINAL error no longer collapses to the
    literal "exhausted retries"/unknown. exhaustion_error imports standalone."""
    import importlib.util
    p = os.path.join(_AGENT_DIR, "v2", "agents", "exhaustion_error.py")
    spec = importlib.util.spec_from_file_location("ee_mod", p)
    ee = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ee)

    # the new cause must NOT be in _SKIP_CAUSES, or the stash would drop it
    assert "executor_no_writes" not in ee._SKIP_CAUSES

    err = "execution produced 0 file changes"
    classify_fixed = lambda e: "executor_no_writes" if "0 file" in e.lower() else "unknown"  # noqa: E731
    stash = ee.stash_last_real_error({}, 3, err, classify_fixed)
    assert stash.get("3") == err
    assert ee.exhaustion_error("", stash.get("3")) == err          # preserved

    # before #2 (classifier blind → unknown) it WOULD have collapsed
    stash_blind = ee.stash_last_real_error({}, 3, err, lambda e: "unknown")
    assert stash_blind == {}
    assert ee.exhaustion_error("", stash_blind.get("3")) == "exhausted retries"


# ── #3 — the cross-service honest note ──────────────────────────────────────
def test_honest_note_renders_endpoint_cleanly_never_a_tuple():
    """The note that shipped to the customer literally contained the Python
    tuple repr ('POST', '/api/courses/course'). It must render "POST /path"."""
    from v2.contracts.contract_registry import drift_honest_note
    note = drift_honest_note(
        [{"side": "consumer", "reason": "unverifiable",
          "treaty_endpoint": ("POST", "/api/courses/course")}])
    assert "POST /api/courses/course" in note
    assert "('POST'" not in note and "'," not in note


def test_honest_note_warns_against_merging_one_side_alone():
    """The old copy said 'The changes are in — please double-check', which reads
    as a minor nit. The incident (frontend shipped, backend failed) needs an
    explicit warning not to merge one side alone — true for EVERY residual case,
    so the note is deliberately uniform (no reason-based producer-unbuilt branch
    that would be dead here / false-alarm on dynamic routes)."""
    from v2.contracts.contract_registry import drift_honest_note
    note = drift_honest_note(
        [{"side": "producer", "reason": "field_drift", "treaty_endpoint": ("GET", "/api/x")}])
    assert "The changes are in" not in note          # the falsely-reassuring copy is gone
    assert "one side on its own" in note.lower()
    assert "didn't land" in note.lower()
    assert "GET /api/x" in note


def test_honest_note_endpoint_label_never_leaks_tuple_repr():
    from v2.contracts.contract_registry import _drift_endpoint_label
    assert _drift_endpoint_label({"treaty_endpoint": ("POST", "/a/b")}) == "POST /a/b"
    assert _drift_endpoint_label({"treaty_endpoint": "GET /c"}) == "GET /c"
    assert _drift_endpoint_label({}) == ""
