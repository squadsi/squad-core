"""fusha2-squad (owner 2026-11-18): Arabic PRODUCT text Squad writes is Modern Standard Arabic —
the owner's chat dialect (SQ_AR_DIALECT) never leaks into code / i18n / PR text. product-text-register."""
import asyncio
import json
import os
import subprocess
import types

import pytest

from v2 import product_register as pr
from v2 import translate_polish as tp


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    pass


# ── markers ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("s", [
    "شو بدك تعمل هلّق؟", "هيك منيح كتير", "ليش مش شغال", "رح نرسلك الرابط", "الزر اللي تحت",
    "بيودّي عالصفحة الرئيسية", "عم نجرّب الرحلة", "الكورس تبعك", "لسّا ما خلص", "بتقدر تعدّل",
    "عايز تكمل؟", "مفيش نتائج", "وايد زين", "إلك هدية",
])
def test_dialect_flagged(s):
    assert pr.is_dialect(s), s


@pytest.mark.parametrize("s", [
    "العودة للرئيسية", "رجوع للأكاديمية", "تم الحفظ بنجاح", "بيانات الطالب", "بتاريخ {{date}}",
    "لم يتم العثور على نتائج", "سوف نرسل لك الرابط", "الزر الذي في الأسفل", "لا يوجد محتوى بعد",
    "اختر بين الخيارين", "هناك خطأ ما", "متابعة", "عرض الترقية", "العرض البديل", "ما زال قيد المراجعة",
    "بتنسيق صحيح", "بنجاح", "بيع المنتجات", "تبع المستخدم الإرشادات", "زيد بن ثابت",
    "مسودة — لم يُتحقَّق من البناء بعد", "Back to academy",
])
def test_msa_not_flagged(s):
    assert not pr.is_dialect(s), (s, pr.markers(s))


def test_strings_in_line_kinds():
    assert pr.strings_in_line('    "BACK": "شو بدك",') == ["BACK", "شو بدك"][1:]
    assert pr.strings_in_line("<button>رح نكمل</button>") == ["رح نكمل"]
    assert pr.strings_in_line("// شو هاد التعليق") == []
    assert pr.strings_in_line("label = 'هيك أحسن'") == ["هيك أحسن"]


DIFF = """diff --git a/src/assets/i18n/ar.json b/src/assets/i18n/ar.json
--- a/src/assets/i18n/ar.json
+++ b/src/assets/i18n/ar.json
@@ -10,0 +11,3 @@
+    "BACK_TO_ACADEMY": "رجوع للأكاديمية",
+    "HINT": "هلّق بيوصلك الإيميل",
+    // شو هاد
@@ -40 +43 @@
-    "OLD": "شو كان",
+    "OLD": "ما كان",
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1,0 +2 @@
+شو هيك
"""


def test_scan_patches_added_product_lines_only():
    found = pr.scan_patches(pr.split_diff(DIFF))
    assert [(f["path"], f["line"], f["text"]) for f in found] == [
        ("src/assets/i18n/ar.json", 12, "هلّق بيوصلك الإيميل")]
    assert "هلق" in found[0]["markers"]


def test_register_of_strings():
    assert pr.register_of_strings(["تم الحفظ"] * 30) == "msa"
    assert pr.register_of_strings(["شو بدك"] * 15 + ["تم"] * 15) == "dialect"
    assert pr.register_of_strings(["شو بدك"] * 5) == "msa"      # too little to decide → MSA default


def test_is_ar_locale():
    for p in ("src/assets/i18n/ar.json", "locales/ar/common.json", "Resources/Strings.ar.resx", "lang/ar-SA.json"):
        assert pr.is_ar_locale(p), p
    for p in ("src/app/foo.ts", "node_modules/x/i18n/ar.json", "i18n/en.json"):
        assert not pr.is_ar_locale(p), p


# ── staged check + one repair pass (real git repo) ───────────────────────────
def _git(root, *a):
    return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)


def _safe_run(argv, cwd, deadline_seconds=60):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    return types.SimpleNamespace(stdout=r.stdout, stderr=r.stderr, returncode=r.returncode)


def _repo(tmp_path, base_ar):
    root = str(tmp_path)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    os.makedirs(os.path.join(root, "src/assets/i18n"))
    with open(os.path.join(root, "src/assets/i18n/ar.json"), "w", encoding="utf-8") as fh:
        json.dump(base_ar, fh, ensure_ascii=False, indent=2)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _stage_change(root, extra):
    p = os.path.join(root, "src/assets/i18n/ar.json")
    data = json.load(open(p, encoding="utf-8"))
    data.update(extra)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(root, "src/x.spec.ts"), "w", encoding="utf-8") as fh:
        fh.write("expect(label).toBe('" + list(extra.values())[0] + "');\n")
    _git(root, "add", "-A")


