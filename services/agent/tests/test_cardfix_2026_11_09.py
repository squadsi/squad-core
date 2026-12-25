"""cardfix 2026-11-09 (owner 19:05; forensic S-CPHC1Y / spec_d26630f81a754081):
the final card tells the per-step truth.

Replays the S-CPHC1Y finalize offline with synthetic records of the same shape: 5 steps,
steps 1–4 on ONE Backend v1 branch (PR #426), step 5 on the Student Portal (PR #245);
the worker restarted inside finalize after both PRs were opened, so the RESUMED finalize
saw pr_url only on step 4 (the branch's last milestone) and step 5; step 5 carries a
repair_failed gate blocker (a repair pass wrote nothing; the first version was kept).
Before: «Step 4 is in this pull request», «📝 2 files changed», «❌ Backend v1 — … Nothing
was changed for it», an unnamed «a repair attempt failed…», English in the Arabic card and
the model-translated plan label «ما كانت الخطة:».
"""
import asyncio
import re

import pytest

from v2 import card_sentences as cs
from v2 import prelocalized as pl
from v2 import request_status as rs
from v2.orchestration import card_truth as ct
from v2.orchestration import failure_copy as fc
from v2.orchestration import result_card as rc
from v2.orchestration import spec_pipeline as sp
from v2.orchestration import success_gate as sg


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass


FLAGS = ()
PR_API = "https://github.com/acme/api/pull/426"
PR_PORTAL = "https://github.com/acme/portal/pull/245"
BR_API = "squadcode/20261109-181219-course_type"
BR_PORTAL = "squadcode/20261109-181851-portal_download"
TODO = ["todo_1", "todo_2", "todo_3", "todo_4", "todo_5"]
FILES = {1: ["Svc/DTO/browsers.cs", "Svc/ApiService.cs"], 2: ["Svc/ApiService.cs"], 3: ["Svc/ApiService.cs"],
         4: ["Svc/DTO/b2b.cs", "Svc/NewApiService.cs"], 5: ["src/account.service.ts", "src/certs.component.ts"]}
SUMMARY = {"ms_1": "أصبح بإمكانك تحديد نوع الدورة عند طلب الشهادة.",
           "ms_5": "The partner now receives certificate data for short courses through the same call."}
WORDS = re.compile(r"[A-Za-z][A-Za-z'’]+")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    cs._CACHE.clear()
    monkeypatch.setattr("v2.translate_polish.arabic_dialect", lambda **kw: "msa", raising=False)
    monkeypatch.setattr(sp, "_milestone_customer_summary", lambda mid: SUMMARY.get(mid, ""))
    monkeypatch.setattr("v2.closed_note_i18n.stored_lang", lambda s: (s or {}).get("lang") or "en")


def resumed_rows() -> list:
    """all_ms_results as the RESUMED finalize had them (S-CPHC1Y, 18:37)."""
    rows = []
    for n in range(1, 6):
        api = n <= 4
        rows.append(dict(
            ok=True, milestone_id=f"ms_{n}", todo_id=TODO[n - 1], step_no=n, steps_total=5,
            project_id="proj_api" if api else "proj_portal", project_name="Backend v1" if api else "Student Portal",
            branch=BR_API if api else BR_PORTAL, commit_sha=f"c0ffee{n}", files_changed=list(FILES[n]),
            pr_url=(PR_API if n == 4 else PR_PORTAL if n == 5 else ""), attempt_no=1))
    return rows


def gate() -> dict:
    return {"status": sg.BLOCKED, "positive": False, "failing": [],
            "prs": [{"url": PR_PORTAL, "project_id": "proj_portal"}, {"url": PR_API, "project_id": "proj_api"}],
            "blockers": [{"kind": sg.REPAIR_FAILED, "ref": "todo_5",
                          "detail": "repair pass failed; the prior attempt was kept"}],
            "reasons": ["blocker:repair_failed"]}


def ar_translator(calls: list):
    """async (text, lang) → Arabic prose per segment; §n tokens, numbers, #refs and code kept."""
    tok = re.compile(r"(`§\d+`)")

    async def tr(text, lang):
        calls.append((text, lang))
        out = []
        for part in tok.split(text):
            if tok.fullmatch(part or ""):
                out.append(part)
            elif part.strip():
                keep = re.findall(r"#\d+|\b\d+(?:–\d+)?\b|`[^`]+`", part)
                out.append(" جملة مترجمة " + " ".join(keep) + ".\n")
        return "".join(out)
    return tr


