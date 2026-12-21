"""test_planner_locate_code_clarification — the planner must never offload
code-DISCOVERY onto the customer.

RED→GREEN for spec_3110611935ca45d5 (2026-09-29, Example trainee-record fix).
After exhausting all 14 planning rounds without localizing the code, the planner
punted this clarification onto a NON-TECHNICAL customer:

    "ما هو رابط الزر بالضبط (اسم الـ endpoint أو الرابط الذي يستدعيه زر «إصلاح
     سجل متدرب واحد» في لوحة التحكم الجديدة)، أو اسم الصفحة/المكوّن في لوحة
     التحكم الذي يحتوي على هذا الزر؟"

= "What is the button's exact link (the endpoint/URL that the «fix one trainee
record» button CALLS in the new dashboard), or the name of the page/component
that CONTAINS this button?"

The milestone title already said the endpoint EXISTS and named its bug (creates
the trainee record with active=false / groupId=7). The planner only needed to
grep the frontend for the button label to find the handler + its endpoint —
`search_codebase` / `find_files` work it does ITSELF, never a customer question.
Before this fix `asks_user_to_self_serve_diagnostic` missed it (its `which file
implements X` shape was English-only and never covered endpoint-of-button); the
spec hard-failed as a plain, invisible `planner_needs_clarification`.

The wiring (spec_pipeline_v2.py ~4297) turns a True here into an ok=False
`self_serve_diagnostic:` result → `_retry_feedback` re-drives the planner to
self-investigate instead of parking the question — so catching this shape
PREVENTS the failure, it does not merely relabel it.

Precision walls (fable-reviewed): a genuine product DECISION, a repro question
the customer CAN answer, and a grounded disambiguation of already-found endpoints
must all stay False, or each legit clarification would be wrongly re-driven into
3 futile attempts and a failed milestone.
"""
from __future__ import annotations

from v2.agents.clarification_guard import asks_user_to_self_serve_diagnostic

# The verbatim question that hard-failed spec_3110611935ca45d5's milestone.
SPEC_3110_QUESTION = (
    "ما هو رابط الزر بالضبط (اسم الـ endpoint أو الرابط الذي يستدعيه زر "
    "«إصلاح سجل متدرب واحد» في لوحة التحكم الجديدة)، أو اسم الصفحة/المكوّن "
    "في لوحة التحكم الذي يحتوي على هذا الزر؟"
)

# 2026-09-30 — the verbatim clarification the cert-bug spec ("grant certificate to a
# list of trainees", Backend v1 todo 3/3) surfaced onto the (non-technical) customer.
# It ALREADY located the filter; it only needed the NAME of a code symbol + WHICH FILE
# it lives in — its own search_codebase/grep job. `_LOCATE_CODE_IDENTITY` (UI-anchored)
# and the English-only `which file implements X` both missed the bare "ما اسم دالة …،
# وفي أي ملف توجد؟" shape → it parked+asked instead of self-investigating.
CERT_BUG_QUESTION = (
    "ما اسم دالة البحث الموحّد عن التسجيل حسب نوع الدورة، وفي أي ملف توجد؟ "
    "لم أعثر عليها بعد، ولا أريد تخمين اسمها حتى لا يفشل البناء. حدّدت مكان "
    "التصفية في الإصدار الجماعي للشهادات، وسأعدّلها فور معرفة اسم الدالة."
)

# 2026-10-07 — the verbatim clarification that the founder flagged as "catastrophic":
# Squad asked a NON-TECHNICAL Example customer for the URL+method the student PORTAL
# calls, or the backend FUNCTION name. Pure code-discovery (grep the frontend for the
# completion call + the backend routes) — never a customer question. It slipped the
# BUTTON-anchored _LOCATE_CODE_IDENTITY (the caller here is a بوابة/portal).
COACH_COMPLETION_QUESTION = (
    "ما هو مسار الطلب (الـ URL والـ method) الذي تستدعيه بوابة الطالب عند تسجيل "
    "إكمال الفيديو/الدرس، أو اسم الدالة في الواجهة الخلفية التي تُرجع بيانات "
    "الدورة المحدّثة؟ راجعتُ مسار الإكمال ووجدتُ عدة نقاط ضعف محتملة، لكني لم "
    "أتمكن من تحديد الدالة التي تستدعيها البوابة فعلياً."
)

