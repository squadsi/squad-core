"""planner_readfirst_trigger — recognise a RETRYABLE "read the source first"
planner block, so the read-source recovery pass fires for the whole class of
phrasings the planner actually emits (not just the literal word "missing").

SISA 2026-09-07 (spec_14216a0e16a54638, Example): the planner ran 14 rounds
and TERMINALLY blocked with:

    "I could not read the order update implementation during this pass, so I
     cannot produce a verified change without risking incorrect edits. The
     next pass must inspect the code directly before patching."

Two independent gaps made that terminal instead of recovered:

  1. `_plan_milestone`'s read-source recovery only fired when the blocked
     reason contained the substring "missing" — this phrasing ("could not
     read … must inspect the code directly") never matched, so the recovery
     that "recovers ~80% of these cases" never even ran.
  2. The block arrived via the `submit_plan` tool (JSON output), so
     `_detect_planner_marker` returned blocked=False and the reason lived in
     the machine_plan's ANCHORED `BLOCKED:` line (customer_summary), NOT the
     raw first-line marker. Production logs confirm seam 2 fired:
     "empty plan + anchored BLOCKED in customer_summary → reclassified as
      BLOCKED (skip PLAN_REPAIR)".

`_BLOCKED_PHRASES` in spec_pipeline is DELIBERATELY narrow — it names EXTERNAL
blockers the planner cannot clear by trying harder (out-of-repo, credentials,
manual action), and its own comment says the "couldn't localize it" class
SHOULD be retried, not surfaced terminal. This module supplies exactly that
retry signal for BOTH seams, WITHOUT touching what counts as blocked or the
recovery mechanism itself. Worst case on a false match is ONE extra bounded,
non-recursive planner pass — the recovery re-blocks honestly if the file
truly does not exist after searching.

Pure + data-only; the two spec_pipeline helpers it needs (`_parse_plan_json`,
`_plan_declares_blocked_anchored`) are INJECTED so this stays decoupled and
unit-testable.

SISA 2026-09-08 (spec_620a8b8f / spec_66e50380 / spec_aa934e93, Example
national-day pricing): #460's list still missed the planner's real phrasings —
"could not INSPECT …", "investigation ROUNDS were EXHAUSTED before any source
could be read", and the Arabic "قراءة الكود" — so this recovery kept not firing.
The list is widened again below (inspect / investigation-exhaustion / Arabic
families). ESCALATION (human-owned, out of this module's scope): recovering the
block is a NET, not the root. The root is that the FIRST planner pass burns all
~14 investigation rounds with ZERO file reads ("code locations were not
available in the provided analysis"), i.e. context-assembly / investigation-loop
ordering upstream. The durable fix is a STRUCTURAL, language-independent signal
at the call site — `rounds == budget AND blocked` (the round count is already
banked into `planning_budget` at spec_pipeline.py) — instead of forever growing
this substring list. That is a call-site change in a frozen god-file and belongs
to a human cycle, not to SISA's bounded self-fix lane.
"""
from __future__ import annotations

from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_readfirst")

# Phrases the planner uses to say "I did NOT read the source and need to before
# I can safely plan." Matched case-insensitively as substrings. "missing" is
# kept FIRST so this predicate is a strict SUPERSET of the prior
# `"missing" in reason` gate (zero regression on cases that already recovered).
# Deliberately EXCLUDES external-blocker phrasing ("requires access to",
# "outside the repo", "needs credentials") — those name blockers a read-first
# re-prompt cannot clear, which the recovery pass is not for.
_READ_FIRST_PHRASES: tuple[str, ...] = (
    "missing",
    "could not read", "couldn't read", "cannot read", "can't read",
    "can not read", "did not read", "didn't read", "unable to read",
    "have not read", "haven't read", "not able to read",
    "was not able to read", "without reading", "failed to read",
    "need to read", "needs to read", "have to read",
    "read the source", "read the implementation", "read the actual",
    "read the code", "read the file", "read the relevant",
    "inspect the code", "inspect the source", "inspect the implementation",
    "must inspect", "need to inspect", "did not inspect",
    "have not inspected", "look at the source", "look at the implementation",
    "look at the code", "have not seen the implementation",
    "haven't seen the implementation", "review the source",
    # ── SISA 2026-09-08: three phrasing families the planner ACTUALLY emitted
    # on the Example national-day / payrequestoffers pricing specs, none of
    # which matched the list above, so #460's read-first recovery never fired
    # and the specs blocked TERMINALLY (state=failed):
    #   • spec_620a8b8f (POST-#460, 09-08 10:29Z): "I could not INSPECT the
    #     payment-request pricing logic … the investigation BUDGET is exhausted"
    #   • spec_66e50380 (09-07 23:40Z): "Investigation ROUNDS were EXHAUSTED
    #     BEFORE ANY SOURCE file could be read …"
    #   • spec_aa934e93 (POST-#460, 09-08 08:45Z, Arabic): "… استُنفدت قبل
    #     قراءة الكود" (rounds exhausted before READING THE CODE)
    #
    # (a) INSPECT family — symmetric with the "read" family already above; the
    #     planner uses "could not inspect" as freely as "could not read".
    "could not inspect", "couldn't inspect", "cannot inspect", "can't inspect",
    "can not inspect", "unable to inspect", "was not able to inspect",
    "not able to inspect", "haven't inspected", "failed to inspect",
    "without inspecting",
    # (b) INVESTIGATION-EXHAUSTION family — a block that says the planner ran
    #     out of its INVESTIGATION rounds/budget is BY DEFINITION a retryable
    #     read-first gap (a fresh pass with a read-first directive gets fresh
    #     rounds), NOT an external blocker. Kept scoped to "investigation" /
    #     "rounds" / "source" wording so a customer/cost/infra-budget narrative
    #     ("Stripe budget is exhausted; needs manual top-up") does NOT match
    #     (fable review 2026-09-08: dropped bare "budget exhausted"/"before
    #     reading" for exactly that external-block collision).
    "investigation budget", "investigation rounds",
    "rounds were exhausted", "rounds exhausted",
    "ran out of rounds", "ran out of investigation",
    "exhausted before", "before any source", "source file could be read",
    # (c) ARABIC read-source family — this customer writes Arabic and the
    #     planner echoes it; the codebase already substring-matches Arabic
    #     planner phrasings (_plan_declares_no_changes matches "بالفعل"). Scoped
    #     to "reading the <code/file/source>" — the unambiguous read-first
    #     signal. (Parity caveat, same as the English "read the code" already
    #     above: an Arabic block that says it acted AFTER reading — "بعد قراءة
    #     الكود …" — also matches; worst case is one bounded extra pass that
    #     re-blocks honestly, identical to the English behavior shipped in #460.)
    "قراءة الكود", "قراءة الملف", "قراءة المصدر", "قراءة الشيفرة",
)


