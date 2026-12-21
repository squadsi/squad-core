"""Repair-first spec-validation funnel (2026-06-18).

The permanent fix for the recurring class where a validator imperfection
(binary format, false decomposition, sibling-covered gap, under-declared
contract field) hard-failed the customer with a raw validator string.

repair_spec() is the single funnel: deterministic auto-repair → bounded LLM
re-pass with evidence → ONE clarifying question on exhaustion. A raw
validator error NEVER reaches the customer (there is no "fail" outcome —
only "ship" or "clarify").
"""
from __future__ import annotations

import pytest

from v2.validators import RepairOutcome, repair_spec
from v2.validators.repair import _question_from, is_enabled


def _disc(affected=None, inventory=None):
    return {
        "discovery_affected_project_ids": affected or [],
        "discovery_component_inventory": inventory or [],
    }


# ── activation (direct, no-shadow-during-core) ─────────────────────────

def test_always_enabled_direct(monkeypatch):
    assert is_enabled() is True
    assert is_enabled() is True


# ── clean spec → ship ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_clean_spec_ships():
    spec = {"todos": [{"title": "x", "edit_project_ids": ["p1"]}],
            "coverage": []}
    out = await repair_spec(spec_parsed=spec, discovery=_disc(affected=["p1"]),
                            llm_repass=None)
    assert out.action == "ship"
    assert out.attempts == 0
    assert out.residual == ()


# ── blocking + no LLM re-pass → clarify (never raw fail) ──────────────

@pytest.mark.asyncio
async def test_blocking_without_repass_clarifies():
    # gap with no coverage + no sibling evidence → genuinely uncovered
    spec = {"todos": [{"title": "x", "edit_project_ids": ["p1"]}], "coverage": []}
    disc = _disc(
        affected=["p1"],
        inventory=[{"component": "Login flow", "status": "missing",
                    "evidence": ["p1/api/Login.cs"]}],
    )
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None)
    assert out.action == "clarify"
    assert out.question and "Login" not in out.question or out.question  # plain prose
    assert out.residual  # the unresolved blocking violation is recorded
    # the invariant: never a raw validator code/string surfaced as the action
    assert out.action != "fail"


# ── LLM re-pass fixes it on attempt 2 → ship ─────────────────────────

