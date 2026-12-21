"""planner_read_first — the DURABLE root fix for planner-exhaustion.

The #1 way specs "die mid-way" (SISA 2026-09-11 death-signature audit: 9 of 18
dead specs) is NOT a frozen server — it is the planner burning its ENTIRE
investigation budget (~14 rounds) WITHOUT EVER SEEING A SINGLE LINE OF SOURCE,
then giving up (`planner_blocked`, exec_cost=0, no PR). The read-first /
exhaustion RECOVERY triggers already deployed are nets — they fire one extra
pass that ALSO sees no code and re-blocks. The code's own comment named the
durable root and deferred it to "a human cycle": *"the FIRST planner pass burns
all ~14 rounds with ZERO file reads."*

This is that fix — a structural, in-loop gate: if the planner nears its round
budget having seen ZERO code, force it to OPEN the source before it is allowed to
conclude/block. Deliberately counts code EXPOSURE broadly — `read_file` family
AND `atlas_lookup`/`atlas_endpoint`/`atlas_table` with a body — because atlas can
return source inline; a narrow read_file-only counter (rejected before as
unreliable) would force needless reads on atlas-grounded flows. Fires LATE (near
budget) so a healthy planner that reads early never triggers it, and at most ONCE
per run (bounded, never recursive).

Pure + data-only → unit-tested offline; the engine supplies the round's
tool-results and its own round counters.
"""
from __future__ import annotations

# Tools that actually put SOURCE CODE in front of the planner.
_EXPOSURE_TOOLS = frozenset({
    "read_file", "read_full_file", "read_file_preview",
    "atlas_lookup", "atlas_endpoint", "atlas_table",
})
# A result shorter than this is a miss/stub (empty read, "not found"), not code.
_MIN_BODY_CHARS = 200

# Substrings that mark a LONG result as a NON-code payload — an atlas MISS note
# (~500-char JSON) or an auth/error stub — so length alone doesn't count it as
# "saw source". Without this, one atlas_lookup that MISSED (or a read that hit an
# auth wall) would register code_exposure>0 and let the planner block blind while
# every exposure gate stays silent (2026-09-14 fable). Matched case-insensitively.
_NON_CODE_MARKERS = (
    '"atlas_miss": true',
    "'atlas_miss': true",
    "atlas_miss=true",
    "auth_error_do_not_proceed",
)

FORCE_READ_MESSAGE = (
    "STOP — you have used most of your investigation budget but have NOT yet "
    "OPENED ANY SOURCE CODE. You cannot produce a plan, declare BLOCKED, or say "
    "the code 'could not be located' without reading it first. Do this NOW, this "
    "round:\n"
    "  1) If the request names a URL/endpoint, call `atlas_endpoint` (or "
    "`atlas_lookup` with include_body=True) on it to get the exact file + code.\n"
    "  2) If it names a symbol/service/controller, `atlas_lookup(include_body=True)` "
    "or `read_file` on it.\n"
    "  3) Otherwise `list_directory` the most relevant path, then `read_full_file` "
    "the top candidate.\n"
    "Open the actual code you intend to change — do not conclude from searches "
    "alone."
)

# Sibling of FORCE_READ_MESSAGE for the CONCLUDE-time gate (see
# should_force_read_on_conclude). Same tool guidance, but an HONEST premise for
# an EARLY conclusion: FORCE_READ_MESSAGE opens with "you have used most of your
# investigation budget", which is FALSE at round 0-1 — and a self-contradicting
# injected message is exactly what nudges a model to re-block. This one names
# the real problem: the model is about to give up having opened nothing.
FORCE_READ_ON_CONCLUDE_MESSAGE = (
    "STOP — you are about to CONCLUDE or BLOCK without having OPENED ANY SOURCE "
    "CODE. You cannot produce a plan, declare BLOCKED, say you were 'cut off', "
    "or claim the code 'could not be located / cannot be named' without reading "
    "it first — and you have FULL codebase access via tools right now. Do this "
    "NOW, this round:\n"
    "  1) If the request names a URL/endpoint, call `atlas_endpoint` (or "
    "`atlas_lookup` with include_body=True) on it to get the exact file + code.\n"
    "  2) If it names a symbol/service/controller, `atlas_lookup(include_body=True)` "
    "or `read_file` on it.\n"
    "  3) Otherwise `list_directory` the most relevant path, then `read_full_file` "
    "the top candidate.\n"
    "Open the actual code you intend to change — do not conclude without reading."
)

# Stages whose CONCLUSION must be grounded in a real source read. Planning +
# analysis both understand code before acting; execution is excluded (it mutates
# and has different completion semantics), as are chat/ask flows (they never run
# through this engine).
_READ_FIRST_CONCLUDE_STAGES = frozenset({"planning", "analysis"})