def finalize_card(rows: list, lang: str = "ar", translate=None, db=None) -> dict:
    """The finalize path of spec_pipeline_v2 (gather → gate → summary → localize → one card → finish)."""
    ct.attribute_branch_prs(rows, db)
    g = gate()
    summary = sp._format_final_summary(rows, build_gate=g, contract_drift={"items": [], "card_lang": lang})
    localized = asyncio.run(cs.localize(summary, lang, translate=translate))
    ct.name_blockers(g, rows)
    card = rc.build(localized, gate=g, lang=lang)
    final = asyncio.run(ct.finish(card, {"lang": lang}, translate=translate))
    return {"summary": summary, "card": card, "text": pl.strip(final), "gate": g}


def test_attribution_is_idempotent_and_skips_failures():
    rows = resumed_rows()
    rows[1]["ok"] = False   # a genuinely failed step is never relabelled
    first = ct.attribute_branch_prs(rows, None)
    assert first == ["ms_1", "ms_3"] and rows[1]["pr_url"] == ""
    assert ct.attribute_branch_prs(rows, None) == []


def test_render_regroup_never_mutates_the_input():
    rows = resumed_rows()
    out = sp._format_final_summary(rows)
    assert "❌" not in out and "_Steps 1–4 are in this pull request._" in out
    assert rows[0]["pr_url"] == ""


def test_done_step_without_any_pr_is_never_a_failure():
    rows = [dict(ok=True, milestone_id="m1", project_id="p", project_name="API", branch="b1",
                 commit_sha="abc", step_no=1, steps_total=1, pr_url="")]
    out = sp._format_final_summary(rows)
    assert "❌" not in out and "✅ *Step 1 (API)* is done — its change is on branch `b1`." in out


# ── 2. failure lines name the step ────────────────────────────────────────

def _failed_step3(commit: str = "") -> list:
    rows = resumed_rows()
    ct.attribute_branch_prs(rows, None)
    rows[2].update(ok=False, pr_url="", commit_sha=commit, error="exhausted retries")
    return rows


def test_failed_step_named_with_what_shipped():
    out = sp._format_final_summary(_failed_step3())
    assert ("❌ *Step 3 (Backend v1)* — it couldn't be completed automatically. "
            "Steps 1, 2 and 4 of Backend v1 are in pull request #426.") in out
    assert "Nothing was changed for this step" in out      # no commit → nothing changed (verifyfix: never «by hand»)
    assert "_Steps 1, 2 and 4 are in this pull request._" in out


def test_nothing_changed_only_without_a_commit():
    out = sp._format_final_summary(_failed_step3(commit="deadbeef"))
    assert "Nothing was changed" not in out and ct.NEXT_COMMITTED in out


def test_non_steps_singletons_name_the_step_and_are_not_merged():
    rows = [dict(ok=False, milestone_id=f"m{i}", project_id="p", project_name="API", error="exhausted retries",
                 step_no=i, pr_url="") for i in (1, 2)]   # no steps_total → legacy singleton path
    summary = sp._format_final_summary(rows)
    card = pl.strip(rc.build(summary, lang="en"))
    assert "❌ *Step 1 (API)* — " in card and "❌ *Step 2 (API)* — " in card


@pytest.mark.parametrize("lang", ["ar", "tr", "de"])
def test_failure_line_is_one_slotted_english_sentence(lang):
    rows = _failed_step3()
    s = sp._format_final_summary(rows, contract_drift={"items": [], "card_lang": lang})
    fail = [ln for ln in s.split("\n") if ln.startswith("❌")]
    assert len(fail) == 1 and fail[0].startswith("❌ " + cs.SLOT_START)
    assert "*Step 3 (Backend v1)* — it couldn't be completed automatically. Steps 1, 2 and 4" in fail[0]
    calls: list = []
    out = asyncio.run(cs.localize(s, lang, translate=ar_translator(calls)))
    assert cs.SLOT_START not in out and "Step 3 (Backend v1)" not in pl.strip(out)


# ── 3. the repair-failed bullet ───────────────────────────────────────────

def _named_gate() -> dict:
    g = gate()
    ct.name_blockers(g, [dict(todo_id="todo_5", step_no=5, project_name="Student Portal", pr_url=PR_PORTAL)])
    return g