@pytest.mark.asyncio
async def test_llm_repass_fixes_then_ships():
    bad = {"todos": [], "coverage": []}
    disc = _disc(
        affected=["p1"],
        inventory=[{"component": "Login flow", "status": "missing",
                    "evidence": ["p1/api/Login.cs"]}],
    )
    calls = {"n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        calls["n"] += 1
        # "fix" by returning a spec that covers the gap
        return {
            "todos": [{"title": "build login", "edit_project_ids": ["p1"]}],
            "coverage": [{"component": "Login flow",
                          "addressed_by_todo": "build login"}],
        }

    out = await repair_spec(spec_parsed=bad, discovery=disc,
                            llm_repass=_repass, max_attempts=3)
    assert out.action == "ship"
    assert out.attempts == 1
    assert calls["n"] == 1


# ── intent-coverage: a confident MISS triggers an internal re-do ─────

@pytest.mark.asyncio
async def test_intent_miss_triggers_redo_then_ships():
    # Structurally clean spec, but the intent judge says an ask is uncovered.
    spec = {"todos": [{"title": "add phone", "edit_project_ids": ["p1"]}],
            "coverage": []}
    disc = _disc(affected=["p1"])
    judged = {"n": 0}

    async def _judge(spec_parsed):
        judged["n"] += 1
        return ["add the country calling code"] if judged["n"] == 1 else []

    seen = {"synth": False, "n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        seen["n"] += 1
        seen["synth"] = any(getattr(v, "code", "") == "INTENT_MISSING" for v in blocking)
        return {"todos": [{"title": "add phone", "edit_project_ids": ["p1"]},
                          {"title": "add country code picker", "edit_project_ids": ["p1"]}],
                "coverage": []}

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=_repass, intent_judge=_judge, max_attempts=3)
    assert seen["n"] == 1                 # exactly one re-do, driven by the miss
    assert seen["synth"] is True          # the miss reached the re-pass as feedback
    assert out.action == "ship"


@pytest.mark.asyncio
async def test_no_intent_judge_leaves_behaviour_unchanged():
    spec = {"todos": [{"title": "x", "edit_project_ids": ["p1"]}], "coverage": []}
    out = await repair_spec(spec_parsed=spec, discovery=_disc(affected=["p1"]),
                            llm_repass=None)  # no intent_judge
    assert out.action == "ship" and out.attempts == 0


# ── LLM re-pass keeps failing → clarify after N, never raw fail ──────

@pytest.mark.asyncio
async def test_repass_exhaustion_clarifies():
    bad = {"todos": [], "coverage": []}
    disc = _disc(
        affected=["p1"],
        inventory=[{"component": "Login flow", "status": "missing",
                    "evidence": ["p1/api/Login.cs"]}],
    )

    async def _repass_useless(spec_parsed, blocking, discovery):
        return bad  # never improves

    out = await repair_spec(spec_parsed=bad, discovery=disc,
                            llm_repass=_repass_useless, max_attempts=2)
    assert out.action == "clarify"
    assert out.attempts == 2
    assert out.question


@pytest.mark.asyncio
async def test_repass_exception_does_not_crash_funnel():
    bad = {"todos": [], "coverage": []}
    disc = _disc(affected=["p1"],
                 inventory=[{"component": "X", "status": "missing",
                             "evidence": ["p1/X.cs"]}])

    async def _boom(spec_parsed, blocking, discovery):
        raise RuntimeError("model died")

    out = await repair_spec(spec_parsed=bad, discovery=disc,
                            llm_repass=_boom, max_attempts=3)
    # exception → break → clarify (NOT crash, NOT raw fail)
    assert out.action == "clarify"


# ══════════════════════════════════════════════════════════════════════
# DROP tier: detector → decider (2026-07-04 signup incident).
# A drop is a strict, silent, irreversible deletion driven by a weak
# heuristic (token overlap). The heuristic is a DETECTOR; before a todo is
# actually removed, the spec-author LLM (verify_drops) CONFIRMS it is truly
# redundant. These tests pin that split at the funnel level.
# ══════════════════════════════════════════════════════════════════════

def _dup_case():
    """A same-project, distinctive-token duplicate the validator flags as
    TODO_DUPLICATES_COMPLETE (idx 0), beside one genuine todo (idx 1)."""
    spec = {"todos": [
        {"title": "dup", "description": "Implement nationalid register validation",
         "edit_project_ids": ["p1"]},
        {"title": "real", "description": "Add a separate billing report page",
         "edit_project_ids": ["p1"]},
    ], "coverage": []}
    disc = _disc(
        affected=["p1"],
        inventory=[{"component": "nationalid register", "status": "complete",
                    "notes": "register controller already validates nationalid",
                    "evidence": ["p1/Controllers/AuthController.cs"]}],
    )
    return spec, disc


@pytest.mark.asyncio
async def test_drop_without_verify_trusts_heuristic():
    """Baseline / back-compat: with no verifier, the heuristic's drop
    actuates unchanged (the pre-split, 2026-07-03 behavior)."""
    spec, disc = _dup_case()
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None)
    assert out.action == "ship"
    assert len(out.spec_parsed["todos"]) == 1  # idx 0 dropped
    assert any(r.startswith("dropped_todos") for r in out.repairs_applied)


@pytest.mark.asyncio
async def test_verify_saves_wrongly_flagged_todo():
    """The signup fix, structurally: when the LLM says a flagged todo is
    NOT truly redundant, it is KEPT — the heuristic no longer has the final
    word on an irreversible deletion."""
    spec, disc = _dup_case()

    async def _verify_keep_all(spec_parsed, dropped, discovery):
        return set()  # model: none are truly redundant

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=None, verify_drops=_verify_keep_all)
    assert out.action == "ship"
    assert len(out.spec_parsed["todos"]) == 2  # nothing dropped
    assert any(r.startswith("drops_saved_by_verify") for r in out.repairs_applied)