def _is_real_code_body(res) -> bool:
    """True when a tool result is real source, not a miss/stub. A long result is
    still rejected when it carries a NON-code marker (atlas-miss note / auth
    stub) — length is necessary but not sufficient. Pure."""
    if not isinstance(res, str) or len(res) < _MIN_BODY_CHARS:
        return False
    low = res.lower()
    return not any(m in low for m in _NON_CODE_MARKERS)


def round_exposure(tool_results) -> int:
    """How many tool calls THIS round actually surfaced source code. Also feeds
    the planning run's read ledger (verified_step.record: which files were really
    opened — the evidence a NO_CHANGES_NEEDED must cite; no-op outside planning)."""
    __import__("v2.orchestration.verified_step", fromlist=["_"]).record(tool_results)
    n = 0
    for tr in tool_results or []:
        name = getattr(tr, "name", "") or ""
        if name not in _EXPOSURE_TOOLS:
            continue
        if _is_real_code_body(getattr(tr, "result", "")):
            n += 1
    return n


def should_force_read(
    code_exposure: int,
    total_tool_calls: int,
    round_idx: int,
    max_rounds: int,
    already_forced: bool,
) -> bool:
    """True when the planner is NEAR its round budget, has called tools, but has
    seen ZERO code — and we have not already forced a read. `round_idx` is
    0-based. Pure. Fires late (budget-2) so early-reading planners never trip it."""
    if already_forced or code_exposure > 0:
        return False
    if total_tool_calls <= 0:
        return False  # nothing done yet — the model may still read on its own
    if max_rounds <= 0:
        return False
    return round_idx >= max(1, max_rounds - 2)


def should_force_read_on_conclude(
    code_exposure: int,
    already_forced: bool,
    *,
    task_type: str = "",
    submit_tool_called: bool = False,
) -> bool:
    """True when a planning/analysis run is about to CONCLUDE via FREE TEXT
    having surfaced ZERO source code — force ONE read before the block/plan is
    accepted. Phrasing-independent companion to ``should_force_read``.

    Why this gap exists: ``should_force_read`` fires only NEAR the round budget
    AND requires ``total_tool_calls > 0``, so a planner that gives up EARLY with
    zero tool calls — the exact "I was cut off before making any tool calls …
    I have not read …" block (SISA 2026-09-14, spec_75851215) — escapes it at
    EVERY round. This gate has no round/tool-count condition because a
    conclusion means the model will NOT read on its own.

    ``submit_tool_called`` gates it OFF: the planning protocol mandates
    ``submit_plan`` even for BLOCKED / NO_CHANGES / ASK_USER, and a healthy plan
    grounded entirely in injected preread legitimately makes zero in-run tool
    calls — taxing that path would fight the preread feature. The submit-JSON
    anchored ``BLOCKED:`` path is already owned by the pipeline's read-first
    recovery trigger. So this targets ONLY protocol-deviant free-text
    conclusions. One-shot via ``already_forced``. Pure; never raises."""
    if already_forced or submit_tool_called or int(code_exposure or 0) > 0:
        return False
    return (task_type or "").strip().lower() in _READ_FIRST_CONCLUDE_STAGES


def plan_confabulated_no_grounding(
    code_exposure: int,
    *,
    preread_injected: bool,
    plan_has_files: bool,
) -> bool:
    """True when the planner emitted a NON-EMPTY plan (files to edit) with ZERO
    grounding: it read NO source via tools (``code_exposure == 0``) AND no source
    was injected via pre-read. Such a plan's cited file paths are confabulated /
    guessed — the "hallucinated paths" class (measured 2026-09-17: PLANNING is
    ~50% of failure roots, incl. "guessed unverified file paths" specs).

    This closes the exact gap both existing nets leave open: ``should_force_read_
    on_conclude`` (engine) EXEMPTS the ``submit_plan`` path, and the pipeline's
    ``readfirst_recovery_trigger`` fires only on a BLOCK reason — so a confabulated
    ``submit_plan`` (files, 0 exposure, no block) is forced by neither. A plan
    grounded ENTIRELY in injected pre-read legitimately has ``code_exposure == 0``,
    so ``preread_injected`` MUST be False for this to fire (no false-trip on the
    healthy preread path). Caller applies it only to a NON-blocked outcome — a
    blocked 0-exposure outcome is already owned by the block-recovery trigger.
    Pure; never raises."""
    if not plan_has_files:
        return False
    return int(code_exposure or 0) == 0 and not preread_injected


__all__ = [
    "round_exposure",
    "should_force_read",
    "should_force_read_on_conclude",
    "plan_confabulated_no_grounding",
    "FORCE_READ_MESSAGE",
    "FORCE_READ_ON_CONCLUDE_MESSAGE",
]