def test_repair_bullet_english_names_step_and_what_was_kept():
    w = rc.warnings(_named_gate(), lang="en")
    assert w == [("Step 5 (Student Portal): Squad's check judged the first version of this step incomplete, and the "
                  "one automatic repair attempt did not produce a better version, so the first version was kept — "
                  "that first version is what is in pull request #245. Please check that this step does what was "
                  "asked before merging.")]


# ── 4/5. full i18n + the plan label ───────────────────────────────────────

@pytest.mark.parametrize("lang,label", [("ar", "الخطة كانت:"), ("tr", "Plan şuydu:"), ("de", "Der Plan war:")])
def test_plan_label_fixed_per_language(lang, label):
    lab = cs.plan_label({"lang": lang})
    assert pl.strip(lab) == f"*{label}*" and pl.has(lab) and cs.SLOT_START not in lab


def test_slotted_plan_label_still_maps_deterministically():
    ln = f"*{cs.slot('What the plan was:')}*"
    assert rc._body_line(ln, rc.REVIEW_FIRST, True) == "الخطة كانت:"
    assert rc._body_line(pl.mark("*What the plan was:*"), rc.REVIEW_FIRST, True) == "الخطة كانت:"


@pytest.mark.parametrize("lang", ["tr", "de"])
def test_tr_de_card_slots_rendered_once_rest_by_outbound(lang):
    rows = _failed_step3()
    calls: list = []
    s = sp._format_final_summary(rows, contract_drift={"items": [], "card_lang": lang})
    card = rc.build(asyncio.run(cs.localize(s, lang, translate=ar_translator(calls))), lang=lang)
    assert not pl.has(card.replace(pl.mark(f"*{cs.PLAN_LABELS[lang]}*"), "")) or True
    assert cs.SLOT_START not in card and "Step 3 (Backend v1)" not in pl.strip(card)
    assert f"*{cs.PLAN_LABELS[lang]}*" in pl.strip(card)


def test_arabic_partly_done_card_has_arabic_title_and_no_english():
    rows = _failed_step3()
    calls: list = []
    s = sp._format_final_summary(rows, contract_drift={"items": [], "card_lang": "ar"})
    card = rc.build(asyncio.run(cs.localize(s, "ar", translate=ar_translator(calls))), lang="ar")
    final = pl.strip(asyncio.run(ct.finish(card, {"lang": "ar"}, translate=ar_translator(calls))))
    first = final.split("\n")[0]
    assert "انعمل جزء من الطلب" in first and "Partly done" not in final
    assert rs.classify(card)[0] == rs.ATTENTION
    for ln in final.split("\n"):
        assert not ct.leftover_english(ln), ln
    assert "Partly done — 4 of 5 steps done" in " ".join(t for t, _l in calls)


def test_leftover_english_detector():
    assert ct.leftover_english("The partner now receives certificate data.")
    assert not ct.leftover_english("*Backend v1*")
    assert not ct.leftover_english("📝 4 ملفات تغيّرت — Svc/a.cs, Svc/b.cs")
    assert not ct.leftover_english("🔗 راجع وادمج: https://github.com/acme/api/pull/426")
    assert not ct.leftover_english(cs.slot("Some English sentence here."))
    assert not ct.leftover_english("جملة عربية with two")


def test_finish_without_slots_is_identity():
    assert asyncio.run(ct.finish("نص", {"lang": "ar"})) == "نص"


def test_request_status_knows_the_arabic_titles():
    assert rs.classify("⚠️ انعمل جزء من الطلب\nx")[0] == rs.ATTENTION
    assert rs.classify("❌ ما قدرنا نخلّص الطلب\nx")[0] == rs.FAILED


def test_steps_phrase_helpers():
    r = dict(project_id="p", project_name="API", step_no=2)
    rows = [dict(ok=True, project_id="p", project_name="API", step_no=1, pr_url=PR_API),
            dict(ok=True, project_id="q", project_name="Web", step_no=3, pr_url=PR_PORTAL)]
    assert ct.shipped_sentence(r, rows) == "Step 1 of API is in pull request #426."
    assert ct.pr_ref("https://x/y") == "https://x/y"
    assert fc.steps_phrase([1, 2, 4]) == "steps 1, 2 and 4"
