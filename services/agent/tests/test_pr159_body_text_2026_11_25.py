"""acmev1#159 / v2#42 PR bodies (2026-11-25): pr-summary-whole + merge-plan-schema-source."""
from __future__ import annotations

import pytest

from v2 import fixed_sentences as fx
from v2 import pr_body_v2 as pb
from v2 import pr_text_verbatim as ptv
from v2.orchestration import merge_plan as mp

OWNER = ("لما حدا يجرّب الدفع ببطاقة تجريبية (بالفانل أو بصفحة الدفع العادية للأكاديمية)، الدفعة عم تنحسب. "
         "أي دفعة تجريبية تنعلّم «تجريبي» تلقائياً. زر «وضع التجربة» لكل أكاديمية، ولكل فانل لحاله. Stripe")
TITLE = "Squad · وسم الدفعة «تجريبي» تلقائياً (Acme Backend V1)"
BROKEN_SRC = ("يمكنك الآن تحويل كل أكاديمية وكل funnel إلى وضع الدفع التجريبي، حيث يتم الخصم بمفاتيح الاختبار فقط، "
              "ويتم وسم تلك المدفوعات تلقائياً بـ \"test\"، واستبعادها من أرصدة الأرباح.")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(pb, "whole_on", lambda tenant_id="": True)
    monkeypatch.setattr(mp, "schema_on", lambda tenant_id="": True)


def _body(how_lines: list) -> str:
    return ("<!-- sq:pr-v2 lang=ar pr=https://github.com/Acme/acmev1/pull/159 spec=s -->\n"
            "## How to use\n" + "\n".join(how_lines) + "\n\n## Original request\n\n> " + OWNER + "\n")


# ── (a) the top summary never has a hole ───────────────────────────────────────────────────────────────────
def test_owner_concept_word_replaces_english_word():
    out = pb.clean("يمكنك الآن تحويل كل أكاديمية وكل funnel إلى وضع الدفع التجريبي", "ar", (), OWNER)
    assert out == "يمكنك الآن تحويل كل أكاديمية وكل فانل إلى وضع الدفع التجريبي"


def test_quoted_english_literal_drops_whole_line_not_the_word():
    assert pb.clean("ويتم وسم تلك المدفوعات تلقائياً بـ \"test\" دون تدخل", "ar", (), OWNER) == ""
    assert pb.clean("ويتم وسم تلك المدفوعات تلقائياً بـ «test» دون تدخل", "ar", (), OWNER) == ""


def test_unknown_english_word_or_code_span_drops_line():
    assert pb.clean("تحويل الحساب إلى webhook جديد في لوحة المالك", "ar", (), OWNER) == ""
    assert pb.clean("يقرأ الإعداد `testMode` من قاعدة بيانات الأكاديمية", "ar", (), OWNER) == ""


def test_brand_the_owner_wrote_and_bracket_gloss():
    s = "الدفع عبر Stripe يعمل بمفاتيح الاختبار الآن"
    assert pb.clean(s, "ar", pb._allow(TITLE, OWNER), OWNER) == s
    assert "(" not in pb.clean("زر وضع التجربة لكل أكاديمية (test mode) يعمل الآن", "ar", (), OWNER)


def test_arabic_guillemets_kept():
    s = "تقارير المبيعات تعرض الدفعات التجريبية بشارة «تجريبي» واضحة"
    assert pb.clean(s, "ar", (), OWNER) == s


def test_fallback_summary_no_broken_sentence_no_label_bullet():
    b = _body(["", BROKEN_SRC, "مثال على الاستجابة:", "تقرأ `ACA_DEF_Settings.testMode`."])
    got = pb.fallback_summary(pb.parse(b), "ar", TITLE, OWNER)
    joined = " | ".join(got["what"])
    assert "وكل إلى" not in joined and "بـ." not in joined
    assert "مثال على الاستجابة" not in joined


def test_flag_off_keeps_previous_behaviour(monkeypatch):
    monkeypatch.setattr(pb, "whole_on", lambda tenant_id="": False)
    assert pb.clean("يمكنك الآن تحويل كل أكاديمية وكل funnel إلى وضع الدفع التجريبي", "ar", (), OWNER) == \
        "يمكنك الآن تحويل كل أكاديمية وكل إلى وضع الدفع التجريبي"


def test_model_summary_retries_once_on_empty_answer():
    calls = []

    def llm(system, user):
        calls.append(1)
        return "" if len(calls) == 1 else '{"what": ["الدفعات التجريبية لا تُحسب في الأرباح ولا المستحقات."], "try": []}'

    got = pb.model_summary(pb.parse(_body(["", "نص قصير"])), "ar", TITLE, llm=llm, owner=OWNER)
    assert len(calls) == 2 and got and got["what"]


def test_model_summary_bullet_with_hole_is_dropped():
    def llm(system, user):
        return ('{"what": ["كل funnel له زر وضع التجربة الآن", "الدفعات بـ \\"test\\" لا تُحسب في الأرباح",'
                ' "الدفعات التجريبية لا تُحسب في الأرباح ولا المستحقات."], "try": []}')

    got = pb.model_summary(pb.parse(_body(["", "نص"])), "ar", TITLE, llm=llm, owner=OWNER)
    assert got["what"][0] == "كل فانل له زر وضع التجربة الآن"
    assert len(got["what"]) == 2


