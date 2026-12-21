"""Red→green for finalize's UNBUILT-TRACE honest-completion suppression.

Defect (prod, 2026-10-05, founder's own workspace "Alex Example's Workspace",
Acme coach-UI fixes): six specs finalized `partial_success` even though
EVERY todo completed, every milestone status=complete, and each shipped a real
PR (spec_3028e4a2175d41ad → all 3 todos completed, Studyportal#207). The sibling
specs of the SAME shape that landed a clean `completed` differ in ONE way: their
`analysis.acceptance_coverage` map is populated, while the six ghosts carry
`covered_by_todo_titles: []` for EVERY criterion.

Chain (confirmed in CloudWatch for spec_3028e4a2):
  honest_completion ... mode=apply block=true reasons=no_work_item
  → finalize.honest_failed_promotion was=failed now=partial_success

When the generator emits legacy STRING-shape acceptance criteria, the spec-gen
hardener fabricates an empty cover for every one (`spec_generator.py`); then
`coverage_honesty.classify` reads each empty cover as NOT_PLANNED, the
honest-completion gate blocks (apply) → honest FAIL → #583 promotes it to
`partial_success`. An all-empty map is a TOOLING gap (trace never built), NOT a
plan-time gap.

The finalize WIRING fix suppresses that block ONLY for the exact signature — an
all-empty traceability map on a clean all-completed/≥1-PR spec, unaddressed-only
(never stub blockers, never a genuine partial gap). This proves the two pure
decision functions plus the RED→GREEN seam: classify()+evaluate() DO block on
the defect shape (the red reality), and the suppression decision flips it to a
no-op (the green fix).
"""
from v2.orchestration.spec_pipeline_v2 import (
    _acceptance_trace_is_unbuilt,
    _should_suppress_honest_block,
)

# The exact prod signature: 3 string-shape criteria, every cover fabricated empty.
_CRITS = [
    "عند اختيار نوع الأسئلة متعدد الاختيارات يظهر السؤال مع جميع الخيارات",
    "الضغط على أي خيار يرسل اختيار الطالب ويحصل على رد",
    "الأسئلة النصية العادية تعمل كما كانت دون تغيير",
]
_EMPTY_MAP = [{"criterion": c, "covered_by_todo_titles": []} for c in _CRITS]
_FULL_MAP = [
    {"criterion": _CRITS[0], "covered_by_todo_titles": ["read mcq event"]},
    {"criterion": _CRITS[1], "covered_by_todo_titles": ["send selected option"]},
    {"criterion": _CRITS[2], "covered_by_todo_titles": ["render choice buttons"]},
]
_PARTIAL_MAP = [
    {"criterion": _CRITS[0], "covered_by_todo_titles": ["read mcq event"]},
    {"criterion": _CRITS[1], "covered_by_todo_titles": []},
    {"criterion": _CRITS[2], "covered_by_todo_titles": []},
]


# ── _acceptance_trace_is_unbuilt ─────────────────────────────────────────────

def test_all_empty_map_is_unbuilt():
    """The defect shape: criteria exist, every cover fabricated empty → unbuilt."""
    assert _acceptance_trace_is_unbuilt(_EMPTY_MAP, _CRITS) is True


def test_fully_mapped_is_built():
    assert _acceptance_trace_is_unbuilt(_FULL_MAP, _CRITS) is False


def test_partial_gap_is_built_not_suppressed():
    """A genuine partial gap (some mapped, one not) must NEVER read as unbuilt."""
    assert _acceptance_trace_is_unbuilt(_PARTIAL_MAP, _CRITS) is False


def test_no_criteria_is_not_unbuilt():
    assert _acceptance_trace_is_unbuilt(_EMPTY_MAP, []) is False


def test_missing_map_is_not_unbuilt():
    """R1 (fable): None / [] / non-list → False (stale read fails SAFE; classify
    maps no-trace-data to UNVERIFIED, which never blocks — nothing to suppress)."""
    assert _acceptance_trace_is_unbuilt(None, _CRITS) is False
    assert _acceptance_trace_is_unbuilt([], _CRITS) is False
    assert _acceptance_trace_is_unbuilt("not-a-list", _CRITS) is False
    assert _acceptance_trace_is_unbuilt([42, "x"], _CRITS) is False


# ── _should_suppress_honest_block ────────────────────────────────────────────

def test_suppress_unaddressed_only_on_unbuilt_trace():
    hc = {"block": True, "unaddressed": _CRITS, "stub_blockers": []}
    assert _should_suppress_honest_block(hc, trace_unbuilt=True) is True


