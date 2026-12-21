"""test_planner_locate_data_model_clarification — 2026-09-29.

alex spec_1ea0674fdbb94e81 (Aya's certificate bug, Backend v1 todo 2/3): the
planner localized the bug (the manual issuance paths check only DIRECT course
enrollment) but then asked the non-technical customer «أين يُخزَّن تسجيل الدبلوم
أو أين توجد الدالة المصحّحة» — a DATA-MODEL / schema locate it does itself with
search_codebase (the answer was MAS_TRA_Courses + the B2BService fan-out — all
indexed). #566's `_LOCATE_CODE_IDENTITY` catches the button→endpoint/page offload
but NOT this "where is <concept> STORED / which table|function holds it" variant.

`asks_user_to_self_serve_diagnostic` now folds in `_LOCATE_DATA_MODEL`. These
tests pin the exact prod question + the offload family, and — critically — a
`_LEGIT` set (design DECISIONS, business questions, repro, answerable identity)
that must stay untouched: wrongly suppressing those turns a needed clarification
into a futile re-drive (the 2026-07-03 "ليش صاير يسأل كتير" precision bar).
"""
from __future__ import annotations

from v2.agents.clarification_guard import asks_user_to_self_serve_diagnostic as guard

SPEC_1EA0_QUESTION = (
    "أين يوجد منطق \"التحقق المصحّح من التسجيل\" الذي يجب أن يعتمد عليه مساري "
    "الإصدار اليدوي (هل هو دالة موجودة سابقًا، أم يجب اعتماد تسجيل الدبلوم في "
    "جدول تسجيل المنهج/الدبلوم إلى جانب تسجيل الدورة المباشر)؟ ... لم أستطع "
    "تأكيد أين يُخزَّن تسجيل الدبلوم أو أين توجد الدالة المصحّحة، فلم أخمّن الكود."
)

# OFFLOAD — a data-model / schema / function locate the agent resolves itself
# (search_codebase / find_files). Must be flagged so the wiring re-searches.
_OFFLOAD = [
    SPEC_1EA0_QUESTION,
    "أين يُخزَّن تسجيل الدبلوم؟",
    "أين توجد الدالة المصحّحة للتحقق من التسجيل؟",
    "Where is the enrollment record stored in the code?",
    "Which table stores the diploma enrollment?",
    "where is the corrected verification function implemented?",
]

# LEGIT — design DECISIONS, business intent, repro, answerable identity. These
# are the customer's to answer; suppressing them = a wrong re-drive.
_LEGIT = [
    "هل يجب اعتماد تسجيل الدبلوم إلى جانب تسجيل الدورة، أم الدورة فقط؟",
    "أين يجب أن يُخزَّن تسجيل الدبلوم برأيك؟",
    "Where should we store the diploma enrollment — a new table or the existing one?",
    "Which behavior do you want when a diploma learner has no direct enrollment?",
    "Where do users see the 'User Not Enrolled' message?",
    "ما اسم الدبلوم الذي يظهر فيه الخطأ؟",
    "هل تريد أن يشمل الإصلاح الشهادات القديمة أيضاً؟",
]


def test_spec_1ea0_datamodel_offload_is_caught():
    """The exact prod question is now flagged as a self-serve data-model offload."""
    assert guard(SPEC_1EA0_QUESTION) is True


def test_datamodel_offloads_flagged():
    for q in _OFFLOAD:
        assert guard(q) is True, f"should be flagged as offload: {q[:60]}"


def test_legit_clarifications_untouched():
    for q in _LEGIT:
        assert guard(q) is False, f"must NOT be suppressed (legit): {q[:60]}"


def test_empty_question_is_safe():
    assert guard("") is False