@pytest.mark.asyncio
async def test_verify_confirms_real_duplicate_still_drops():
    """The complement: when the LLM CONFIRMS the flagged todo is redundant,
    it still drops — the split narrows false positives without disarming
    true ones (keeps 2026-07-03 fixed)."""
    spec, disc = _dup_case()

    async def _verify_confirm(spec_parsed, dropped, discovery):
        return {v.todo_idx for v in dropped}

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=None, verify_drops=_verify_confirm)
    assert out.action == "ship"
    assert len(out.spec_parsed["todos"]) == 1  # confirmed duplicate removed


@pytest.mark.asyncio
async def test_verify_exception_fails_safe_to_heuristic():
    """If the verifier raises, the funnel must not crash and must fall back
    to the heuristic verdict (fail-safe = pre-split behavior)."""
    spec, disc = _dup_case()

    async def _verify_boom(spec_parsed, dropped, discovery):
        raise RuntimeError("verifier model died")

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=None, verify_drops=_verify_boom)
    assert out.action == "ship"
    assert len(out.spec_parsed["todos"]) == 1  # heuristic drop still applied
    assert "drop_verify_failed_kept_heuristic" in out.repairs_applied


@pytest.mark.asyncio
async def test_verify_cannot_invent_drops_outside_candidates():
    """A verifier returning a bogus/out-of-range idx can only ever REDUCE
    the candidate set, never drop a todo the heuristic didn't flag."""
    spec, disc = _dup_case()

    async def _verify_rogue(spec_parsed, dropped, discovery):
        return {1, 99}  # idx 1 was never a candidate; 99 doesn't exist

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=None, verify_drops=_verify_rogue)
    # idx 0 was the only candidate; verifier didn't confirm it → it's saved.
    # idx 1 (genuine) is untouched. Net: nothing dropped.
    assert len(out.spec_parsed["todos"]) == 2


def test_parse_drop_verification_fail_safe():
    """Unit: unparseable verifier output → trust the heuristic (return the
    full candidate set), never silently keep everything on garbage."""
    from v2.validators.repair import parse_drop_verification
    cands = {0, 2}
    assert parse_drop_verification("not json at all", cands) == cands
    assert parse_drop_verification({"redundant_todo_idxs": [0]}, cands) == {0}
    assert parse_drop_verification('{"redundant_todo_idxs": [2, 5]}', cands) == {2}
    assert parse_drop_verification({"wrong_key": [0]}, cands) == cands


# ── question is plain, never a raw validator code ─────────────────────

def test_question_is_plain_prose():
    from v2.validators.spec_contract import Violation
    v = Violation(code="INVENTORY_GAPS_PARTIALLY_COVERED", severity="block",
                  message="Discovery flagged 2 inventory gaps but the spec "
                          "only addresses 1 of them.")
    q = _question_from([v])
    assert "INVENTORY_GAPS" not in q  # the CODE never leaks
    assert len(q) > 10


# ── evidence-rich repair feedback (Phase 3) ──────────────────────────

def test_repair_feedback_includes_evidence_and_fix():
    from v2.validators import build_repair_feedback
    from v2.validators.spec_contract import Violation
    v = Violation(
        code="INVENTORY_GAPS_PARTIALLY_COVERED", severity="block",
        message="...",
        details={"uncovered_components": ["Update nationalId when email exists"]},
    )
    disc = {"discovery_component_inventory": [
        {"component": "Update nationalId when email exists", "status": "partial",
         "notes": "handler updates the record when found by email",
         "evidence": ["acct/api/SignupController.cs"]},
    ]}
    fb = build_repair_feedback([v], disc)
    # the gap name + its discovery evidence file are in the feedback
    assert "Update nationalId when email exists" in fb
    assert "SignupController.cs" in fb
    # tells the model the legal fix (new todo OR coverage[] mapping)
    assert "coverage[]" in fb and "addressed_by_todo" in fb
    # the validator CODE never leaks into the feedback
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in fb


def test_repair_feedback_handles_missing_evidence():
    from v2.validators import build_repair_feedback
    from v2.validators.spec_contract import Violation
    v = Violation(code="X", severity="block", message="m",
                  details={"uncovered_components": ["Ghost"]})
    fb = build_repair_feedback([v], {"discovery_component_inventory": []})
    assert "Ghost" in fb  # still names the gap even with no evidence on file