# ── OFFLOAD (must be True — the agent's own search_codebase/find_files job) ──
_OFFLOAD = [
    SPEC_3110_QUESTION,
    "What endpoint does the Fix button call in the new dashboard?",
    "Which route does the reset button hit?",
    "Which component contains the reset button?",
    "ما اسم الرابط الذي يستدعيه زر الإصلاح؟",
    "ما هو رابط الزر بالضبط؟",
    "ما اسم الصفحة الذي يحتوي على هذا الزر؟",
    # 2026-10-07 — the caller is a PORTAL / APP / FRONTEND, not a button (founder incident):
    COACH_COMPLETION_QUESTION,
    "ما هو مسار الطلب الذي تستدعيه بوابة الطالب عند تسجيل الإكمال؟",
    "ما المسار الذي يستدعيه التطبيق عند الحفظ؟",
    "Which endpoint does the student portal call when marking a lesson complete?",
    "What URL does the frontend call to save progress?",
    "Which route does the client hit on login?",
    # fable #588 R2 — "use" is the most natural EN phrasing of the founder incident:
    "Which endpoint does the student portal use when marking a lesson complete?",
    "What URL does the app use to save progress?",
    # 2026-09-30 code-SYMBOL identity / file-location offloads (the cert-bug class):
    CERT_BUG_QUESTION,
    "ما اسم دالة البحث الموحّد عن التسجيل حسب نوع الدورة، وفي أي ملف توجد؟",
    "ما هي اسم الدالة التي تتحقق من التسجيل؟",
    "في أي ملف توجد دالة إصدار الشهادات؟",
    "بأي ملف تقع خدمة التسجيل؟",
    "What is the name of the function that checks enrollment?",
    "What's the exact name of the service that issues certificates?",
    "In which file is the enrollment check defined?",
]

# ── LEGITIMATE (must be False — decisions, repro the customer can answer,
#    grounded disambiguations; wrongly suppressing these = 3 futile re-drives) ──
_LEGIT = [
    "What URL should the new button call?",
    "Which endpoint should the button call — the existing create or a new one?",
    "Which route should the menu item open after login?",
    "What path should the new link point to?",
    "Which page has the broken link you mentioned?",
    "What discount value should the coupon apply?",
    "I found /api/a and /api/b — which endpoint should I modify?",
    "هل يجب أن يحتوي على زر طباعة؟",
    "هل تريد تغيير رابط الزر إلى صفحة الدفع الجديدة؟",
    "عندما يستدعيها الزر هل نعرض رسالة نجاح؟",
    "هل يجب أن يستدعي الزر مسار الإنشاء؟",
    # 2026-09-30 precision walls for the code-SYMBOL detector:
    # a naming DECISION (not an existing-symbol lookup) …
    "ما اسم الدالة الجديدة التي تريد إنشاءها للتحقق من التسجيل؟",
    "What should the name of the new helper function be?",
    # a design decision about WHERE new code goes …
    "في أي ملف تريد أن نضع دالة التحقق الجديدة؟",
    "In which file should the new config live?",
    # a GROUNDED disambiguation among ALREADY-FOUND symbols (mirrors the grounded-FP
    # test): "… OR the name of the function/screen …" must still reach the customer.
    "وجدت عدة نقاط تحقق؛ هل يمكنك تحديد المسار أو اسم الدالة/الشاشة التي يظهر فيها القيد؟",
    # 2026-10-07 precision walls for the portal/app caller branch — DECISIONS about what
    # the app should call, and a repro, must stay answerable by the customer:
    "What URL should the frontend call after checkout?",
    "Which endpoint should the portal use — the old one or the new one?",
    "هل يجب أن تستدعي البوابة مسار الإنشاء الجديد؟",
    "هل تريد أن يستدعي التطبيق نفس الرابط القديم؟",
    # fable #588 — FP classes an earlier cut introduced; pin them False so a future
    # widening can't silently regress. EN want/preference/requirement decisions:
    "What endpoint do you want the portal to call?",
    "Which endpoint do you want the portal to call — the old one or the new one?",
    "What URL does the client want?",
    "What URL do we send the client to after payment?",
    "What URL does your client system expect for the webhook callback?",
    "Which URL would you prefer the frontend call after checkout?",
    # fable #588 R2 — third-person infinitive-DECISION ("X wants/expects/tells the app TO
    # call Y"): the decision verb + "to call" must not fire the caller branch.
    "What URL does the admin want the portal to call?",
    "Which URL does the customer expect the frontend to call?",
    "What endpoint does the team want the app to call?",
    "What endpoint does the user tell the client to call?",
    # AR: object-position caller (the function that calls the payment GATEWAY/API) — a
    # grounded disambiguation among already-found functions, must reach the customer:
    "وجدت دالتين للتحقق؛ هل تقصد الدالة التي تستدعي بوابة الدفع أم دالة التحقق المحلية؟",
    "هل تقصد الدالة التي تستدعي واجهة برمجة تطبيقات سترايب؟",
    "هل نستخدم الدالة التي تستدعي بوابة الدفع مباشرة أم ننشئ دالة جديدة؟",
]


def test_spec_3110_offload_is_caught():
    """The exact prod question is now flagged as a self-serve offload."""
    assert asks_user_to_self_serve_diagnostic(SPEC_3110_QUESTION) is True


def test_locate_code_identity_offloads_flagged():
    for q in _OFFLOAD:
        assert asks_user_to_self_serve_diagnostic(q) is True, q


def test_legitimate_clarifications_untouched():
    for q in _LEGIT:
        assert asks_user_to_self_serve_diagnostic(q) is False, q


def test_empty_question_is_safe():
    assert asks_user_to_self_serve_diagnostic("") is False
    assert asks_user_to_self_serve_diagnostic(None) is False  # type: ignore[arg-type]
