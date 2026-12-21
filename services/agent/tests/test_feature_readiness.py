"""P1: design-readiness score + hard build gates (v2/feature_readiness.py).

Score is informational; the gates are the wall. They block ONLY objective
correctness failures (ungrounded build / skipped work / code-answerable
question), never open product questions — that's the user's call via 'build'.
"""
from __future__ import annotations

from v2.agents.discovery.models import (
    ComponentInventoryItem,
    DiscoveryQuestion,
    DiscoveryReport,
    DiscoverySessionState,
    DiscoveryStep,
    ProjectInvolvement,
    WorkspaceProject,
)
from v2.feature_readiness import (
    code_answerable_questions,
    customer_next_step,
    existing_components,
    gate_design_buildable,
    ground_inventory,
    partial_components,
    render_blockers_customer,
    score_design,
)


def _state(read_files=("p1/app/coach.py",)) -> DiscoverySessionState:
    s = DiscoverySessionState(workspace_projects=[WorkspaceProject(id="p1")])
    s.read_files = set(read_files)
    return s


def _solid_report(**over) -> DiscoveryReport:
    base = dict(
        summary="Add Coach AI",
        per_project_analysis=[ProjectInvolvement(project_id="p1", affects=True)],
        plan=[DiscoveryStep(title="Add endpoint", acceptance_check="returns 200")],
        component_inventory=[
            ComponentInventoryItem(component="Endpoint", status="missing"),
        ],
        questions=[],
        confidence=0.9,
    )
    base.update(over)
    return DiscoveryReport(**base)


def test_well_grounded_design_scores_high_and_passes():
    report, state = _solid_report(), _state()
    score, breakdown = score_design(report, state)
    ok, blockers = gate_design_buildable(report, state)
    assert score >= 90
    assert breakdown["grounding"] == 30
    assert ok is True and blockers == []


def test_hg1_zero_grounded_blocks():
    # NOTHING grounded → genuinely blind build → hard block (softened
    # 2026-06-22: only the all-ungrounded case blocks now).
    report = _solid_report()
    state = _state(read_files=())           # affected p1, nothing grounded
    ok, blockers = gate_design_buildable(report, state)
    assert ok is False
    assert any(b["kind"] == "project"
               and "no affected project was grounded" in b["tech"]
               for b in blockers)


def test_hg1_partial_grounding_does_NOT_block():
    # Multi-project: p1 + p2 affected, only p1 grounded → ungrounded p2 is a
    # WARNING (the score docks it), NOT a build block. This is the case that
    # trapped the real build (4 affected, 3 grounded). Must pass the gate.
    report = _solid_report(per_project_analysis=[
        ProjectInvolvement(project_id="p1", affects=True),
        ProjectInvolvement(project_id="p2", affects=True),
    ])
    state = _state(read_files=("p1/app/coach.py",))   # p1 grounded, p2 not
    ok, blockers = gate_design_buildable(report, state)
    assert ok is True
    assert not any(b["kind"] == "project" for b in blockers)


def test_hg4_complete_inventory_without_evidence_blocks():
    report = _solid_report(component_inventory=[
        ComponentInventoryItem(component="Persistence", status="complete",
                               evidence=[]),
    ])
    ok, blockers = gate_design_buildable(report, _state())
    assert ok is False
    assert any(b["kind"] == "component" and b["component"] == "Persistence"
               and "without grounded evidence" in b["tech"]
               for b in blockers)


def test_hg5_blocks_only_when_provider_is_grounded():
    # detected as a stack question...
    q = [DiscoveryQuestion(text="Which LLM provider should we use?")]

    # (a) NO grounded provider in the code → LEGITIMATE question → NOT blocked
    #     (the false-positive we fixed: workspace has no LLM integration yet).
    report_none = _solid_report(questions=q)
    assert code_answerable_questions(report_none)       # still detected
    ok, blockers = gate_design_buildable(report_none, _state())
    assert ok is True
    assert not any("code already answers" in b["tech"] for b in blockers)

    # (b) a grounded complete provider component exists → asking is redundant
    #     → BLOCK.
    report_grounded = _solid_report(questions=q, component_inventory=[
        ComponentInventoryItem(
            component="LLM provider config", status="complete",
            evidence=["p1/app/coach.py"]),
    ])
    ok2, blockers2 = gate_design_buildable(report_grounded, _state())
    assert ok2 is False
    assert any(b["kind"] == "question" and "code already answers" in b["tech"]
               for b in blockers2)


