"""intent-fix F4 (2026-11-04): no "done" without evidence — v2/done_honesty.py.

Root cause report C2/C4: a goal whose real run said not_run (Jev 'no') got the
«اكبس ✅ خلص» recommendation and confirm_done accepted it; a success gate said
verified_done on a green→green («unproven») reproduce step. Synthetic fixtures only.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from chat import actions, cards
from initiatives import gates, goal_run, store
from v2 import done_honesty as dh
from v2.orchestration import success_gate as sg

AC = ["The wizard shows three ordered steps", "Next opens step two", "Saving keeps the order",
      "Deleting a step relinks its neighbours", "The preview matches the editor",
      "A sixth criterion that must not appear"]
NOT_RUN = {"verdict": "not_run", "reason": "could not tell which back the front calls"}
PASSED = {"verdict": "passed", "front": "acme/web", "back": "acme/api", "criteria": [], "checks": []}


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before hold-info-only (default on now)."""


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setenv("SQ_GOAL_RUN", "on")


def _m():
    return {"id": 52, "epic_id": 29, "n": 1, "outcome": "Step builder works",
            "acceptance": list(AC), "specs": [{"title": "Build wizard", "status": "merged"}]}


def _card(run, jev, lang="ar"):
    en, ar = gates.done_card({"id": "ini_x", "name": "Shop"}, _m(), run_on=True, run=run, hy={},
                             skipped=[], jev=jev)
    return ar if lang == "ar" else en


# ── unchecked() ─────────────────────────────────────────────────────────────
def test_unchecked_reasons():
    assert dh.unchecked(None) == "no_run"
    assert dh.unchecked({"verdict": "not_run"}) == "not_run"
    assert dh.unchecked({"verdict": "not_verified"}) == "not_verified"
    assert dh.unchecked(PASSED, "no") == "jev_no"
    assert dh.unchecked(PASSED, {"verdict": "no"}) == "jev_no"
    assert dh.unchecked(PASSED, "yes") == ""
    assert dh.unchecked({"verdict": "failed"}, "no") == ""      # legacy failed block owns it


# ── the card ────────────────────────────────────────────────────────────────
def test_card_not_run_says_not_checked_and_never_recommends_done():
    ar = _card(NOT_RUN, "no", "ar")
    en = _card(NOT_RUN, "no", "en")
    assert "ما انفحص" in ar and "Not checked" in en
    assert "اكبس ✅ خلص" not in ar and "press ✅ Done" not in en
    assert "جرّبته بنفسي وزابط" in ar and "I tested it myself" in en
    boxes = [ln for ln in ar.split("\n") if "☐" in ln]
    assert len(boxes) == 5 and not any("sixth" in b for b in boxes)
    assert "The wizard shows three ordered steps" in ar


def test_card_checklist_from_run_criteria_when_goal_has_no_ac():
    m = {**_m(), "acceptance": []}
    run = {**NOT_RUN, "criteria": [{"criterion": "Cart total updates", "verdict": "not_run"}]}
    en, _ar = gates.done_card({"id": "i", "name": "Shop"}, m, run_on=True, run=run, hy={},
                              skipped=[], jev=None)
    assert "☐ Cart total updates" in en


@pytest.mark.parametrize("run,jev", [(None, None), ({"verdict": "not_verified"}, "unverified"),
                                     (PASSED, "no")])
def test_card_other_unchecked_cases(run, jev):
    assert "ما انفحص" in _card(run, jev)


def test_card_passed_keeps_legacy_recommendation():
    ar = _card(PASSED, "yes")
    assert "اكبس ✅ خلص" in ar and "ما انفحص" not in ar


def test_card_failed_keeps_legacy_fix_first():
    ar = _card({"verdict": "failed", "front": "a", "back": "b", "criteria": [], "checks": []}, "no")
    assert "صلّح اللي ما اشتغل" in ar and "ما انفحص" not in ar


# ── buttons / callbacks ────────────────────────────────────────────────────
def _keys(card):
    return [b.key for b in card.actions]


def test_card_buttons_swap_done_for_owner_attested():
    c = cards.build("milestone_done", _card(NOT_RUN, "no"), iid="ini_x", did=7, lang="ar")
    assert _keys(c)[0] == "attest" and "approve" not in _keys(c) and "change" in _keys(c)
    assert c.actions[0].label == "🧪 جرّبته بنفسي وزابط"
    ok = cards.build("milestone_done", _card(PASSED, "yes"), iid="ini_x", did=7, lang="en")
    assert "approve" in _keys(ok) and "attest" not in _keys(ok)


def test_attest_click_maps_to_approve_attested():
    assert actions.command_for("milestone_done", "attest", "ini_x", 7) == ("approve",
                                                                         "ini_x attested")
    assert actions.command_for("milestone_done", "approve", "ini_x", 7) == ("approve", "ini_x")
    assert dh.is_attest("ini_x attested") and not dh.is_attest("ini_x") \
        and not dh.is_attest("attested")


def test_attest_effect_and_outcome_lines_localized():
    assert "جرّبه صاحب المشروع" in cards.outcome_line("milestone_done", "attest", "Alex",
                                                      "telegram", "10:00", "ar")


