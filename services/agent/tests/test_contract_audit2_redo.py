"""Contract-redo plumbing — 2026-09-06 audit-2 group "redo" (PR 461).

Three defects the first audit pass left open (merge-critic sections 1 + 4,
items R-a / R-b / R-c), plus the analyzer-cache question they raise:

  R-a  The pipeline told the model two OPPOSITE things on one retry. The
       executor got `contract_redo_feedback` ("Re-apply the SAME functional
       change; change ONLY what the directive names") while the planner got
       the generic prior-fail block ("DO NOT REPEAT IT ... You MUST change
       your approach"). The planner obeyed the planner text, threw the
       correct file set away, and re-planned a different change. The
       directive was ALSO truncated twice on the way there — 400 chars when
       `mark_contract_redo_replan` stored it on `milestone.data.plan_error`,
       then 600 again when the planner rendered it — so the `BUILD <METHOD>
       <path>` line naming the exact route was cut mid-path.

  R-b  A CONTRACT REDO is an internal correction, but it arrives as
       `feedback`, so the customer was shown "🔄 Revising" — feedback they
       never sent, being "applied" to a spec that had not moved.

  R-c  `_attempt_rrp` (the number `plan_reuse_guard` + `planning_deescalation`
       budget on) is read from `v2_data.auto_retry_count`, which ONLY the
       serial driver writes. On the DAG driver it read 1 on every retry while
       `enforcement_attempt_no` — which also reads the result's stamped
       `attempt_no` — read the true 2/3. Two readers, two answers, one retry.

  + analyzer cache: on a contract redo the cached analysis is REUSED. Pinned
    as acceptable, with the evidence: the contract route never enters the
    analysis (the CONTRACTS block is a PLANNER-only injection, rebuilt from
    the durable contracts on every attempt), and the redo forces a re-plan.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from v2.agents import plan_reuse_guard
from v2.orchestration import contract_redo as cr
from v2.orchestration import spec_pipeline as sp1
from v2.orchestration import spec_pipeline_v2 as sp2

# A directive shaped like the real route_lock one: the load-bearing BUILD line
# sits past BOTH historical truncation points (400 at the store, 600 at the
# planner render).
_PAD = "\n".join(f"    - context line {i} about the diff we just rejected" for i in range(20))
_DIRECTIVE = (
    "CONTRACT_ROUTE_LOCK_VIOLATION — your commit registered a route that is not "
    "the contract's.\n" + _PAD +
    "\nBUILD GET /api/national-day-offer/current  (contract ct_nd_offer_live)"
)


def _stored_plan_error(monkeypatch, directive: str) -> str:
    """Whatever `mark_contract_redo_replan` would write to the milestone row."""
    captured: list = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            captured.append(params)

    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _Cur())
    assert cr.mark_contract_redo_replan("ms_1", directive) is True
    import json
    return json.loads(captured[0][0])["plan_error"]


# ── R-a — the two messages no longer contradict, and nothing is clipped ─────

def test_stored_directive_is_not_clipped_at_400(monkeypatch):
    stored = _stored_plan_error(monkeypatch, _DIRECTIVE)
    assert stored.startswith(cr.PLAN_ERROR_PREFIX)
    assert "BUILD GET /api/national-day-offer/current" in stored
    assert len(_DIRECTIVE) > 600           # the fixture really is past both caps
    src = inspect.getsource(cr.mark_contract_redo_replan)
    assert "[:4000]" in src and "[:400]" not in src.replace("[:4000]", "")


def test_planner_redo_section_renders_the_whole_directive(monkeypatch):
    stored = _stored_plan_error(monkeypatch, _DIRECTIVE)
    section = cr.planner_redo_section(stored)
    assert section, "a stored contract redo must get the redo-specific header"
    # The route survives BOTH hops — this is the line the planner needs.
    assert "BUILD GET /api/national-day-offer/current" in section
    assert stored in section               # verbatim, no [:600]


def test_planner_and_executor_no_longer_contradict(monkeypatch):
    stored = _stored_plan_error(monkeypatch, _DIRECTIVE)
    planner_text = cr.planner_redo_section(stored)
    executor_text = cr.contract_redo_feedback(_DIRECTIVE)
    # The executor's instruction, verbatim from contract_redo_feedback.
    assert "Re-apply the SAME functional change" in executor_text
    # ... and the planner is now told the same thing, not its opposite.
    for banned in ("DO NOT REPEAT IT", "change your approach", "Do NOT resubmit"):
        assert banned not in planner_text, banned
    assert "SAME files" in planner_text and "SAME approach" in planner_text
    assert "Do NOT re-scope" in planner_text
    # Both name the same route.
    assert "/api/national-day-offer/current" in planner_text
    assert "/api/national-day-offer/current" in executor_text


def test_generic_prior_fail_text_survives_for_non_contract_failures():
    assert cr.planner_redo_section("planner_emitted_empty_plan") == ""
    assert cr.planner_redo_section("git push failed") == ""
    assert cr.planner_redo_section("") == ""
    assert cr.planner_redo_section(None) == ""


def test_is_contract_redo_recognises_the_stored_plan_error_prefix():
    # The planner only ever sees the plan_error column, never the todo error.
    assert cr.is_contract_redo(cr.PLAN_ERROR_PREFIX + "anything at all")
    assert cr.is_contract_redo("CONTRACT_PRODUCER_MISSING — x")
    assert cr.is_contract_redo("ROUTE_COHERENCE_VIOLATION — x")
    assert not cr.is_contract_redo("planner_emitted_empty_plan")
    assert not cr.is_contract_redo("git push failed")


# ── R-b — an internal redo is not "Revising" at the customer ────────────────

def test_execution_action_label_internal_redo_is_running():
    assert cr.execution_action_label("") == "🔧 Running"
    assert cr.execution_action_label(None) == "🔧 Running"
    # a real customer revision keeps the Revising verb
    assert cr.execution_action_label("make the button green") == "🔄 Revising"
    # every internal redo shape reads as ordinary work
    for fb in (
        cr.contract_redo_feedback(_DIRECTIVE),
        cr.contract_redo_feedback("SELECTOR_COHERENCE_VIOLATION — wire the branch"),
        cr.PLAN_ERROR_PREFIX + "whatever",
    ):
        assert cr.execution_action_label(fb) == "🔧 Running", fb[:40]


def test_serial_executor_label_pins_the_helper():
    src = inspect.getsource(sp1._run_one_serial_todo_inner)
    assert "_credo.execution_action_label(feedback)" in src
    assert '"🔄 Revising" if feedback else' not in src


# ── R-c — DAG and serial drivers agree on the attempt number ────────────────

def _fake_persist(monkeypatch):
    """Stand in for `_v2_persist` (DB write + in-memory mirror)."""
    def _p(sid, v2_dict, session=None):
        if session is not None:
            data = session.get("data") or {}
            data["todo_pipeline_v2"] = v2_dict
            session["data"] = data
    monkeypatch.setattr(sp2, "_v2_persist", _p)


def test_record_retry_attempt_persists_and_is_monotonic(monkeypatch):
    _fake_persist(monkeypatch)
    session = {"id": "sid_1", "data": {"todo_pipeline_v2": {}}}
    assert cr.record_retry_attempt(session, 2, 1) == 2
    # its OWN key — `auto_retry_count` is the per-spec retry BUDGET, the
    # plan-reuse lever and the model-rung ladder, and the DAG driver has no
    # success-clear for it (2026-09-06 round-2 skeptic: six successful DAG
    # redos exhausted a spec's budget and silenced both contract gates on the
    # next resumed todo)
    v2 = sp2._v2_data_from_session(session)
    assert v2[cr.DAG_ATTEMPT_KEY]["2"] == 2 and "auto_retry_count" not in v2
    assert cr.record_retry_attempt(session, 2, 2) == 3
    assert cr.record_retry_attempt(session, 2, 1) == 3      # never downward
    # guarded inputs never raise and never write
    assert cr.record_retry_attempt(session, -1, 1) == 1
    assert cr.record_retry_attempt(session, 0, 0) == 1
    assert cr.record_retry_attempt(session, "x", 1) == 1


def test_dag_retry_makes_the_planner_see_attempt_2(monkeypatch):
    """Simulate one DAG retry: the driver calls `_parallel_prepare_retry`
    between attempt 1 and attempt 2, and the planner-side reader in
    `_run_one_todo_full_pipeline_v2` must then read 2 — the same number the
    contract gates' `enforcement_attempt_no` reads."""
    _fake_persist(monkeypatch)
    monkeypatch.setattr(sp2._ws_pool, "is_enabled", lambda: False)
    import v2.spec as _vs
    monkeypatch.setattr(_vs, "list_milestones_for_todo", lambda tid: [])
    monkeypatch.setattr(cr, "mark_contract_redo_replan", lambda mid, err: False)

    session = {"id": "sid_dag", "data": {"todo_pipeline_v2": {}}}
    # before: the pre-fix value every reader saw on every retry
    assert cr.enforcement_attempt_no(session, {}, 4, sp2._v2_data_from_session) == 1

    asyncio.run(sp2._parallel_prepare_retry(
        session, "todo_x", {"project_ids": []}, prev_error=_DIRECTIVE,
        idx=4, last_attempt_no=1))

    # the planner-side lever reader (plan_reuse_guard / planning_deescalation)
    assert cr.enforcement_attempt_no(session, {}, 4, sp2._v2_data_from_session) == 2
    # ...and the contract-gate reader, on the result the DAG driver stamps
    assert cr.enforcement_attempt_no(
        session, {"attempt_no": 2}, 4, sp2._v2_data_from_session) == 2
    # raw persisted state lives under the contract-gate key ONLY; the serial
    # driver's budget key is never touched by a DAG redo
    v2 = sp2._v2_data_from_session(session)
    assert v2[cr.DAG_ATTEMPT_KEY]["4"] == 2 and "auto_retry_count" not in v2


