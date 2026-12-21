"""pr-ready-requires-gate follow-up (2026-11-16): every «ready / done» notice goes
through the same pr_ready_gate rule. CI turning green while the fix is unproven (the gate
still holds the draft) must never send «✅ CI passed — ready for review»; the reader gets
an honest «still a draft: <reason>» line in their language instead."""
from __future__ import annotations

import asyncio

import pytest

from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import result_card as rc
from v2.orchestration import success_gate as sg

PR = "https://github.com/Example-Academy/v1API/pull/389"
PR2 = "https://github.com/Example-Academy/newpanel/pull/78"
UNPROVEN = {"action": "unproven", "verdict": "inconclusive",
            "detail": "green->green: repro never reproduced the bug — fix unproven against the symptom"}


@pytest.fixture(autouse=True)
def _sq_why_draft_legacy(monkeypatch):
    """sq-why-draft 2026-11-24: these pin the behaviour before hold-info-only (default on now)."""


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.delenv("SQ_SUCCESS_GATE_CI_WAIT_S", raising=False)
    from v2.orchestration import gate_send_policy as _gsp
    monkeypatch.setattr(_gsp, "session_of_spec", lambda spec: {
        "id": "sess_x", "phone": "u1", "channel": "slack", "chat_id": "C1",
        "data": {"anchor": {"channel": "slack", "chat_id": "C1", "root": "1.1", "msg_id": "1.1"}}})

    async def _no_llm(text, lang):   # the language layer is not reachable in unit tests
        return ""
    from v2 import language_layer as _ll
    monkeypatch.setattr(_ll, "translate_from_english", _no_llm)


def _ci(state):
    return {"state": state, "failing": [], "pending": [], "passed": [], "pr_state": "open", "merged": False}


def _spec(lang="en", prs=(PR,), **an):
    rec = {"status": sg.AWAITING_CI, "prs": [{"url": u, "project_id": "p" + str(i)} for i, u in enumerate(prs)],
           "started_at": 0, "lang": lang, "phone": "u1", "channel": "slack", "chat_id": "C1",
           "verified_at": None}
    return {"id": "spec_x", "state": "completed_unverified", "tenant_id": "t",
            "analysis": {"success_gate": rec, **an}}


def _resolve(spec):
    out = {"sent": [], "patched": []}

    async def _fetch(url):
        return _ci("green")

    async def _send(ph, msg, ch, chat):
        out["sent"].append(msg)
    st = asyncio.run(sg.resolve_spec(spec, now=100, ci_fetch=_fetch, update_spec=lambda sid, **kw: None,
                                     send=_send, upsert=lambda *a, **k: None,
                                     patch_headers=lambda prs, ok: out["patched"].append(([p["url"] for p in prs], ok))))
    return st, out


def test_green_ci_proven_fix_still_says_done_unchanged():
    st, out = _resolve(_spec())
    assert st == sg.VERIFIED
    assert out["sent"][0].startswith("✅ Done — CI passed") and out["patched"] == [([PR], True)]


def test_mixed_prs_only_ready_ones_are_called_ready():
    an = _spec(prs=(PR, PR2))["analysis"]
    gate = {**an["success_gate"], "status": sg.VERIFIED, "positive": True}
    an["sg_blocker:needs_migration:p1"] = {"kind": "needs_migration", "ref": "p1"}
    holds = prg.held_prs(an, gate)
    assert [h["url"] for h in holds] == [PR, PR2]     # a spec-level blocker holds every PR
    an.pop("sg_blocker:needs_migration:p1")
    gate["prs"][1]["project_id"] = "p1"
    an["reproduce_verify"] = UNPROVEN
    text, ok = asyncio.run(prg.ready_notice(an, gate, gate["prs"], "✅ Done", lang="en"))
    assert ok == [] and text.startswith("⏳") and "v1API#389" in text and "newpanel#78" in text


def test_ready_notice_partial_lists_ready_prs():
    holds = [{"url": PR, "reasons": [{"kind": prg.FIX_UNPROVEN}]}]
    en = prg.notice_en(holds, [PR2])
    assert "v1API#389` stays a draft" in en and "✅ Ready for review:\n• " + PR2 in en
    ar = prg.notice_ar(holds, [PR2])
    assert "✅ جاهز للمراجعة:" in ar and PR2 in ar


