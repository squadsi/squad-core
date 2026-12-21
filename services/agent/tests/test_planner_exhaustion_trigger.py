"""test_planner_exhaustion_trigger — the SISA 2026-09-09 STRUCTURAL companion to
the planner read-first recovery.

Defect (owner=planner): four Example `payrequestoffers` / national-day pricing
specs FAILED terminally because the planner burned (nearly) its whole per-pass
round budget (13–14 of a 14-round cap) and then blocked WITHOUT reading source.
The existing recovery fires only when the block WORDING matches a substring
allowlist — but two brand-new phrasings slipped past it within a DAY of the
prior #460 fix (that is why #462 had to add more phrases). A text allowlist can
never be complete.

This module fires the SAME one-shot recovery on the STRUCTURAL signal: a
non-external block that consumed the round budget is read-first thrash,
retryable regardless of wording. The engine's late-stage pressure nudge fires
at 0.8× the cap (≈ round 11 of 14) and tells the planner "STOP investigating …
Do not start new file reads", which is exactly what drives these blocks to land
at rounds 12–14 with zero reads → the exhaustion window is `rounds >= cap - 2`.

RED→GREEN: against the parent (no structural trigger; recovery only on a phrase
match) each of the four verbatim reasons at rounds=14 with `text_match=False`
yields NO recovery → the spec surfaces `state=failed`. At HEAD the structural
trigger returns "exhaustion" → the recovery pass fires. External / terminal
blocks and low-round blocks must still NOT trigger.
"""
from __future__ import annotations

from v2.agents.planner_exhaustion_trigger import (
    is_budget_exhaustion_block,
    readfirst_recovery_trigger,
)

_CAP = 14  # planning per-pass round cap (stage_rounds.get("planning"), default 14)

# ── verbatim blocked reasons from the four failing specs' milestone data ──
_R_620A8B8F = (
    "I could not inspect the payment-request pricing logic because the relevant "
    "code locations were not available in the provided analysis and the "
    "investigation budget is exhausted. I will not guess exact edits."
)
_R_66E50380 = (
    "Investigation rounds were exhausted before any source file could be read, "
    "so the exact pricing logic causing the free-course bug for this "
    "offer/bundle combination has not been located or verified yet."
)
_R_14216A0E = (
    "I could not read the order update implementation during this pass, so I "
    "cannot produce a verified change without risking incorrect edits. The next "
    "pass must inspect the code directly before patching."
)
_R_AA934E93 = (
    "تعذّر إعداد خطة تعديل دقيقة لأن التحليل الأولي لم يتضمن الملف والسطور "
    "والكود الفعلي لخدمة تسعير العروض، وجولات الفحص المتاحة استُنفدت قبل قراءة "
    "الكود. لا يمكن تخمين التعديلات دون خطر كسر حساب الأسعار."
)
_FOUR = (_R_620A8B8F, _R_66E50380, _R_14216A0E, _R_AA934E93)


# ── the numeric decision (pure; planning_cap injected) ────────────────────
def test_exhaustion_window_is_cap_minus_two():
    # cap == 14 → the recovery fires from round 12 (the pressure-nudge tail).
    assert is_budget_exhaustion_block(11, False, planning_cap=_CAP) is False
    for r in (12, 13, 14):
        assert is_budget_exhaustion_block(r, False, planning_cap=_CAP) is True, r


def test_low_round_block_does_not_trigger():
    # An EARLY block is far more likely a genuine external/terminal refusal
    # than read-first thrash — leave it terminal.
    assert is_budget_exhaustion_block(5, False, planning_cap=_CAP) is False


def test_external_block_never_triggers_even_at_full_exhaustion():
    # A re-read pass can never clear an external blocker, no matter the rounds.
    assert is_budget_exhaustion_block(14, True, planning_cap=_CAP) is False


def test_cap_fallback_when_no_cap_injected():
    # With no injected cap and no live flag store, the default cap (14) holds,
    # so the window is still >= 12 — behaviour-identical to the historical cap.
    assert is_budget_exhaustion_block(12, False) is True
    assert is_budget_exhaustion_block(11, False) is False


# ── the trigger selector (RED at parent → GREEN at HEAD) ──────────────────
def test_four_failing_specs_now_recover_via_exhaustion():
    # text_match=False simulates the parent's phrase-allowlist MISS; the four
    # real reasons must nonetheless fire the recovery on the structural signal.
    for reason in _FOUR:
        assert (
            readfirst_recovery_trigger(
                reason,
                rounds_used=14,
                text_match=False,
                is_external_block=False,
                planning_cap=_CAP,
            )
            == "exhaustion"
        ), reason


def test_text_match_still_wins_and_is_labelled_text():
    # When the wording DOES match, the cheaper/more-specific text signal is
    # reported so text-vs-exhaustion fire-rates stay measurable.
    assert (
        readfirst_recovery_trigger(
            _R_620A8B8F, rounds_used=14, text_match=True,
            is_external_block=False, planning_cap=_CAP,
        )
        == "text"
    )


def test_no_block_never_recovers():
    assert readfirst_recovery_trigger(
        "", rounds_used=14, text_match=False,
        is_external_block=False, planning_cap=_CAP,
    ) == ""


def test_external_reason_never_recovers():
    assert readfirst_recovery_trigger(
        "requires access to an external dashboard",
        rounds_used=14, text_match=False, is_external_block=True,
        planning_cap=_CAP,
    ) == ""