# ── analyzer cache on a redo: acceptable, and here is why ───────────────────

def test_cached_analysis_cannot_carry_the_contract_route():
    """Evidence for reusing the analysis on a contract redo:

    1. The contract block is injected by the PLANNER only — `_plan_milestone`
       builds "CONTRACTS YOU MUST SATISFY" from the durable contracts on
       EVERY call. `_analyze_todo` has no contract injection at all, so the
       cached analysis text cannot be the thing that named the wrong route.
    2. The redo forces a re-plan (`plan_error` ⇒ `plan_reuse_guard` refuses
       the stored plan), so the route decision is re-made from those fresh
       contracts on the retry.
    Therefore the cached analysis carries only the diagnosis the redo must
    PRESERVE ("re-apply the SAME functional change"), and re-running the
    analyzer would buy nothing but an LLM call.
    """
    plan_src = inspect.getsource(sp1._plan_milestone)
    ana_src = inspect.getsource(sp1._analyze_todo)
    assert "CONTRACTS YOU MUST SATISFY" in plan_src
    assert "CONTRACTS YOU MUST SATISFY" not in ana_src
    for marker in ("contract_is_party", "contract_type_directive",
                   "CONTRACT BINDINGS", "COMPILED CONTRACT", "_ct_block"):
        assert marker not in ana_src, marker
    # the resume short-circuit is task-scoped: analysis text + analysis_ok only
    assert "_existing_analysis and len(_existing_analysis) > 200 and _existing_ok" in ana_src
    # and the redo always re-plans
    ms = {"data": {"plan_error": cr.PLAN_ERROR_PREFIX + _DIRECTIVE}, "plan": "x" * 200}
    assert plan_reuse_guard.reused_plan_for(ms, 2, "") is None


@pytest.mark.parametrize("err", ["CONTRACT_ROUTE_LOCK_VIOLATION — x",
                                 "ROUTE_COHERENCE_VIOLATION — x",
                                 "SELECTOR_COHERENCE_VIOLATION — x"])
def test_every_redo_marker_forces_a_replan(monkeypatch, err):
    stored = _stored_plan_error(monkeypatch, err)
    assert plan_reuse_guard.reused_plan_for(
        {"data": {"plan_error": stored}, "plan": "y" * 200}, 2, "") is None
    assert cr.planner_redo_section(stored)