def test_ready_notice_fails_closed(monkeypatch):
    monkeypatch.setattr(prg, "held_prs", lambda *a, **k: 1 / 0)
    assert asyncio.run(prg.ready_notice({}, {}, [{"url": PR}], "✅ Done", lang="en")) == ("", [])


# ── finalize: ✅ PR header only on PRs the rule lets go ───────────────────
def test_finalize_patches_ready_header_only_on_ready_prs(monkeypatch):
    patched = []
    monkeypatch.setattr(sg, "_patch_pr_headers", lambda prs, ok: patched.append([p["url"] for p in prs]))

    async def _apply(spec_id, v, lang="en"):
        return [{"url": PR, "ready": False}, {"url": PR2, "ready": True}]
    monkeypatch.setattr(prg, "apply_after_gate", _apply)
    monkeypatch.setattr(sg, "_migration_end_check", lambda *a, **k: None)
    monkeypatch.setattr(sg, "evaluate", lambda **k: {"status": sg.VERIFIED, "positive": True,
                                                     "prs": [{"url": PR}, {"url": PR2}], "failing": [],
                                                     "reasons": [], "blockers": []})
    import v2.followup_blocker as fb

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(fb, "on_finalized", _noop)

    async def _ci_fetch(url):
        return _ci("green")
    monkeypatch.setattr(sg, "fetch_ci", _ci_fetch)
    v = asyncio.run(sg.finalize_gate(spec_id="spec_x", ms_results=[{"pr_url": PR}, {"pr_url": PR2}],
                                     get_spec=lambda s: {"analysis": {}}, update_spec=lambda *a, **k: None))
    assert v["positive"] and patched == [[PR2]]


# ── the ONE result card: a positive gate with a held PR never says «Done — ready» ──
def test_result_card_positive_gate_with_held_pr_is_not_done_ready():
    gate = {"status": sg.VERIFIED, "positive": True, "prs": [{"url": PR}],
            "draft_holds": [{"url": PR, "ready": False, "reasons": [{"kind": prg.FIX_UNPROVEN}], "failed": None}]}
    assert rc.verdict(gate) == rc.REVIEW_FIRST
    card = rc.build("*✅ Done — your pull request is ready for review.*\n🔗 Review & merge: " + PR, gate=gate, lang="en")
    assert "Done — ready for review" not in card and "stays a draft" in card and "Draft pull request" in card
    ok = {**gate, "draft_holds": [{"url": PR, "ready": True, "reasons": []}]}
    assert rc.verdict(ok) == rc.MERGE_SAFE


# ── project progress «✅ CI passed — ready for you to review and merge» ────
def test_progress_ci_passed_with_hold_is_not_ready():
    from initiatives import progress as pg
    ev = {"kind": "ci_done", "ci": "passed", "url": PR, "repo": "v1API", "title": "t",
          "hold": "Pull request v1API#389 stays a draft because the fix is unproven."}
    en = pg.line(ev, "en")
    assert en.startswith("⏳ CI passed") and "ready for you to review" not in en and "stays a draft" in en
    ar = pg.line(ev, "ar")
    assert "مسودة" in ar and "جاهز تراجعه" not in ar
    assert pg.line({**ev, "hold": ""}, "en").startswith("✅ CI passed")   # nothing held: unchanged


def test_gate_hold_line_ci_passed_drops_stale_ci_reasons():
    from initiatives import progress as pg
    an = {"success_gate": {"status": sg.AWAITING_CI, "positive": False, "prs": [{"url": PR, "project_id": "p"}]}}
    ev = {"kind": "ci_done", "ci": "passed", "spec_id": "s", "url": PR}
    assert asyncio.run(pg.gate_hold_line(ev, "en", get_spec=lambda s: {"analysis": an})) == ""
    an["reproduce_verify"] = UNPROVEN
    out = asyncio.run(pg.gate_hold_line(ev, "en", get_spec=lambda s: {"analysis": an}))
    assert "fix is unproven" in out and "still running" not in out
