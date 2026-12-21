"""tests for v2/orchestration/pr_ready_gate.py — pr-ready-requires-gate (gatehold 2026-11-16, fix #2).

Gate records are the REAL ones of the forensic cases (out/forensic-squad-vs-manual-templates-2026-11-15.md):
S-EHFWMT (v1#96), S-HBY1XD (v1#123 + app#108), S-FJJ43S (v1#117), plus a passing Example gate."""
from __future__ import annotations

import asyncio

import pytest

from v2.orchestration import pr_ready_gate as prg
from v2.orchestration import result_card as rc


@pytest.fixture(autouse=True)
def _legacy_hold_wording(monkeypatch):
    """Pins the hold wording before pr-hold-no-chores (2026-11-22; the new wording: test_pr_quality_2026_11_22)."""


V96 = "https://github.com/Acme/acmev1/pull/96"
V123 = "https://github.com/Acme/acmev1/pull/123"
A108 = "https://github.com/Acme/acmeapp/pull/108"
V117 = "https://github.com/Acme/acmev1/pull/117"
P445 = "https://github.com/Example-Academy/v1API/pull/445"


def _gate(status, prs, positive=False, reasons=()):
    return {"status": status, "positive": positive, "failing": [], "reasons": list(reasons),
            "prs": [{"url": u, "project_id": p, "ci": "none", "sandbox": "toggle_off"} for u, p in prs]}


AN_A = {  # S-EHFWMT spec_ede726955cc84dfb
    "success_gate": _gate("blocked", [(V96, "proj_60bcd6ca3d9f")], reasons=["blocker:repair_failed"]),
    "sg_build:proj_60bcd6ca3d9f": {"verdict": "toggle_off"},
    "sg_blocker:repair_failed:todo_f3f88e1c0b3e4065": {"ref": "todo_f3f88e1c0b3e4065", "kind": "repair_failed",
                                                       "detail": "repair pass failed; the prior attempt was kept"},
}
AN_C = {  # S-HBY1XD spec_3a82bfff7e7a4daa
    "success_gate": _gate("blocked", [(A108, "proj_9bc6d575eefd"), (V123, "proj_60bcd6ca3d9f")],
                          reasons=["blocker:repair_failed", "blocker:repair_failed"]),
    "reproduce_verify": {"action": "unproven", "verdict": "inconclusive", "old_passed": True, "new_passed": True,
                         "detail": "green->green: repro never reproduced the bug — fix unproven against the symptom"},
    "sg_blocker:repair_failed:todo_910f0721f2a144e6": {
        "ref": "todo_910f0721f2a144e6", "kind": "repair_failed", "detail": "repair pass failed; the prior attempt was kept",
        "repair": {"kind": "stopped", "detail": "❌ Execution blocked: execution produced 0 file changes",
                   "rounds": 5, "max_rounds": 40}},
    "sg_build:proj_60bcd6ca3d9f": {"verdict": "toggle_off"},
}
AN_B = {  # S-FJJ43S spec_b4cec3f398fa4f66
    "success_gate": _gate("unverified_no_ci", [(V117, "proj_60bcd6ca3d9f")], reasons=["no_build_evidence"]),
    "sg_build:proj_60bcd6ca3d9f": {"verdict": "toggle_off"},
}
AN_PASS = {  # Example S-705S4M: verified_done
    "success_gate": {**_gate("verified_done", [(P445, "proj_27940e9afbc2")], positive=True)},
}


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    pass


@pytest.mark.parametrize("an,url,kind", [(AN_A, V96, "repair_failed"), (AN_C, V123, "repair_failed"),
                                         (AN_C, A108, "fix_unproven"), (AN_B, V117, "unverified")])
def test_forensic_cases_keep_draft(an, url, kind):
    d = prg.decide(an, pr_url=url)
    assert d["ready"] is False
    assert kind in {r["kind"] for r in d["reasons"]}


def test_passing_gate_flips_ready():
    assert prg.decide(AN_PASS, pr_url=P445) == {"ready": True, "reasons": []}


def test_jev_false_completion_and_ci_red_and_awaiting_hold():
    an = {"success_gate": _gate("blocked", [(V96, "p")]),
          "sg_blocker:jev_false_completion:todo0": {"kind": "jev_false_completion", "ref": "todo0"}}
    assert {r["kind"] for r in prg.reasons(an, pr_url=V96)} == {"jev_false_completion"}
    red = {"success_gate": {**_gate("ci_red", [(V96, "p")]), "failing": [{"url": V96, "checks": ["build"]}]}}
    assert prg.reasons(red, pr_url=V96) == [{"kind": "ci_red", "checks": ["build"]}]
    assert prg.reasons({"success_gate": _gate("awaiting_ci", [(V96, "p")])}, pr_url=V96)[0]["kind"] == "awaiting_ci"


def test_before_gate_only_a_green_build_allows_ready():
    assert prg.decide({"sg_build:p1": {"verdict": "green"}}, project_id="p1")["ready"] is True
    assert prg.decide({"sg_build:p1": {"verdict": "toggle_off"}}, project_id="p1")["reasons"][0]["kind"] == "checks_pending"
    assert prg.decide({}, project_id="p1")["ready"] is False
    jev = {"sg_build:p1": {"verdict": "green"}, "sg_blocker:jev_false_completion:t": {"kind": "jev_false_completion"}}
    assert prg.decide(jev, project_id="p1")["ready"] is False


def test_positive_gate_with_unproven_repro_holds():
    an = {**AN_PASS, "reproduce_verify": {"action": "unproven", "detail": "green->green … fix unproven"}}
    assert prg.decide(an, pr_url=P445)["reasons"][0]["kind"] == "fix_unproven"


