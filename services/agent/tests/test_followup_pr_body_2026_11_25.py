"""followup-pr-body-full / merge-plan-msa (owner 2026-11-25; spec_79a55c5f7c6e454f continuing request #1902 on
acmeapp#153 / acmev1#156). Live: the follow-up added the coupons page + VAT to the SAME PRs but their bodies
kept the first run — #153 listed 6 of 19 files, #156 17 of 27 (no new migration files); «Merge … first», «يستدعي it»,
«ليس in ال الفرق», a «ماذا يغيّر» bullet that was a table header, an endpoints table of empty cells, and «بناء Squad ✅»
while the user journeys never ran."""
from __future__ import annotations

import asyncio
import sys
import types

from v2 import followup_pr_body as fpb
from v2 import pr_body_v2 as pbv2
from v2 import pr_chrome_lang as pcl
from v2.contracts import merge_order as mo
from v2.orchestration import merge_plan as mp
from v2.orchestration import pr_how_to_use as hwu

APP = "https://github.com/Acme/acmeapp/pull/153"
V1 = "https://github.com/Acme/acmev1/pull/156"

V1_FILES = [
    "ACA.API/Controllers/AcademyVatSettingsController.cs", "ACA.API/Controllers/FunnelPaymentsController.cs",
    "ACA.API/Features/FinanceFeatures/Commands/AddCouponCommand.cs",
    "ACA.API/Features/FinanceFeatures/Commands/UpdateCouponCommand.cs",
    "ACA.API/Features/FunnelsFeatures/Commands/UpdateFunnelCommand.cs",
    "ACA.API/Features/FunnelsFeatures/Handlers/GetFunnelRevenueHandler.cs",
    "ACA.API/Features/FunnelsFeatures/Handlers/UpdateFunnelHandler.cs",
    "ACA.API/Features/FunnelsFeatures/Queries/GetFunnelRevenueQuery.cs", "ACA.Data/Data.csproj",
    "ACA.Data/Migrations/20261124180000_AddFunnelVat.Designer.cs", "ACA.Data/Migrations/20261124180000_AddFunnelVat.cs",
    "ACA.Data/Migrations/20261124190000_AddFunnelCouponStartsAtProduct.Designer.cs",
    "ACA.Data/Migrations/20261124190000_AddFunnelCouponStartsAtProduct.cs",
    "ACA.Data/Migrations/20261125100000_AddAcademyVatSettings.Designer.cs",
    "ACA.Data/Migrations/20261125100000_AddAcademyVatSettings.cs", "ACA.Data/Migrations/AppDbContextModelSnapshot.cs",
    "ACA.Data/Models/ACA_DEF_Academies.cs", "ACA.Data/Models/ACA_DEF_Funnels.cs",
    "ACA.Data/Models/ACA_FUN_CheckoutSession.cs", "ACA.Data/Models/ACA_FUN_Coupon.cs", "ACA.Services/DTO/CouponsDTO.cs",
    "ACA.Services/FunnelPricing/FunnelCouponCalculator.cs", "ACA.Services/FunnelPricing/FunnelVatCalculator.cs",
    "ACA.Services/Services/AcademyService.cs", "ACA.Services/Services/FinanceService.cs",
    "ACA.Services/Services/FunnelReceiptService.cs", "ACA.Services/Services/FunnelUpsellService.cs",
]
assert len(V1_FILES) == 27