def test_open_product_question_does_not_block():
    # A genuine product decision — the user resolves it by typing 'build'.
    report = _solid_report(questions=[
        DiscoveryQuestion(text="Enable Coach AI per course or per lesson?"),
    ])
    assert code_answerable_questions(report) == []     # not a stack question
    ok, blockers = gate_design_buildable(report, _state())
    assert ok is True and blockers == []
    # ...but it still costs readiness points.
    score, _ = score_design(report, _state())
    assert score < 100


# Internal pipeline terms must NEVER reach the customer-facing copy — they live
# only in the `tech` field (logs/audit). This is the surface the customer reads.
_INTERNAL_JARGON = (
    "grounded evidence", "discovery", "inventory", "re-index", "reindex",
    "indexing", "component_inventory", "ungrounded", "spec_gen",
)


def test_ground_inventory_downgrades_unprovable_claims():
    # (B) discovery may not assert existence it can't prove.
    report = _solid_report(component_inventory=[
        ComponentInventoryItem(component="Ghost UI", status="complete",
                               evidence=[]),                       # no proof
        ComponentInventoryItem(component="Half thing", status="partial",
                               evidence=["p1/nope.py"]),           # ungrounded
        ComponentInventoryItem(component="Real thing", status="complete",
                               evidence=["p1/app/coach.py"]),      # grounded
    ])
    state = _state()  # grounds p1/app/coach.py
    downgraded = ground_inventory(report, state)
    by = {c.component: c.status for c in report.component_inventory}
    assert by["Ghost UI"] == "missing"
    assert by["Half thing"] == "missing"
    assert by["Real thing"] == "complete"          # proven → untouched
    assert set(downgraded) == {"Ghost UI", "Half thing"}
    # the unprovable claims are now build work → the gate no longer blocks.
    ok, _ = gate_design_buildable(report, state)
    assert ok is True


def test_existing_components_lists_only_proven():
    # (A) only proven 'complete' components surface as 'already there'.
    report = _solid_report(component_inventory=[
        ComponentInventoryItem(component="Ghost", status="complete",
                               evidence=[]),
        ComponentInventoryItem(component="Proven", status="complete",
                               evidence=["p1/app/coach.py"]),
    ])
    state = _state()
    ground_inventory(report, state)                # Ghost → missing
    assert existing_components(report, state) == [("Proven", "p1/app/coach.py")]


def test_partial_components_lists_only_proven():
    # proven 'partial' surfaces as 'partly built, I'll complete'; unprovable
    # partials were downgraded to missing and must NOT appear.
    report = _solid_report(component_inventory=[
        ComponentInventoryItem(component="Half ghost", status="partial",
                               evidence=[]),
        ComponentInventoryItem(component="Half real", status="partial",
                               evidence=["p1/app/coach.py"]),
    ])
    state = _state()
    ground_inventory(report, state)                # Half ghost → missing
    assert partial_components(report, state) == [("Half real", "p1/app/coach.py")]


def test_customer_blockers_hide_internal_jargon():
    report = _solid_report(component_inventory=[
        ComponentInventoryItem(component="Analytics dashboard",
                               status="complete", evidence=[]),
    ])
    ok, blockers = gate_design_buildable(report, _state())
    assert ok is False
    # the engineer string still carries the precise reason (for logs/audit)...
    assert any("without grounded evidence" in b["tech"] for b in blockers)

    for lang in ("en", "ar"):
        text = " ".join(render_blockers_customer(blockers, lang)
                        + [customer_next_step(lang)]).lower()
        # ...but the CUSTOMER copy names the part and stays jargon-free.
        assert "analytics dashboard" in text
        for word in _INTERNAL_JARGON:
            assert word not in text, f"jargon leaked to customer ({lang}): {word}"