def test_body_section_insert_replace_remove():
    body = "> **⚠️ Draft — build not verified yet** · opened by SquadCode\n\n## What changed\nx"
    sec = prg.body_section(V96, prg.reasons(AN_A, pr_url=V96))
    b1 = prg.with_section(body, sec)
    assert b1.startswith("> **⚠️ Draft") and prg.SECTION_START in b1 and "## What changed" in b1
    b2 = prg.with_section(b1, sec)
    assert b2.count(prg.SECTION_START) == 1
    assert prg.SECTION_START not in prg.with_section(b2, "")


def test_failed_from_rows_skips_other_projects_and_clean_output():
    rows = [{"decision": {"tool": "bash", "project_id": "other", "args": {"command": "npm test"}},
             "response_raw": "1 failed"},
            {"decision": {"tool": "bash", "project_id": "p", "args": {"command": "ls"}}, "response_raw": "a b"},
            {"decision": {"tool": "read_file", "project_id": "p"}, "response_raw": "error"}]
    assert prg.failed_from_rows(rows, "p") is None


class _Http:
    def __init__(self, pr):
        self.pr, self.patched = pr, []

    def get(self, url, headers=None, timeout=None):
        pr = self.pr

        class R:
            def json(self):
                return pr
        return R()

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patched.append(json)


def test_apply_one_ready_flips_and_held_writes_section():
    flips = []
    h = _Http({"draft": True, "node_id": "N1", "body": "> **x** · opened by SquadCode\nbody", "state": "open"})
    res = prg.apply_one(P445, {"ready": True}, hdr={"a": "b"}, http=h, mark_ready=lambda n, hd: flips.append(n))
    assert res["flipped"] is True and flips == ["N1"] and not h.patched
    h2 = _Http({"draft": True, "node_id": "N2", "body": "> **x** · opened by SquadCode\nbody", "state": "open"})
    sec = prg.body_section(V96, prg.reasons(AN_A, pr_url=V96))
    res2 = prg.apply_one(V96, {"ready": False}, section=sec, hdr={"a": "b"}, http=h2,
                         mark_ready=lambda n, hd: flips.append(n))
    assert res2["flipped"] is False and flips == ["N1"]
    assert prg.SECTION_START in h2.patched[0]["body"]
    h3 = _Http({"draft": False, "merged": True, "state": "closed", "node_id": "N3", "body": ""})
    assert prg.apply_one(V96, {"ready": False}, section=sec, hdr={"a": "b"}, http=h3)["patched"] is False


def test_apply_after_gate_passing_gate_flips():
    calls = []
    v = {**AN_PASS["success_gate"]}
    holds = asyncio.run(prg.apply_after_gate("s", v, get_spec=lambda s: {"analysis": {}},
                                             apply=lambda u, d, section="": calls.append(d["ready"]) or {}))
    assert calls == [True] and holds[0]["ready"] is True


def test_may_flip_at_open():
    assert prg.may_flip_at_open({"data": {"spec_id": "s"}}, "proj_60bcd6ca3d9f",
                                get_spec=lambda s: {"analysis": {"sg_build:proj_60bcd6ca3d9f": {"verdict": "green"}}})
    assert not prg.may_flip_at_open("s", "proj_60bcd6ca3d9f", get_spec=lambda s: {"analysis": AN_A})
    assert not prg.may_flip_at_open("s", "p", get_spec=lambda s: 1 / 0)          # fails closed


def test_result_card_names_each_held_pr_and_no_ready_wording():
    gate = {**AN_C["success_gate"], "blockers": [{"kind": "repair_failed"}]}
    gate["draft_holds"] = [{"url": V123, "ready": False, "reasons": prg.reasons(AN_C, pr_url=V123), "failed": None},
                           {"url": A108, "ready": False, "reasons": prg.reasons(AN_C, pr_url=A108), "failed": None}]
    summary = "*⚠️ Applied — but not yet verified.*\n🔗 Review & merge: " + V123 + "\n🔗 Review & merge: " + A108
    card = rc.build(summary, gate=gate, lang="en")
    assert "acmev1#123 stays a draft" in card and "acmeapp#108 stays a draft" in card
    assert "Review & merge" not in card and "Draft pull request" in card
    assert "ready for review" not in card.lower().replace("ready for review by itself", "")
    ar = rc.build(summary, gate=gate, lang="ar")
    from v2 import card_sentences as cs
    assert cs.SLOT_START in ar                       # English source → rendered once by the language layer


def test_project_card_body_says_draft_with_reason():
    from initiatives import progress as pg
    ev = {"url": V96, "repo": "acmev1", "title": "t", "ci": "passed", "hold": "acmev1#96 stays a draft because x."}
    base, _ = pg.pr_card_body(ev, "en")
    assert "PR ready for review" not in base and "draft" in base and "stays a draft" in base
    ev2 = {**ev, "hold": ""}
    assert "PR ready for review" in pg.pr_card_body(ev2, "en")[0]          # passing: unchanged


def test_gate_hold_line_translates(monkeypatch):
    from initiatives import progress as pg

    async def tr(t, lang):
        return "[" + lang + "] " + t
    ev = {"spec_id": "s", "url": V96}
    out = asyncio.run(pg.gate_hold_line(ev, "tr", get_spec=lambda s: {"analysis": AN_A}, translate=tr))
    assert out.startswith("[tr] Pull request `acmev1#96` stays a draft")
    assert asyncio.run(pg.gate_hold_line({"spec_id": "s", "url": P445}, "en",
                                         get_spec=lambda s: {"analysis": AN_PASS})) == ""