# the live #156 body before the fix (stale first-run sections; the marker sections other writers own)
LIVE_MERGE_PLAN = """<!-- sq:merge-plan:start -->
### 🔀 ترتيب الدمج والنشر (يضمّ هذا الطلب 2 طلبات دمج)

1. Merge acmev1#156 into \x60newversion\x60 first: it serves GET /v1/funnel-coupons, which acmeapp#153 calls.
2. بعد دمج acmev1#156، انشر Acme Backend V1 قبل أن تدمج acmeapp#153.
3. ادمج acmeapp#153 في \x60review\x60: يستدعي it \x60GET /v1/funnel-coupons\x60 الذي يضيفه acmev1#156.

_طلب الدمج هذا هو الخطوة 1._
<!-- sq:merge-plan:end -->"""
LIVE_JOURNEY = """<!-- sq:journey:start -->
### 🧭 مسارات المستخدم (جُرِّبت على نسخة محلية مؤقتة — بيانات اصطناعية، دون بيئة الإنتاج)

**لم تُجرَّب المسارات:** \x60the local copy could not be started (back_build): dotnet build failed\x60.
<!-- sq:journey:end -->"""
HOLD = "<!-- sq:draft-hold:start -->\n### ⚠️ لماذا ما زال طلب الدمج هذا مسودة\n- x\n<!-- sq:draft-hold:end -->"
OLD_156 = ("<!-- sq:pr-v2 lang=ar pr=" + V1 + " spec=spec_79a55c5f7c6e454f -->\n<!-- sq:v2-top:start -->\n### ✅ جاهز للمراجعة\n\n"
           "**ماذا يغيّر**\n- | الطريقة | المسار | من يستطيع استدعاءها | ما الذي تفعله |\n"
           "- إنشاء طلب الدفع عند الضغط على «ادفع» ورموز أخطاء واضحة\n\n<!-- sq:v2-top:end -->\n\n"
           "<details><summary>🔧 تفاصيل فنية</summary>\n\n<!-- sq:v2-tech:start -->\n\n**الملفات (17)**\n- \x60ACA.Data/Models/ACA_FUN_CheckoutSession.cs\x60\n\n"
           + LIVE_MERGE_PLAN + "\n\n<!-- sq:v2-tech:end -->\n\n<details><summary>📄 ملاحظات للمطوّر</summary>\n\n<!-- sq:v2-dev:start -->\n\n"
           "## طريقة الاستخدام\n**Endpoints** — \x60$BASE_URL\x60 هو API المضيف.\n\n| الطريقة | المسار | من يستطيع استدعاءها | ما الذي تفعله |\n|---|---|---|---|\n"
           "| GET | \x60/v1/funnel-coupons\x60 | — |  |\n\n## الطلب الأصلي\n\n> *بدّي حسّن صفحة الدفع بالفانلز.*\n\n"
           "## ما الذي تغيّر\n\n**الملفات المعدّلة (17)**\n\n- \x60ACA.Data/Models/ACA_FUN_CheckoutSession.cs\x60\n\n"
           "### الخطوة 1 — Backend: إنشاء طلب الدفع عند الضغط على «ادفع» ورموز أخطاء واضحة\n\n"
           + LIVE_JOURNEY + "\n\n<!-- sq:v2-dev:end -->\n\n</details>\n\n</details>\n<!-- sq:criteria-msa:bfa987223532 -->\n" + HOLD)

STEPS_156 = ["إنشاء طلب الدفع عند الضغط على «ادفع» ورموز أخطاء واضحة", "تطبيق الكوبون على المنتج الأساسي فقط",
             "إنشاء كوبون بخصائصه الكاملة ونطاق الفانلز", "تقارير استخدام الكوبون ومبيعاته ضمن تقارير الفانل",
             "ضريبة القيمة المضافة بالفانل", "الكوبون (تاريخ البداية والمنتج) وإدارة الكوبونات",
             "ضريبة القيمة المضافة كإعداد على مستوى الأكاديمية", "توسيع عرض السعر ليشمل الضريبة والمجموع"]


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _legacy_body(ids: list, files: list) -> str:
    """What spec_pipeline's renderer makes (render_pr_body + the technical brief) — synthetic steps, real chrome."""
    from pr_lifecycle import render_pr_body
    names = [f["filename"] for f in files]
    brief = "\n".join([f"**Files changed ({len(names)})**", ""] + [f"- \x60{n}\x60" for n in names]) + "\n\n" + \
        "\n\n".join(f"### Step {i} — {STEPS_156[int(m[1:]) - 1]}\n\n**Acceptance criteria**\n\n- معيار {i}"
                    for i, m in enumerate(ids, 1))
    return render_pr_body(spec_title="إكمال طلب صفحة الدفع", spec_id="sess_79a55c5f", change_summary=brief,
                          original_task="بدّي حسّن صفحة الدفع بالفانلز، مع صفحة كوبونات وضريبة للأكاديمية.",
                          requested_by_name="Alex Example", final=True, build_verified=True)


class _GH:
    def __init__(self, body: str, files: list):
        self.body, self.files, self.patched = body, files, []

    async def get(self, url: str, token: str):
        if "/files" in url:
            page = int(url.rsplit("page=", 1)[1])
            chunk = self.files[(page - 1) * 100: page * 100]
            return [{"filename": f, "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"} for f in chunk]
        return {"state": "open", "merged": False, "body": self.body}

    async def patch(self, url: str, token: str, body: dict):
        self.patched.append(body["body"])
        return 200, {}


def _state(monkeypatch, checks=None):
    st = {"lang": "ar", "reasons": [], "spec_id": "spec_79a55c5f7c6e454f", "tenant_id": "t_acad",
          "checks": checks or {"build": "ok", "ci": "no_ci", "contracts": "ok", "journeys": "none"}}
    monkeypatch.setattr(pbv2, "state_for", lambda url, **k: st)
    return st