# ── (b) the merge plan names the PR that carries the database change ─────────────────────────────────────
V1 = {"url": "https://github.com/Acme/acmev1/pull/159", "repo": "Acme/acmev1", "head": "sq/a",
      "base": "newversion", "service": "Acme Backend V1",
      "files": ["ACA.Data/Migrations/20261126100000_AddPaymentMode.cs", "ACA.API/Controllers/PaymentsController.cs"],
      "patches": {"ACA.Data/Migrations/20261126100000_AddPaymentMode.cs":
                  '+            migrationBuilder.AddColumn<int>(\n+                name: "paymentMode",\n'
                  '+                table: "ACA_DEF_Orders",\n+                nullable: false);'},
      "body": "x\n<!-- sq:db-deploy:start -->\n```sql\nALTER TABLE [ACA_DEF_Orders] ADD [paymentMode] int;\n```\n"
              "<!-- sq:db-deploy:end -->"}
V2 = {"url": "https://github.com/Acme/v2/pull/42", "repo": "Acme/v2", "head": "sq/b", "base": "main",
      "service": "v2", "files": ["acme/Views/statics_view.py"],
      "patches": {"acme/Views/statics_view.py": '+    WHERE o."paymentMode" = 0'}}
APP = {"url": "https://github.com/Acme/acmeapp/pull/156", "repo": "Acme/acmeapp", "head": "sq/c",
       "base": "review", "service": "app", "files": ["src/app/x.component.ts"], "patches": {}}
COLS = "`ACA_DEF_Orders.paymentMode`"


def test_schema_adds_and_uses():
    assert mp.schema_adds(V1) == [("ACA_DEF_Orders", "paymentMode")]
    assert mp.has_db_script(V1)
    assert mp.schema_uses(V2, mp.schema_adds(V1)) == [("ACA_DEF_Orders", "paymentMode")]
    assert mp.schema_uses(APP, mp.schema_adds(V1)) == []


def test_plan_names_script_and_columns_before_v2_deploy():
    plan = mp.build([V1, V2, APP], strict=True, schema=True)
    ls = mp.lines(plan)
    assert ls[1] == "2. Run the database script in acmev1#159 on the database before you deploy v2#42."
    assert ls[2] == ("3. Merge v2#42 into `main`: it uses the database columns " + COLS +
                     ", which come from the database script in acmev1#159.")
    sec = mp.body_section(plan, V2["url"], lang="ar")
    assert "2. شغّل سكربت قاعدة البيانات الموجود في acmev1#159 على قاعدة البيانات قبل نشر v2#42." in sec
    assert ("3. ادمج v2#42: يعتمد على " + COLS + " في قاعدة البيانات، وهذا يأتي من سكربت قاعدة البيانات في "
            "acmev1#159.") in sec
    assert "_طلب الدمج هذا هو الخطوة 3._" in sec


def test_no_script_states_the_change_without_a_script_step():
    v1 = {**V1, "body": ""}
    plan = mp.build([v1, V2], strict=True, schema=True)
    ls = mp.lines(plan)
    assert not any("Run the database script" in x for x in ls)
    last = [x for x in ls if x.startswith(("2.", "3.")) and "v2#42" in x and "Merge" in x][0]
    assert "which come from the database change in acmev1#159" in last
    assert fx.render(last.split(". ", 1)[1], "ar", "msa").endswith("وهذا يأتي من تغيير قاعدة البيانات في acmev1#159.")


def test_schema_off_previous_plan():
    plan = mp.build([V1, V2, APP], strict=True, schema=False)
    assert mp.lines(plan)[1] == "2. Merge v2#42 into `main`."


def test_unused_column_no_schema_edge():
    other = {**V2, "patches": {"acme/Views/statics_view.py": "+    WHERE o.status = 1"}}
    assert not [e for e in mp.edges([V1, other], strict=True, schema=True) if e["kind"] == mp.SCHEMA]


def test_fixed_sentences_all_dialects_have_schema_templates():
    s = "Merge v2#42: it uses the database columns " + COLS + ", which come from the database script in acmev1#159."
    for d in ("msa", "levantine", "egyptian", "gulf"):
        assert fx.render(s, "ar", d), d
        assert fx.render("Run the database script in acmev1#159 on the database before you deploy v2#42.",
                         "ar", d), d


def test_msa_fixup_no_double_file_word():
    out = ptv._fix_line("لا يوجد ملف migration في هذا الفرق.")
    assert "ملف ملف" not in out and "ملف تغيير قاعدة البيانات" in out
    assert "ملف ملف" not in ptv._fix_line("لا يوجد ملف ملف تغيير قاعدة البيانات هنا.")


def test_app_and_untouched_tables_do_not_count():
    v1 = {**V1, "patches": {**V1["patches"], "ACA.Data/Migrations/20261126100000_AddPaymentMode.cs":
                            V1["patches"]["ACA.Data/Migrations/20261126100000_AddPaymentMode.cs"] +
                            '\n+            migrationBuilder.AddColumn<int>(\n+                name: "paymentMode",\n'
                            '+                table: "ACA_FUN_UpsellOrder");'}}
    app = {**APP, "files": ["src/app/payments/payments.service.ts"],
           "patches": {"src/app/payments/payments.service.ts": "+  paymentMode: number;"}}
    assert mp.schema_uses(app, mp.schema_adds(v1)) == []
    v2 = {**V2, "patches": {"acme/Views/statics_view.py": '+ FROM ACA_DEF_Orders o WHERE o."paymentMode" = 0'}}
    assert mp.schema_uses(v2, mp.schema_adds(v1)) == [("ACA_DEF_Orders", "paymentMode")]
    plan = mp.build([v1, v2, app], strict=True, schema=True)
    assert not any("acmeapp#156" in x and "database" in x for x in mp.lines(plan))


def test_arabic_list_comma_between_columns():
    s = ("Merge v2#42: it uses the database columns `A.x1`, `B.y1`, which come from the database script in "
         "acmev1#159.")
    assert "`A.x1`، `B.y1`" in fx.render(s, "ar", "msa")