# ── contract enrichment: thin consumer-facing response → early re-do ──

def _thin_http(cid="bundle_select", resp=None):
    c = {"id": cid, "type": "http_api",
         "endpoint": {"method": "POST", "path": "/api/bundle/select"},
         "producer": {"project_id": "api", "todo_idx": 0},
         "consumers": [{"project_id": "web", "todo_idx": 1}]}
    if resp is not None:
        c["response_body"] = resp
    return c


def _two_proj_spec(contract):
    return {"todos": [{"title": "backend", "edit_project_ids": ["api"]},
                      {"title": "frontend", "edit_project_ids": ["web"]}],
            "coverage": [], "contracts": [contract]}


@pytest.mark.asyncio
async def test_thin_contract_triggers_enrichment_redo():
    spec = _two_proj_spec(_thin_http())            # no typed response → drift hazard
    disc = _disc(affected=["api", "web"])
    seen = {"synth": False, "n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        seen["n"] += 1
        seen["synth"] = any(getattr(v, "code", "") == "CONTRACT_THIN" for v in blocking)
        # enrich: pin a concrete response shape → the hazard clears
        enriched = _thin_http(resp={"type": "object",
                                    "properties": {"orderId": {"type": "number"}}})
        return {"todos": spec_parsed["todos"], "coverage": [], "contracts": [enriched]}

    out = await repair_spec(spec_parsed=spec, discovery=disc,
                            llm_repass=_repass, max_attempts=3)
    assert seen["synth"] is True       # the thin contract reached the re-pass as feedback
    assert seen["n"] == 1              # one enrichment pass, then typed → stops
    assert out.action == "ship"


@pytest.mark.asyncio
async def test_thin_contract_enrichment_is_bounded_then_ships():
    # Model can't type it (genuinely-unknown shape): bounded, then SHIP —
    # never reject the customer (I1); the finalize-time treaty/net backstops.
    # `_thin_http` is CROSS-PROJECT (producer api, consumer web) so STEP A
    # (2026-07-08 enforce-repair) gives it the FIRMER pin budget of 3, not 2 —
    # a cross-repo endpoint has nothing but the treaty to hold both sides
    # together, so it's worth one more pin attempt. Still bounded + ship-loose.
    spec = _two_proj_spec(_thin_http())
    calls = {"n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        calls["n"] += 1
        return spec_parsed             # never enriches → stays thin

    out = await repair_spec(spec_parsed=spec, discovery=_disc(affected=["api", "web"]),
                            llm_repass=_repass, max_attempts=5)
    assert calls["n"] == 3             # min(cap, 3) for cross-project, NOT 5 — cost-bounded
    assert out.action == "ship"


@pytest.mark.asyncio
async def test_same_project_thin_contract_keeps_the_cap_of_2():
    # STEP A only raises the budget for CROSS-PROJECT endpoints. A same-repo
    # untyped consumer contract keeps the original min(cap, 2) — no cost creep.
    same_repo = _thin_http()
    same_repo["consumers"][0]["project_id"] = "api"   # same project as producer
    spec = {"todos": [{"title": "backend", "edit_project_ids": ["api"]}],
            "coverage": [], "contracts": [same_repo]}
    calls = {"n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        calls["n"] += 1
        return spec_parsed             # never enriches → stays thin

    out = await repair_spec(spec_parsed=spec, discovery=_disc(affected=["api"]),
                            llm_repass=_repass, max_attempts=5)
    assert calls["n"] == 2             # min(cap, 2) — same-project cap unchanged
    assert out.action == "ship"


@pytest.mark.asyncio
async def test_typed_contract_needs_no_enrichment():
    typed = _thin_http(resp={"type": "object", "properties": {"id": {"type": "string"}}})
    spec = _two_proj_spec(typed)
    calls = {"n": 0}

    async def _repass(spec_parsed, blocking, discovery):
        calls["n"] += 1
        return spec_parsed

    out = await repair_spec(spec_parsed=spec, discovery=_disc(affected=["api", "web"]),
                            llm_repass=_repass, max_attempts=3)
    assert calls["n"] == 0             # typed response → no enrichment pass at all
    assert out.action == "ship"
