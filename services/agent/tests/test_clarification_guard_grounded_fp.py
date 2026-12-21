"""Offline regression pins for clarification_guard.clarification_redundant.

2026-09-14 (SISA, planner) — the redundant-clarification detector was firing on
GROUNDED clarifications that merely NAMED a path they had discovered, mislabelling
two correct planner questions as squad defects and polluting the founder's
problem surface:

  * spec_e1b08144 (bundle-status): planner investigated, found the basket page
    doesn't call the endpoints, asked "do you mean the bundle-picker page?" and,
    if a real server bug, "provide an example or LINK showing the behavior" —
    fired on the word "رابط" (link). It is a repro-example ask, not a request
    for the endpoint the customer already pasted.
  * spec_75851215 (certificate download): planner found several permission-check
    endpoints and asked the customer to point to the ROUTE/screen where the
    restriction shows — fired on "المسار" (route). It disambiguates among
    endpoints it FOUND, not a URL it was handed.

The detector now keys on an INTERROGATIVE-IDENTITY question ("what/which IS the
url/endpoint/route/path", "full URL"), not any mention of a path word. This pins
the two real prod false positives to False, the original true positives to True,
and the adversarial statement/free-gap shapes to False.

Pure + I/O-free — loaded by file path so the module's zero heavy deps aren't
shadowed by the `v2` package __init__ chain (runtime `X | None` unions won't
import under Python 3.9).
"""
import importlib.util
import os

_GUARD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "clarification_guard.py",
)
_spec = importlib.util.spec_from_file_location("clarification_guard", _GUARD_PATH)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
clarification_redundant = _mod.clarification_redundant


# ── The two REAL prod false positives (were True before the fix) ──────────────
_FP1_Q = 'صفحة السلة الحالية (shopping-basket) لا تستدعي أي من نقطتي bundle-status أو bundle-available-courses، وكلا النقطتين تُستدعى فعلياً في صفحة اختيار كورسات الباقة (bundle-picker) وتُمرَّر لهما orderId بالفعل بشكل صحيح — كما أن remainingCount هناك يُقرأ من استدعاء واحد فقط وليس من نقطتين متزامنتين. هل تقصد صفحة اختيار كورسات الباقة (bundle-picker) بدلاً من صفحة السلة؟ وإن كان الأمر متعلق بخلل ظهر فعلياً من طرف الخادم (مثل قيمة remainingCount غير متطابقة بين استدعاءين)، من فضلك زودنا بمثال أو رابط توضّح فيه الصفحة والسلوك الحالي حتى نحدد التعديل الصحيح دون تخمين.'
_FP1_REQUEST = 'محتاجين سينك مابين\n<https://v1.example-academy.test/v1/bundle-status|v1.example-academy.test/v1/bundle-status>\nال remainingcount هنا غلط \nو\n\n<https://v1.example-academy.test/v1/bundle-available-courses?orderId=136758|v1.example-academy.test/v1/bundle-available-courses?orderId=136758>'

_FP2_Q = 'وجدت في الواجهة الخلفية أكثر من نقطة تحقق من الصلاحيات مرتبطة بالشهادات وتحميلها (مثل GetCertificate في CourseController على المسار certificate/{certificateId}، ونقاط exportpdf/exportpdfnew لتصدير ملف PDF للشهادة، ونقطة grantedcertificates للتقارير) — وكلها تعتمد حاليًا على فحص صلاحيات المدير فقط (isUserPermitted) دون أي مسار يسمح لمالك الشهادة (المتدرب) بنفسه. لم أجد حقل "مالك الشهادة/UserId" مرتبط مباشرة بجدول تعريف الشهادة (MAS_DEF_Certificates) يؤكد أي من هذه النقاط هي المقصودة تحديدًا بالضبط. هل يمكنك تحديد المسار (Route) أو اسم الدالة/الشاشة في الواجهة التي يظهر فيها هذا القيد حاليًا (مثال: زر "تحميل الشهادة" في صفحة المتدرب) لتحديد نقطة التحقق الصحيحة بدقة قبل التعديل؟'
_FP2_REQUEST = '<https://atmaal.example-academy.test/clientId/319/supervision/company-private-courses-report-details/118|atmaal.example-academy.test/clientId/…/118>\nهنا يظهر المتدربون الذين اتموا دورات الشركة\nويظهر أيضا امكانية تنزيل الشهادة\nهذا بالنسبة للمدير\nفي ملف المتدرب في الصفحة الرئيسية - دورات الشركة  اريد\n١- اظهار الدورات المكتملة\n٢- امكانية تنزيل الشهادة\nموجود الان زر تحميل الشهادة لكنه مربوط ب endpoint غير موجودة \nيجب ان يتم الاستفادة من نفس ال endpoint التي تسمح للمدير بتنزيل الشهادة للمتدرب \nمع توسيع صلاحياتها لتسمح لصاحب الشهادة بتنزيل شهادته'


def test_grounded_repro_example_ask_is_not_redundant():
    # spec_e1b08144: planner asks for a repro example/link, not for the endpoint.
    assert clarification_redundant(_FP1_Q, _FP1_REQUEST) is False


def test_disambiguation_among_discovered_endpoints_is_not_redundant():
    # spec_75851215: planner disambiguates among endpoints it already found.
    assert clarification_redundant(_FP2_Q, _FP2_REQUEST) is False


# ── The original true positives must still fire (regression pins) ─────────────
def test_arabic_full_url_identity_question_is_still_redundant():
    question = "ما هو المسار الكامل (Full URL) الذي يستدعيه الزر؟"
    ask = (
        "زر تحميل الشهادة يرجع 404 عند استدعاء "
        "/api/certificates/26228/downloadRequest — صلحه"
    )
    assert clarification_redundant(question, ask) is True


def test_english_full_endpoint_identity_question_is_still_redundant():
    question = "What is the full endpoint / route the button calls?"
    ask = "The button hits https://api.example.test/api/certificates/26228/downloadRequest and 404s."
    assert clarification_redundant(question, ask) is True


def test_arabic_wa_prefixed_identity_question_is_redundant():
    question = "وما هو المسار الذي يستدعيه الزر؟"
    ask = "الزر يرجع 404 عند استدعاء /api/certificates/26228/downloadRequest"
    assert clarification_redundant(question, ask) is True


# ── Adversarial shapes that must NOT be flagged (were the fix's holes) ────────
def test_arabic_statement_mentioning_path_is_not_redundant():
    # "when it calls the path … the request fails" — a statement, not a question.
    question = "عندما هو يستدعي المسار /api/x يفشل الطلب"
    ask = "صلح /api/certificates/26228/downloadRequest الذي يرجع 404"
    assert clarification_redundant(question, ask) is False


def test_english_free_gap_content_question_is_not_redundant():
    # "what should happen when the user hits the path" — a behavior question.
    question = "What should happen when the user hits the path /api/x with no auth?"
    ask = "See https://api.example.test/api/certificates/26228/downloadRequest"
    assert clarification_redundant(question, ask) is False


def test_arabic_expectation_question_naming_path_is_not_redundant():
    question = "ما هو المتوقع عند استدعاء المسار عندما يفشل الطلب؟"
    ask = "صلح https://api.example.test/api/certificates/26228/downloadRequest"
    assert clarification_redundant(question, ask) is False