def test_low_rounds_no_text_no_recovery():
    assert readfirst_recovery_trigger(
        _R_66E50380, rounds_used=5, text_match=False,
        is_external_block=False, planning_cap=_CAP,
    ) == ""


# ── zero_exposure: the wording+round-independent net (2026-09-14) ──────────
# Defect (spec_75851215b9984f3a, Example certificate-download → partial): the
# planner BLOCKED the frontend milestone EARLY (low rounds) having opened ZERO
# source, phrasing it novelly so BOTH the phrase allowlist AND the exhaustion
# window (rounds far below cap-2) missed it. A non-external block with zero code
# exposure is blind by definition and must recover.
#
# This wording is the incident quote with the "have not read <file>" clause
# dropped — that clause hits the read-first allowlist ("have not read"), so
# keeping it would make text_match=True at the call site and prove nothing new.
# This variant genuinely MISSES the allowlist (asserted below), so only the
# structural zero-exposure signal can catch it.
_R_BLIND_NO_MARKER = (
    "I was cut off before making any tool calls in this session, so I cannot "
    "name the exact endpoint without fabricating. I am not willing to guess."
)


def test_early_zero_read_block_recovers_via_zero_exposure():
    # Call-site-faithful: the REAL phrase predicate must MISS this wording (else
    # the legacy 'text' net would already fire and this proves nothing) …
    from v2.agents.planner_readfirst_trigger import needs_read_first_recovery
    _text_match = needs_read_first_recovery(_R_BLIND_NO_MARKER)
    assert _text_match is False, "wording must miss the allowlist to prove the new net"
    # … and the exhaustion window also misses (rounds far below cap-2). RED at
    # parent (no code_exposure param → returns "") — GREEN here via zero_exposure.
    assert (
        readfirst_recovery_trigger(
            _R_BLIND_NO_MARKER, rounds_used=2, text_match=_text_match,
            is_external_block=False, planning_cap=_CAP, code_exposure=0,
        )
        == "zero_exposure"
    )


def test_zero_exposure_fires_regardless_of_rounds():
    # The whole point: it does NOT wait for the exhaustion window.
    for r in (0, 1, 5, 11):
        assert (
            readfirst_recovery_trigger(
                _R_66E50380, rounds_used=r, text_match=False,
                is_external_block=False, planning_cap=_CAP, code_exposure=0,
            )
            == "zero_exposure"
        ), r


def test_nonzero_exposure_does_not_fire_zero_exposure():
    # The planner DID open source (>=1 real read) — a block here is not blind,
    # so the structural exposure net must stay silent (falls to "" at low rounds).
    assert (
        readfirst_recovery_trigger(
            _R_BLIND_NO_MARKER, rounds_used=2, text_match=False,
            is_external_block=False, planning_cap=_CAP, code_exposure=3,
        )
        == ""
    )


def test_external_block_with_zero_exposure_stays_suppressed():
    # A genuine external blocker legitimately needs no source read — recovery
    # can never clear it, so zero exposure must NOT force a pointless re-plan.
    assert (
        readfirst_recovery_trigger(
            "requires access to an external dashboard",
            rounds_used=2, text_match=False, is_external_block=True,
            planning_cap=_CAP, code_exposure=0,
        )
        == ""
    )


def test_code_exposure_none_is_backward_compatible():
    # Legacy/error results carry no exposure signal → old behaviour exactly
    # (a low-round non-external block with no text match does not recover).
    assert (
        readfirst_recovery_trigger(
            _R_BLIND_NO_MARKER, rounds_used=2, text_match=False,
            is_external_block=False, planning_cap=_CAP, code_exposure=None,
        )
        == ""
    )


def test_existing_nets_are_reported_before_zero_exposure():
    # When an older net also applies, it is reported (measurability): text wins
    # first, then exhaustion — so "zero_exposure" == "the new net was needed".
    assert (
        readfirst_recovery_trigger(
            _R_66E50380, rounds_used=2, text_match=True,
            is_external_block=False, planning_cap=_CAP, code_exposure=0,
        )
        == "text"
    )
    assert (
        readfirst_recovery_trigger(
            _R_66E50380, rounds_used=14, text_match=False,
            is_external_block=False, planning_cap=_CAP, code_exposure=0,
        )
        == "exhaustion"
    )


def test_no_block_with_zero_exposure_never_recovers():
    # zero exposure alone is not a defect — a SUCCESSFUL plan grounded purely via
    # atlas-in-prompt could read 0 via the counted tools; recovery only ever
    # fires when there IS a block reason to recover from.
    assert (
        readfirst_recovery_trigger(
            "", rounds_used=2, text_match=False,
            is_external_block=False, planning_cap=_CAP, code_exposure=0,
        )
        == ""
    )


# ── seam proof: the REAL external predicate must NOT flag these reasons ────
# (the call site suppresses the structural trigger on external blockers; if the
# predicate wrongly matched a read-first reason, the fix would be a no-op).
def test_real_external_predicate_does_not_suppress_the_four_reasons():
    from v2.orchestration.spec_pipeline import _plan_declares_blocked
    for reason in _FOUR:
        assert _plan_declares_blocked({"blocked_reason": reason}) is False, reason
    # …but a genuine external blocker IS flagged (so recovery stays suppressed).
    assert _plan_declares_blocked(
        {"blocked_reason": "This requires access to an external dashboard."}
    ) is True