def test_repair_pass_rewrites_and_restages(tmp_path):
    root = _repo(tmp_path, {f"K{i}": "تم الحفظ بنجاح" for i in range(25)})
    _stage_change(root, {"HINT": "رح نبعتلك {{count}} رسائل"})
    asked = []

    def ask(strings):
        asked.append(strings)
        return {"رح نبعتلك {{count}} رسائل": "سنرسل إليك {{count}} رسائل"}
    res = asyncio.run(pr.check_and_repair_staged(root, safe_run=_safe_run, ask=ask))
    assert res["found"] == 2 and res["repaired"] == 1 and res["residual"] == []
    assert len(asked) == 1                                            # ONE repair pass
    staged = _git(root, "diff", "--cached").stdout
    assert "سنرسل إليك {{count}} رسائل" in staged and "رح نبعتلك" not in staged
    assert "سنرسل إليك" in open(os.path.join(root, "src/x.spec.ts"), encoding="utf-8").read()   # tests kept in sync


def test_bad_rewrite_kept_as_residual(tmp_path):
    root = _repo(tmp_path, {"A": "متابعة"})
    _stage_change(root, {"HINT": "رح نبعتلك {{count}} رسائل"})
    res = asyncio.run(pr.check_and_repair_staged(
        root, safe_run=_safe_run, ask=lambda s: {s[0]: "سنرسل إليك رسائل"}))   # placeholder dropped → rejected
    assert res["repaired"] == 0 and res["residual"]
    assert "رح نبعتلك" in _git(root, "diff", "--cached").stdout


def test_dialect_repo_keeps_its_register(tmp_path):
    root = _repo(tmp_path, {f"K{i}": "شو بدك تعمل" for i in range(25)})
    _stage_change(root, {"HINT": "هيك أحسن"})
    called = []
    res = asyncio.run(pr.check_and_repair_staged(root, safe_run=_safe_run, ask=lambda s: called.append(s) or {}))
    assert res.get("skipped") == "repo_register_dialect" and not called


# ── prompts ──────────────────────────────────────────────────────────────────
def test_executor_rule(tmp_path):
    root = _repo(tmp_path, {f"K{i}": "تم الحفظ" for i in range(25)})
    rule = pr.executor_rule(root, "add a button")
    assert pr.RULE_GENERIC in rule and pr.RULE_AR_MSA in rule
    assert pr.executor_rule("", "add a button") == pr.RULE_GENERIC         # no Arabic anywhere → generic only
    assert pr.RULE_AR_MSA in pr.executor_rule("", "زيد زر رجوع")             # Arabic request → MSA rule


# ── language layer: product scope is MSA whatever the stored dialect ──────────
def test_product_text_scope_forces_msa():
    look = lambda key, tenant_id=None, user_id=None: "levantine"   # noqa: E731
    assert tp.arabic_dialect(user_id="u1", lookup=look) == "levantine"
    with pr.product_text():
        assert tp.arabic_dialect(user_id="u1", lookup=look) == "msa"
        assert tp.in_product_text()
    assert tp.arabic_dialect(user_id="u1", lookup=look) == "levantine"


def test_how_to_use_translation_runs_in_product_scope():
    from v2.orchestration import pr_how_to_use as hwu
    seen = []

    async def translate(text, lang):
        seen.append(tp.in_product_text())
        return "نص مترجم"
    out = asyncio.run(hwu.localize_md("## How to use\nOpen the page.", "ar", translate=translate))
    assert seen == [True] and "نص مترجم" in out


def test_threads_still_recognise_both_draft_headers():
    from initiatives import threads
    assert threads._DRAFT_RX.search("(مسودة — البناء ما تجرّب)")
    assert threads._DRAFT_RX.search("(مسودة — لم يُتحقَّق من البناء بعد)")


def test_pr_note_from_compare():
    files = [{"filename": "src/assets/i18n/ar.json",
              "patch": "@@ -1,2 +1,3 @@\n \"A\": \"متابعة\",\n+\"B\": \"شو بدك تعمل\",\n \"C\": \"تم\""},
             {"filename": "src/app/a.ts", "patch": "@@ -1 +1 @@\n+const x = 1;"}]
    body = pr.append_pr_note("BODY", files)
    assert pr.NOTE_START in body and "src/assets/i18n/ar.json:2" in body and "شو" in body
    assert pr.append_pr_note(body, files).count(pr.NOTE_START) == 1                # idempotent
    clean = [{"filename": "src/assets/i18n/ar.json", "patch": "@@ -1 +1,2 @@\n+\"B\": \"رجوع للأكاديمية\""}]
    assert pr.append_pr_note("BODY", clean) == "BODY"


def test_pr135_shape_has_no_dialect_strings():
    """acmeapp#135 (2026-11-18): the only Arabic it adds is «رجوع للأكاديمية» — not flagged."""
    patch = ("@@ -120,6 +120,7 @@\n     \"CONTINUE\": \"متابعة\",\n+    \"BACK_TO_ACADEMY\": \"رجوع للأكاديمية\",\n")
    assert pr.scan_patches({"src/assets/i18n/ar.json": patch}) == []


def test_valid_rewrite():
    assert pr.valid_rewrite("رح نرسل {{n}}", "سنرسل {{n}}")
    assert not pr.valid_rewrite("رح نرسل {{n}}", "سنرسل")              # placeholder lost
    assert not pr.valid_rewrite("رح نرسل", "رح نبعت")                   # still dialect
    assert not pr.valid_rewrite("رح نرسل", "We will send")              # not Arabic