# ── the live regression ───────────────────────────────────────────────────────────────────────────────────────
def test_live_followup_refresh_describes_the_whole_pr(monkeypatch):
    _state(monkeypatch)
    lane_a = types.ModuleType("v2.migration_deploy")
    lane_a.pr_body_section = lambda an, url, lang="en": ("<!-- sq:db-deploy:start -->\n### 🗄️ تحديث قاعدة البيانات\n"
                                                         "<!-- sq:db-deploy:end -->")
    monkeypatch.setitem(sys.modules, "v2.migration_deploy", lane_a)
    monkeypatch.setattr(fpb, "db_deploy_section", lambda s, u, lang: lane_a.pr_body_section({}, u, lang))
    gh = _GH(OLD_156, V1_FILES)
    rows = [{"id": f"m{i}", "status": "complete"} for i in range(1, 6)] + [{"id": "m9", "status": "failed"}]

    async def build(ids, files):
        return _legacy_body(ids, files)

    ok = run(fpb.refresh(session={"id": "sess_79a55c5f", "tenant_id": "t_acad"}, project_id="proj_60bcd6ca3d9f",
                         repo_full="Acme/acmev1", number=156, pr_url=V1, token="tok", own_ids=["m6", "m7", "m8"],
                         build_body=build, lang="ar", get=gh.get, patch=gh.patch, rows=rows))
    assert ok and len(gh.patched) == 1
    new = gh.patched[0]
    assert "**الملفات (27)**" in new and "20261125100000_AddAcademyVatSettings.cs" in new
    for s in STEPS_156:                                    # the parent's 5 steps AND the follow-up's 3
        assert s in new
    assert "(17)" not in new                               # the stale count is gone
    assert "<!-- sq:db-deploy:start -->" in new            # lane A's section
    assert LIVE_JOURNEY.split("\n")[0] in new and "<!-- sq:merge-plan:start -->" in new
    assert "Merge acmev1#156" not in new and "يستدعي it" not in new
    assert "يضيف \x60GET /v1/funnel-coupons\x60 الذي يستدعيه acmeapp#153" in new
    assert "| بناء Squad | ⚠️ يُبنى، لكن لم يُجرَّب بعد |" in new
    top = pbv2.visible(new)
    assert "| الطريقة |" not in top


def test_marker_sections_are_kept_including_draft_hold():
    kept = fpb.keep_marker_blocks("## new body\n", OLD_156)
    for name in ("merge-plan", "journey", "draft-hold"):
        assert f"<!-- sq:{name}:start -->" in kept and f"<!-- sq:{name}:end -->" in kept
    assert "sq:v2-top" not in kept and "sq:v2-tech" not in kept
    again = fpb.keep_marker_blocks(kept, OLD_156)
    assert again == kept                                   # never twice


def test_pr_files_pages_and_step_order():
    gh = _GH("", [f"f{i}.cs" for i in range(230)])
    got = run(fpb.pr_files("o/r", 1, "t", get=gh.get))
    assert len(got) == 230 and got[0]["patch"] == "+x"
    assert fpb.step_ids([{"id": "a", "status": "complete"}, {"id": "b", "status": "failed"}], ["c", "a"]) == ["a", "c"]


def test_followup_hook_builds_the_whole_pr_body(monkeypatch):
    from v2 import thread_followup as tfu
    from v2.orchestration import spec_pipeline as sp
    from v2.orchestration import success_gate as sg
    seen: dict = {}

    async def fake_refresh(**kw):
        seen.update(kw)
        seen["body"] = await kw["build_body"](["m1", "m6"], [{"filename": f} for f in V1_FILES])
        return True

    async def fake_how(**kw):
        return "## How to use\n\nفتح لوحة التحكّم."

    monkeypatch.setattr(fpb, "refresh", fake_refresh)
    monkeypatch.setattr(fpb, "own_ids", lambda s, p: ["m6", "m7", "m8"])
    monkeypatch.setattr(fpb, "_spec_title", lambda s, t: "إكمال طلب صفحة الدفع")
    monkeypatch.setattr(tfu, "of_session", lambda s: {"parent_session_id": ""})
    monkeypatch.setattr(sp, "_milestone_technical_brief", lambda ids, actual_files_changed=None:
                        f"**Files changed ({len(actual_files_changed)})**\n\n" + "\n".join(f"- {i}" for i in ids))
    monkeypatch.setattr(sp, "_pr_provenance", lambda s, ids=None: ("Alex Example", "بدّي حسّن صفحة الدفع"))
    monkeypatch.setattr(sg, "build_green_for_session", lambda s, p: True)
    monkeypatch.setattr(hwu, "section_for_pr", fake_how)
    ok = run(fpb.refresh_for_followup({"id": "sess_79a55c5f", "tenant_id": "t_acad"}, project_id="p",
                                      repo_full="Acme/acmev1", branch="b", token="t", pr_url=V1, number=156))
    assert ok and seen["number"] == 156 and seen["own_ids"] == ["m6", "m7", "m8"]
    assert "**Files changed (27)**" in seen["body"] and "- m6" in seen["body"] and "Alex Example" in seen["body"]
    assert "## How to use" in seen["body"]


