"""planner_exhaustion_trigger — a STRUCTURAL, phrasing-independent companion to
the read-first recovery pass.

SISA 2026-09-09: four Example `payrequestoffers` / national-day pricing specs
FAILED terminally because the planner burned its WHOLE per-pass round budget
(13–14 of a 14-round cap) and then blocked **without having read a single
source file** — e.g. spec_620a8b8f ("could not inspect the payment-request
pricing logic … the investigation budget is exhausted"), spec_66e50380
("Investigation rounds were exhausted before any source file could be read"),
spec_aa934e93 (Arabic: "rounds exhausted before reading the code").

The existing recovery (spec_pipeline `_plan_milestone`) fires ONLY when the
block WORDING matches a substring allowlist (`_READ_FIRST_PHRASES` in
`planner_readfirst_trigger`). That allowlist is structurally impossible to keep
complete: two brand-new phrasings slipped past it within ONE DAY of the prior
#460 fix (that is the entire reason PR #462 had to add MORE phrases). A text
allowlist can only ever chase the wording after a customer has already failed.

This module supplies the SIGNAL the allowlist cannot: a block that consumed
(nearly) the whole per-pass round budget and is NOT a genuine external blocker
is read-first *thrash* — the planner searched without converging — and is
retryable with ONE read-first recovery pass regardless of how it phrased the
block. The engine's own late-stage pressure nudge fires at 0.8× the cap
(`unified.py`: `int(max_rounds * 0.8)` ≈ round 11 of 14) and explicitly tells
the planner "STOP investigating … Do not start new file reads", which is
precisely what pushes these blocks to land at rounds 12–14 with zero reads.
So the exhaustion window is `rounds_used >= cap - 2` (12 when cap == 14).

This is a SAFETY NET, not the root cure: the upstream defect is the first pass
spending 14 rounds without reading source at all (owner=planner, lives in
`v2/agents/unified.py`, in-scope for a follow-on cycle). Here we only make the
EXISTING one-shot recovery fire on the structural signal too — worst case is
ONE extra bounded, non-recursive planner pass on a spec that was otherwise
going to fail terminally; it re-blocks honestly if the file truly does not
exist after searching.

Pure w.r.t. its arguments (the planning cap and the external-blocker verdict
are INJECTED / resolved best-effort) so the numeric decision is unit-testable
in isolation. Never raises into the pipeline.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_exhaustion")

# Historical planning per-pass round cap (env SQ_PLANNER_MAX_ROUNDS / ops
# `stage_rounds.get("planning")`). Used only as the fallback when the live
# resolver is unavailable — behaviour-identical to the default.
_DEFAULT_PLANNING_CAP = 14


def _planning_cap() -> int:
    """Live per-pass planning round cap (ops-tunable), or the historical default.
    Never raises."""
    try:
        from v2 import stage_rounds  # noqa: PLC0415
        v = stage_rounds.get("planning")
        return int(v) if v else _DEFAULT_PLANNING_CAP
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "planning cap resolve failed, using default %d: %s: %s",
            _DEFAULT_PLANNING_CAP, type(exc).__name__, str(exc)[:160],
        )
        return _DEFAULT_PLANNING_CAP


def is_budget_exhaustion_block(
    rounds_used: int,
    is_external_block: bool,
    *,
    planning_cap: Optional[int] = None,
) -> bool:
    """True when a NON-external planner block consumed (nearly) the whole
    per-pass round budget → read-first thrash, retry regardless of the block's
    WORDING.

    A genuine external blocker (missing credentials / out-of-repo / manual
    action) can never be cleared by re-reading source, so it is excluded — the
    caller passes that verdict in. `planning_cap` is injectable so the numeric
    threshold is unit-testable without the flag store. Never raises."""
    if is_external_block:
        return False
    cap = planning_cap if (planning_cap and planning_cap > 0) else _planning_cap()
    if cap <= 0:
        cap = _DEFAULT_PLANNING_CAP
    return int(rounds_used or 0) >= max(1, cap - 2)


def readfirst_recovery_trigger(
    rf_reason: str,
    *,
    rounds_used: int,
    text_match: bool,
    is_external_block: bool,
    planning_cap: Optional[int] = None,
    code_exposure: Optional[int] = None,
) -> str:
    """Which signal (if any) should fire the read-first recovery pass:

      • ``"text"``          — the block WORDING matched the read-first allowlist
                              (legacy path; unchanged behaviour),
      • ``"exhaustion"``    — STRUCTURAL: a budget-exhausted, non-external block,
      • ``"zero_exposure"`` — STRUCTURAL, wording- AND round-independent: a
                              non-external block where the planner opened ZERO
                              source files (``code_exposure == 0``),
      • ``""``              — do not recover.

    `rf_reason` empty ⇒ there is no block at all ⇒ never recover.

    ``zero_exposure`` is the deepest net and closes the class the other two
    cannot: the earlier signals only fire on a matching PHRASE or a block that
    burned (nearly) the whole round budget, so an EARLY give-up that read
    nothing and phrased it novelly (real: spec_75851215 — "I was cut off before
    making any tool calls … not willing to guess", a block at low rounds with
    zero reads) slipped past BOTH. A block is only defensible on read source; a
    NON-external block with zero code exposure is by definition blind and must
    be retried with a read-first directive regardless of wording or round count.
    Scope (be precise — this is a BACKSTOP, not the whole net): it fires only
    when there IS a resolvable block reason (`rf_reason` non-empty — a first-line
    `BLOCKED:` marker or an anchored `BLOCKED:` in a submit_plan JSON), so it
    closes the BLIND-SUBMIT_PLAN / anchored-block class that the engine-seam
    ``should_force_read_on_conclude`` deliberately EXEMPTS (it skips the
    submit_plan path). A marker-less FREE-TEXT blind give-up (zero tool calls, no
    parseable reason — the literal spec_75851215 shape) has no `rf_reason` here
    and is the ENGINE seam's job, not this one. The two layers are complementary:
    engine prevents free-text blind conclusions in-loop; this recovers blind
    blocks that still reach pipeline finalization.

    Order: ``text`` then ``exhaustion`` then ``zero_exposure`` — so the
    structural exposure signal is reported ONLY when it caught a case the
    existing nets missed, keeping "was the new net actually needed?" measurable.
    Genuine external blockers are excluded (re-reading can't clear them).
    ``code_exposure=None`` ⇒ signal unavailable ⇒ old behaviour. Never raises."""
    if not rf_reason:
        return ""
    if text_match:
        return "text"
    if is_budget_exhaustion_block(
        rounds_used, is_external_block, planning_cap=planning_cap
    ):
        return "exhaustion"
    if (
        code_exposure is not None
        and int(code_exposure) <= 0
        and not is_external_block
    ):
        return "zero_exposure"
    return ""


def persist_trigger(milestone_id: str, trigger: str) -> None:
    """Best-effort record of WHICH signal fired the recovery, merged onto
    ``milestone.data.readfirst_recovery_trigger`` so the text-vs-exhaustion
    split is measurable in prod (was the structural net actually needed?).
    Mirrors ``planning_budget.persist``. Best-effort; never raises."""
    if not milestone_id or not trigger:
        return
    try:
        import json  # noqa: PLC0415

        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
                "WHERE id = %s",
                (json.dumps({"readfirst_recovery_trigger": trigger}), milestone_id),
            )
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "persist_trigger failed: %s: %s", type(exc).__name__, str(exc)[:160]
        )


__all__ = [
    "is_budget_exhaustion_block",
    "readfirst_recovery_trigger",
    "persist_trigger",
]
