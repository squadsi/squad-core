"""test_planner_readfirst_exhaustion — the SISA 2026-09-08 widening of the
planner read-first recovery trigger.

Defect: three Example "national-day bundle / payrequestoffers pricing" specs
FAILED because the planner exhausted all ~14 investigation rounds WITHOUT
reading source, then TERMINALLY blocked. #460 widened `_READ_FIRST_PHRASES`,
but the phrasings these specs actually emitted still did not match it, so the
read-source recovery pass never fired and the specs surfaced as state=failed:

  1. spec_620a8b8f (POST-#460, 2026-09-08 10:29Z):
     "I could not inspect the payment-request pricing logic because the relevant
      code locations were not available in the provided analysis and the
      investigation budget is exhausted. …"
  2. spec_66e50380 (2026-09-07 23:40Z):
     "Investigation rounds were exhausted before any source file could be read,
      so the exact pricing logic … has not been located or verified yet …"
  3. spec_aa934e93 (POST-#460, 2026-09-08 08:45Z, Arabic):
     "… وجولات الفحص المتاحة استُنفدت قبل قراءة الكود …"

RED→GREEN: against the pre-fix tuple none of the three verbatim reasons match
`needs_read_first_recovery` (RED — recovery never fires → terminal block); at
HEAD all three match (GREEN — recovery pass fires). The external/terminal
blocks (English AND Arabic) must still NOT trigger — the widening is a strict
superset over the retryable class only, never over external blockers.
"""
from __future__ import annotations

from v2.agents.planner_readfirst_trigger import needs_read_first_recovery

# ── verbatim blocked reasons from the three failing specs' milestone data ──
_R_620A8B8F = (
    "I could not inspect the payment-request pricing logic because the relevant "
    "code locations were not available in the provided analysis and the "
    "investigation budget is exhausted. I will not guess exact edits to the "
    "payment calculation."
)
_R_66E50380 = (
    "Investigation rounds were exhausted before any source file could be read, "
    "so the exact pricing logic causing the free-course bug for this "
    "offer/bundle combination has not been located or verified yet — proposing "
    "a fix now risks changing the wrong logic."
)
_R_AA934E93 = (
    "تعذّر إعداد خطة تعديل دقيقة لأن التحليل الأولي لم يتضمن الملف والسطور "
    "والكود الفعلي لخدمة تسعير العروض، وجولات الفحص المتاحة استُنفدت قبل قراءة "
    "الكود. لا يمكن تخمين التعديلات دون خطر كسر حساب الأسعار."
)


def test_three_failing_specs_now_trigger_recovery():
    for reason in (_R_620A8B8F, _R_66E50380, _R_AA934E93):
        # None contains the legacy "missing" gate word.
        assert "missing" not in reason.lower()
        assert needs_read_first_recovery(reason) is True, reason


def test_inspect_family_triggers():
    for reason in (
        "I could not inspect the pricing service in this pass.",
        "Unable to inspect the implementation before planning.",
        "Cannot inspect the controller; blocked without inspecting the code.",
        "Failed to inspect the offer module during investigation.",
    ):
        assert needs_read_first_recovery(reason) is True, reason


def test_investigation_exhaustion_family_triggers():
    for reason in (
        "The investigation budget is exhausted before I located the file.",
        "Investigation rounds were exhausted before any source file could be read.",
        "I ran out of investigation rounds and never opened the source.",
        "Rounds exhausted; the relevant source file could be read only next pass.",
    ):
        assert needs_read_first_recovery(reason) is True, reason


def test_arabic_read_source_family_triggers():
    for reason in (
        "استُنفدت الجولات قبل قراءة الكود المصدري.",   # before reading the code
        "لم أتمكن من قراءة الملف الفعلي للخدمة.",       # could not read the file
        "الخطة تتطلب قراءة المصدر أولاً.",              # requires reading the source
    ):
        assert needs_read_first_recovery(reason) is True, reason


# ── regression: EXTERNAL / terminal blocks must still NOT trigger ─────────
def test_english_external_blocks_do_not_trigger():
    # A re-prompt cannot clear these — they must stay terminal.
    for reason in (
        "This requires access to an external dashboard.",
        "Needs manual intervention outside the codebase.",
        "The Stripe test budget is exhausted; needs a manual top-up.",
        "Requires infrastructure that is not part of this repository.",
        "Credentials must be provisioned before reading the production DB.",
        "",
    ):
        assert needs_read_first_recovery(reason) is False, reason


def test_arabic_external_block_does_not_trigger():
    # An Arabic external block with NO read-the-code phrasing stays terminal.
    reason = (
        "تتطلب هذه المهمة صلاحيات وصول خارجية خارج المستودع ولا يمكن إنجازها "
        "ضمن الشيفرة."  # requires external access outside the repo; not doable in code
    )
    assert needs_read_first_recovery(reason) is False, reason