# ── stale mixed text ──────────────────────────────────────────────────────────────────────────────────────────
def test_live_merge_plan_lines_repaired_to_msa():
    out = pcl.localize(LIVE_MERGE_PLAN, "ar")
    assert out.splitlines()[1] == "### 🔀 ترتيب الدمج والنشر (يضمّ هذا الطلب طلبَي دمج)"
    assert "1. ادمج acmev1#156 في \x60newversion\x60 أولاً: يضيف \x60GET /v1/funnel-coupons\x60 الذي يستدعيه acmeapp#153." in out
    assert "3. ادمج acmeapp#153 في \x60review\x60: يستدعي \x60GET /v1/funnel-coupons\x60 الذي يضيفه acmev1#156." in out
    assert "Merge" not in out and " it " not in out
    assert pcl.localize(out, "ar") == out


def _live_plan():
    app = {"url": APP, "repo": "Acme/acmeapp", "base": "review", "head": "h1", "project_id": "pa",
           "service": "Acme Main App", "files": ["src/app/views/admin/funnel-coupons-page.component.ts"]}
    v1 = {"url": V1, "repo": "Acme/acmev1", "base": "newversion", "head": "h2", "project_id": "pv",
          "service": "Acme Backend V1", "files": ["ACA.API/Controllers/FunnelCouponsController.cs"]}
    rows = [{"producer_pr": V1, "consumer_pr": APP, "endpoint": "GET /v1/funnel-coupons", "kind": mp.DECLARED}]
    return mp.build([app, v1], contract_rows=rows, strict=True)


def test_merge_plan_body_section_is_msa_for_arabic():
    sec = mp.body_section(_live_plan(), APP, lang="ar")
    assert "### 🔀 ترتيب الدمج والنشر (يضمّ هذا الطلب طلبَي دمج)" in sec
    assert "_طلب الدمج هذا هو الخطوة 3._" in sec
    prose = sec.replace(mp.SECTION_START, "").replace(mp.SECTION_END, "")
    import re
    leftover = re.findall(r"[A-Za-z]{2,}", re.sub(r"\x60[^\x60]*\x60|[\w.-]+#\d+|Acme Backend V1", "", prose))
    assert leftover == [], leftover


def test_merge_order_comment_msa():
    rows = [{"producer_pr": V1, "consumer_pr": APP, "endpoint": "GET /v1/funnel-coupons"}]
    c = mo.pr_comment(rows, APP, None, "ar")
    assert c.startswith(mo.MARKER) and "ادمج acmev1#156 قبل acmeapp#153" in c and "Merge" not in c
    assert "Merge acmev1#156 before acmeapp#153" in mo.pr_comment(rows, APP, None, "en")


def test_summary_never_takes_a_table_row_and_sees_all_steps():
    parts = pbv2.parse(OLD_156)
    assert all("|" not in x for x in pbv2.fallback_summary(parts, "ar")["what"])
    many = "## What changed\n\n" + "\n\n".join(f"### Step {i} — خطوة رقم {i}" for i in range(1, 9))
    assert "خطوة رقم 8" in pbv2.summary_source(pbv2.parse(many))


def test_garbled_not_in_diff_mark_fixed():
    line = "- مثلاً \x60+22.00 USD\x60 ⚠️ _(ليس in ال الفرق)_."
    assert pcl.localize(line, "ar") == "- مثلاً \x60+22.00 USD\x60 ⚠️ _(غير موجود في الفرق)_."


def test_how_to_use_no_empty_endpoint_table_and_fixed_mark():
    g = {"user_facing": True, "endpoints": [{"method": "GET", "path": "/v1/funnel-coupons", "prefix_ok": True}]}
    md = hwu.render_md(g, {"endpoints": 1})
    assert "| Method | Path |" not in md and "**GET \x60/v1/funnel-coupons\x60**" in md
    g2 = {"user_facing": True, "endpoints": [{"method": "GET", "path": "/v1/x", "purpose": "lists coupons",
                                               "prefix_ok": True}]}
    assert "| Method | Path |" in hwu.render_md(g2, {"endpoints": 1})

    async def garble(text, lang):     # the translator keeps code spans, mangles prose
        return text.replace("Open the order bump: price", "افتح العرض الإضافي: السعر")

    md2 = "## How to use\n\n- Open the order bump: price \x60+22.00 USD\x60" + hwu._UNVERIFIED + "."
    out = run(hwu.localize_md(md2, "ar", translate=garble))
    assert "⚠️ _(غير موجود في الفرق)_" in out and "not in the diff" not in out