def needs_read_first_recovery(blocked_reason: str) -> bool:
    """True when a planner BLOCKED reason is a RETRYABLE "read the source first"
    context gap (recover with a read-first re-prompt) rather than a genuine
    terminal / external block. Pure; never raises."""
    blob = (blocked_reason or "").lower()
    if not blob:
        return False
    return any(p in blob for p in _READ_FIRST_PHRASES)


def readfirst_block_reason(
    marker: dict,
    plan_text: str,
    *,
    parse_plan_json: Callable[[str], Optional[dict]],
    anchored_reason: Callable[[dict], str],
) -> str:
    """The effective planner block reason to test for read-first recovery,
    resolved across BOTH seams:

      • raw first-line marker  → ``marker["blocked_reason"]`` (the legacy path)
      • submit_plan JSON       → the ANCHORED ``BLOCKED:`` reason parsed out of
        the machine_plan prose (customer_summary / executor_brief), which the
        raw marker cannot see (its first line is ``{``).

    Returns "" when neither seam carries a block. ``parse_plan_json`` and
    ``anchored_reason`` are injected (they live in spec_pipeline) so this stays
    pure + unit-testable. Never raises."""
    if not isinstance(marker, dict):
        marker = {}
    if marker.get("blocked"):
        return str(marker.get("blocked_reason") or "")
    try:
        obj = parse_plan_json(plan_text or "")
        if isinstance(obj, dict):
            return str(anchored_reason(obj) or "")
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "readfirst_block_reason parse failed (non-fatal): %s: %s",
            type(exc).__name__, str(exc)[:160],
        )
    return ""


# The analysis QUALITY GATE (unified.run_unified_analysis GATE 1 →
# v2.gates.validate_analysis) rejects a planning run that produced a refusal /
# low-substance output ("no investigation performed, only guessed unverified
# file paths, no concrete fix") by returning ok=False with the reason on
# `result.error` prefixed "Analysis blocked:" — and a refusal FREE-TEXT analysis
# that carries NO `BLOCKED:` marker and is not submit_plan JSON. So
# `readfirst_block_reason` (marker + anchored-JSON seams) yields "" and the whole
# read-first recovery is skipped, INCLUDING the structural zero_exposure net
# (which returns "" the moment the block reason is empty). A zero-read milestone
# then hard-fails as analyzer_gate_blocked with no bounded retry, while a sibling
# milestone of the SAME spec recovered (SISA 2026-09-17, spec_bee4f091:
# certificate-list trainees). This surfaces the gate error as the effective block
# reason so the EXISTING structural nets can judge it — matching the module's
# whole premise (a block is only defensible on read source).
_GATE_BLOCK_PREFIX = "analysis blocked"


def gate_block_fallback_reason(
    rf_reason: str, *, result_ok: bool, result_error: str
) -> str:
    """The effective read-first block reason, falling back to a failed planning
    run's analysis-GATE error when the marker/anchored seams found none.

    Returns ``rf_reason`` UNCHANGED when it is already non-empty (marker or
    anchored block present) or when the run did NOT fail (``result_ok`` True).
    Only when ``rf_reason`` is empty AND ``result_ok`` is False AND
    ``result_error`` is the analysis quality-gate rejection (case-insensitively
    prefixed "Analysis blocked:") does it return ``result_error`` — so the
    recovery decision can see a gate-blocked, zero-read refusal it otherwise
    never consults. Provider/infra errors ("planner chain exhausted", "no
    output") do NOT match the prefix and are left to the normal failure path.
    The caller still re-tests the returned reason for an EXTERNAL blocker
    (``_plan_declares_blocked``), so a gate rejection naming an external cause is
    still excluded from recovery downstream. Pure; never raises."""
    if rf_reason:
        return rf_reason
    if result_ok:
        return ""
    err = (result_error or "").strip()
    if err.lower().startswith(_GATE_BLOCK_PREFIX):
        return err
    return ""


__all__ = [
    "needs_read_first_recovery",
    "readfirst_block_reason",
    "gate_block_fallback_reason",
]