# ── confirm_done ───────────────────────────────────────────────────────────
def _confirm_env(monkeypatch, run, jev):
    from initiatives import plan_store
    activated = []

    class _DB:
        @contextlib.contextmanager
        def get_cursor(self):
            yield object()
    monkeypatch.setattr(plan_store, "_db", lambda: _DB())
    monkeypatch.setattr(plan_store, "_lock_decision", lambda *a: {
        "id": 398, "feature_id": 29, "milestone_id": 52, "jev_verdict": jev, "body_json": {}})
    monkeypatch.setattr(plan_store, "_activate", lambda *a: activated.append(a))
    monkeypatch.setattr(plan_store, "set_phase", lambda *a, **k: None)
    monkeypatch.setattr(goal_run, "latest", lambda m: run)
    return activated


@pytest.mark.parametrize("run,jev", [(NOT_RUN, "no"), ({"verdict": "not_verified"}, None),
                                     (None, None), (PASSED, "no")])
def test_confirm_done_blocks_unchecked(monkeypatch, run, jev):
    activated = _confirm_env(monkeypatch, run, jev)
    with pytest.raises(store.StoreError) as e:
        gates.confirm_done("t", "ini_x", 398, "u")
    assert "attested" in str(e.value) and not activated


def test_confirm_done_owner_attested_records_it(monkeypatch):
    activated = _confirm_env(monkeypatch, NOT_RUN, "no")
    assert gates.confirm_done("t", "ini_x", 398, "u", attested=True) == {"milestone_id": 52}
    outcome = activated[0][3]
    assert outcome.startswith("confirmed done by A") and "owner_attested" in outcome
    assert "not_run" in outcome and "jev: no" in outcome


def test_confirm_done_passed_is_legacy(monkeypatch):
    activated = _confirm_env(monkeypatch, PASSED, "yes")
    gates.confirm_done("t", "ini_x", 398, "u")
    assert activated[0][3] == "confirmed done by A"


def test_confirm_done_failed_still_blocked_even_attested(monkeypatch):
    activated = _confirm_env(monkeypatch, {"verdict": "failed"}, "no")
    with pytest.raises(store.StoreError):
        gates.confirm_done("t", "ini_x", 398, "u", attested=True)
    assert not activated


def test_approve_passes_attested_to_confirm(monkeypatch):
    from initiatives import execution, plan_store
    seen = {}
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: {"id": 398, "decision_type":
                                                              "milestone_done"})
    monkeypatch.setattr(gates, "confirm_done", lambda *a, **k: seen.update(k))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: None)
    monkeypatch.setattr(plan_store, "tree", lambda *a: [])
    asyncio.run(gates.approve("t", {"id": "ini_x"}, {"id": "u"}, "ar", attested=True))
    assert seen == {"attested": True}
    asyncio.run(gates.approve("t", {"id": "ini_x"}, {"id": "u"}, "ar"))
    assert seen == {"attested": False}


# ── replay entrypoint ─────────────────────────────────────────────────────
def _decision(verdict):
    return {"id": 398, "initiative_id": "ini_x", "milestone_id": 52, "jev_verdict": "no",
            "title": "Goal 1 done? Step builder works",
            "body": '{"merged": ["Build wizard"], "skipped": [], "goal_run": {"verdict": "%s", '
                    '"reason": "no front call matched", "criteria": [{"criterion": "Next opens '
                    'step two", "verdict": "not_run"}], "checks": []}}' % verdict}


def test_replay_goal_card_from_stored_rows():
    text, rec, ok = dh.replay_goal_card(_decision("not_run"), None, None)
    assert "ما انفحص" in text and rec is False and ok is False
    info = dh.replay_goal_card_info(_decision("not_run"), None, None)
    assert info["confirm_allowed_if_attested"] is True and info["buttons"][0] == "attest"
    event = {"epic_id": 29, "data_json": '{"milestone": 52, "verdict": "passed", "criteria": [], '
                                         '"checks": []}'}
    text2, rec2, ok2 = dh.replay_goal_card(_decision("not_run"), event, "yes")
    assert rec2 is True and ok2 is True and "ما انفحص" not in text2


# ── success gate: unproven repro never verified_done ──────────────────────
PR = "https://github.com/acme/api/pull/7"


def _ci(state="green", merged=True):
    return {"state": state, "failing": [], "pending": [], "passed": ["build"],
            "pr_state": "closed" if merged else "open", "merged": merged}


def _resolve(spec):
    out = {"updates": [], "sent": []}

    async def _fetch(url):
        return _ci()

    async def _send(ph, msg, ch, chat):
        out["sent"].append(msg)
    st = asyncio.run(sg.resolve_spec(spec, now=100, ci_fetch=_fetch,
                                     update_spec=lambda sid, **kw: out["updates"].append(kw),
                                     send=_send, upsert=lambda *a, **k: None,
                                     patch_headers=lambda prs, ok: None))
    return st, out


def _spec(action, status=sg.VERIFIED, state="completed_unverified"):
    an = {"success_gate": {"status": status, "prs": [{"url": PR, "project_id": "p"}],
                           "started_at": 0, "lang": "en", "phone": "u", "channel": "slack",
                           "chat_id": "C", "verified_at": 0, "held_state": "completed"}}
    if action:
        an["reproduce_verify"] = {"action": action}
    return {"id": "spec_s", "state": state, "tenant_id": "t", "analysis": an}


def test_sg_verified_repro_or_no_receipt_unchanged():
    assert _resolve(_spec("verified"))[0] == sg.VERIFIED_DONE
    assert _resolve(_spec(None))[0] == sg.VERIFIED_DONE
