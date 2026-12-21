"""tests for prior-attempts-exact-state (gatehold 2026-11-16, fix #6b).

Forensic case (d): S-FJJ43S's PRIOR_ATTEMPTS block (prompt_capture 3617148) said
«acmev1#97 (merged)» (GitHub: closed, merged=false) and «(+?/-?)», and the
Low Ticket fix d06d1b9a on closed v1#100 (cancelled S-X9K2K1) never appeared."""
from __future__ import annotations

import asyncio

import pytest

from v2 import prior_attempts as pa

R = "Acme/acmev1"
META = {
    96: {"state": "closed", "merged": True, "draft": False, "additions": 404, "deletions": 10},
    97: {"state": "closed", "merged": False, "draft": False, "additions": 424, "deletions": 10},
    100: {"state": "closed", "merged": False, "draft": False, "additions": 72, "deletions": 5},
    123: {"state": "open", "merged": False, "draft": True, "additions": 2, "deletions": 1},
}
C96 = ["cb17210f", "862efef0", "23a3face", "2367f939", "06ebbfdf", "1467169d", "949006a3", "2d9a69b5", "7fa0ea83"]
COMMITS = {
    96: [(s, "fix(squadcode-ai): …") for s in C96],
    97: [(s, "fix(squadcode-ai): …") for s in C96] + [("ed0cc234", "fix(squadcode-ai): Add Lead Magnet funnel template to built-in templates")],
    100: [("fbe6a6b3", "fix(squadcode-ai): Extend funnel types and add SmartQualification/HighTicket rules"),
          ("d06d1b9a", "fix(squadcode-ai): Fix Low Ticket Ascension template flow with Checkout and ThankYou")],
}
FILES = {
    "d06d1b9a": [{"filename": "ACA.API/Features/FunnelsFeatures/Helpers/BuiltInFunnelTemplates.cs", "additions": 6,
                  "deletions": 4, "patch": "@@ -1 +1 @@\n-old\n+new FunnelTemplateStep(\"Checkout\")\n+new FunnelTemplateStep(\"ThankYou\")"}],
    "fbe6a6b3": [{"filename": "ACA.Data/Models/ACA_DEF_Funnels.cs", "additions": 4, "deletions": 1, "patch": "+SmartQualification = 7,"}],
    "ed0cc234": [{"filename": "ACA.API/Features/FunnelsFeatures/Helpers/BuiltInFunnelTemplates.cs", "additions": 20,
                  "deletions": 0, "patch": "+LeadMagnet"}],
}


async def fake_gh(tenant_id, repo, path, params=None):
    parts = path.strip("/").split("/")
    if parts[0] == "pulls" and len(parts) == 2:
        return META.get(int(parts[1]))
    if parts[0] == "pulls" and parts[2] == "commits":
        return [{"sha": s + "0" * 32, "commit": {"message": m + "\n\nbody"}} for s, m in COMMITS.get(int(parts[1]), [])]
    if parts[0] == "commits":
        return {"files": FILES.get(parts[1][:8], [])}
    return None


def _pr(n):
    return pa.PR(url=f"https://github.com/{R}/pull/{n}", repo=R, number=n, project_id="proj_60bcd6ca3d9f",
                 files=[{"f": "ACA.API/Controllers/FunnelsController.cs"}])


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


def _series():
    a = {"id": "spec_ede726955cc84dfb", "ref_code": "S-EHFWMT", "state": "completed_unverified",
         "created_at": "2026-11-04 05:36", "merged_at": "2026-11-04 07:21", "user_message": "replace templates",
         "analysis": {"sg_blocker:repair_failed:todo_f3f88e1c0b3e4065": {"kind": "repair_failed"}},
         "_prs": [_pr(96), _pr(97)]}
    d = {"id": "spec_f829d389df664654", "ref_code": "S-X9K2K1", "state": "cancelled",
         "created_at": "2026-11-04 08:38", "merged_at": None, "user_message": "Funnel Playbook", "analysis": {},
         "_prs": [_pr(100)]}
    return [a, d]


def test_pr_state_mapping():
    assert pa.pr_state(META[96]) == "merged"
    assert pa.pr_state(META[97]) == "closed_unmerged"
    assert pa.pr_state(META[123]) == "draft"
    assert pa.pr_state({"state": "open"}) == "open"
    assert pa.pr_state(None) == "" and pa.pr_state({}) == ""


def test_exact_state_and_carry_forward_case_d():
    series = _series()
    for p in series:
        asyncio.run(pa.apply_exact_state(p["_prs"], tenant_id="t", gh=fake_gh))
    asyncio.run(pa.carry_unmerged(series, tenant_id="t", gh=fake_gh))
    p96, p97 = series[0]["_prs"]
    p100 = series[1]["_prs"][0]
    assert (p96.state, p96.merged) == ("merged", True)
    assert (p97.state, p97.merged) == ("closed_unmerged", False)
    assert [c["sha"] for c in p97.unmerged] == ["ed0cc234"]                 # #96's 9 commits are on main
    assert [c["sha"] for c in p100.unmerged] == ["fbe6a6b3", "d06d1b9a"]
    assert "Checkout" in p100.diff and any(f["f"].endswith("BuiltInFunnelTemplates.cs") for f in p100.unmerged_files)
    r = pa.decide("needs step that suggests the right funnel", series)
    block = pa.render_prompt_block(r)
    assert "acmev1#97 (closed, NOT merged, +424/-10)" in block
    assert "acmev1#96 (merged, +404/-10)" in block
    assert "#97 (merged)" not in block and "+?/-?" not in block
    assert "UNMERGED WORK AVAILABLE" in block and "d06d1b9a" in block and "S-X9K2K1" in block
    assert "ed0cc234" in block
    ex = " ".join(pa.executor_block({"discovery_prior_attempts": {**pa.compact(r, card="", block=block)}}))
    assert "closed, NOT merged" in ex


def test_unmerged_section_survives_the_char_cap():
    series = _series()
    for p in series:
        asyncio.run(pa.apply_exact_state(p["_prs"], tenant_id="t", gh=fake_gh))
    asyncio.run(pa.carry_unmerged(series, tenant_id="t", gh=fake_gh))
    series[0]["user_message"] = "x" * 5000
    series[0]["analysis"]["intent"] = "y" * 300
    r = pa.decide("same", series)
    block = pa.render_prompt_block(r, max_chars=1800)
    assert "d06d1b9a" in block and "ed0cc234" in block
    assert len(block) <= 1800 + len(pa.unmerged_section(r)) + 1500
    pb = pa.planner_block({"discovery_prior_attempts": {"counted": 1, "prompt_block": "x" * 6000 + "\n"
                                                        + pa.unmerged_section(r)}})
    assert "d06d1b9a" in pb and len(pb) < 4000 + 2400


def test_arabic_card_labels():
    assert pa._pr_label({"repo": R, "number": 97, "state": "closed_unmerged"}) == "acmev1#97 مسكّر بدون دمج"
    assert pa._pr_label({"repo": R, "number": 96, "merged": True}) == "acmev1#96 مدموج"


def test_github_down_keeps_prior_attempts_working():
    async def dead(*a, **k):
        raise RuntimeError("down")
    prs = [_pr(97)]
    assert asyncio.run(pa.apply_exact_state(prs, tenant_id="t", gh=dead)) == 1
    assert prs[0].state == "" and prs[0].merged is None
    series = _series()
    series[0]["_prs"][1].state = "closed_unmerged"
    assert asyncio.run(pa.carry_unmerged(series, tenant_id="t", gh=dead)) == 0
    assert "acmev1#97" in pa.render_prompt_block(pa.decide("x", series))