def test_never_suppress_when_trace_built():
    hc = {"block": True, "unaddressed": _CRITS, "stub_blockers": []}
    assert _should_suppress_honest_block(hc, trace_unbuilt=False) is False


def test_never_suppress_stub_blockers():
    """Piece 2 is diff-grounded — a stub block is real even on an unbuilt trace."""
    hc = {"block": True, "unaddressed": _CRITS,
          "stub_blockers": [{"criterion": _CRITS[0]}]}
    assert _should_suppress_honest_block(hc, trace_unbuilt=True) is False


def test_never_suppress_stub_only():
    hc = {"block": True, "unaddressed": [], "stub_blockers": [{"criterion": "x"}]}
    assert _should_suppress_honest_block(hc, trace_unbuilt=True) is False


def test_no_suppress_on_empty_or_bad_verdict():
    assert _should_suppress_honest_block({}, trace_unbuilt=True) is False
    assert _should_suppress_honest_block(None, trace_unbuilt=True) is False


# ── Composed RED→GREEN across the real gate seam ─────────────────────────────

def test_red_gate_blocks_defect_shape_then_green_suppresses(monkeypatch):
    """RED: the real classify()+evaluate() seam DOES hard-fail the defect shape
    (all-empty map, gaps=all, all todos completed) under apply. GREEN: the
    finalize suppression decision turns that block into a no-op, so
    `honest_state_from_verdict` is never consulted and the spec stays completed."""
    from v2.orchestration import coverage_honesty as ch
    from v2.orchestration import honest_completion_gate as hcg

    # All three criteria mapped to an EMPTY cover; every covering-todo state done.
    todo_states = {
        "read mcq event": "completed",
        "send selected option": "completed",
        "render choice buttons": "completed",
    }
    report = ch.classify(
        criteria=_CRITS,
        structured=_EMPTY_MAP,
        gaps=list(_CRITS),              # the hardener also flags all as gaps
        todo_states=todo_states,
    )
    # RED: every criterion reads NOT_PLANNED, the gate blocks as an honest FAIL.
    assert all(r["verdict"] == ch.NOT_PLANNED for r in report)
    verdict = hcg.evaluate(coverage_report=report, stub_hits=[], critical_spec=False)
    assert verdict["block"] is True
    assert verdict["unaddressed"]
    assert not verdict.get("stub_blockers")
    assert hcg.honest_state_from_verdict("completed", verdict) == "failed"

    # GREEN: the trace is unbuilt → the finalize wiring suppresses the block.
    trace_unbuilt = _acceptance_trace_is_unbuilt(_EMPTY_MAP, _CRITS)
    assert trace_unbuilt is True
    assert _should_suppress_honest_block(verdict, trace_unbuilt) is True


def test_control_fully_mapped_delivered_never_blocks(monkeypatch):
    """A correctly-traced sibling (the specs that landed `completed`): every
    criterion DELIVERED → the gate never blocks → nothing to suppress."""
    from v2.orchestration import coverage_honesty as ch
    from v2.orchestration import honest_completion_gate as hcg
    todo_states = {
        "read mcq event": "completed",
        "send selected option": "completed",
        "render choice buttons": "completed",
    }
    report = ch.classify(
        criteria=_CRITS, structured=_FULL_MAP, gaps=[], todo_states=todo_states,
    )
    assert all(r["verdict"] == ch.DELIVERED for r in report)
    verdict = hcg.evaluate(coverage_report=report, stub_hits=[], critical_spec=False)
    assert verdict["block"] is False
    assert _should_suppress_honest_block(
        verdict, _acceptance_trace_is_unbuilt(_FULL_MAP, _CRITS)) is False


def test_control_partial_gap_blocks_and_is_not_suppressed(monkeypatch):
    """A genuine partial gap: one real criterion unplanned → the gate blocks AND
    the suppression refuses (the trace IS built), so the honest fail survives."""
    from v2.orchestration import coverage_honesty as ch
    from v2.orchestration import honest_completion_gate as hcg
    todo_states = {"read mcq event": "completed"}
    report = ch.classify(
        criteria=_CRITS, structured=_PARTIAL_MAP,
        gaps=[_CRITS[1], _CRITS[2]], todo_states=todo_states,
    )
    verdict = hcg.evaluate(coverage_report=report, stub_hits=[], critical_spec=False)
    assert verdict["block"] is True
    assert _should_suppress_honest_block(
        verdict, _acceptance_trace_is_unbuilt(_PARTIAL_MAP, _CRITS)) is False
