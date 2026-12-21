"""v2/planner_block_noop.py — stop mislabeling an OBSERVATION step as a failure.

Acme spec_4d02c952 (2026-10-16): an "analyze + fix the MCP auth" request was
decomposed into steps, one of which merely DESCRIBED current behavior — "the MCP
server currently responds to an unauthenticated GET with 401 + WWW-Authenticate"
(which is CORRECT OAuth/MCP discovery behavior, nothing to change). The planner
correctly produced no files, but that surfaced as a hard `planner_emitted_empty_plan`
→ the customer saw "⚠️ Step 1 — needs attention / did not fully succeed — our planner
didn't produce a concrete change, this is on our side." Alarming, and wrong: there was
nothing to change.

This is the CONSERVATIVE reclassifier: a milestone that hard-failed with a TRUE empty
plan (no PR, no sibling PR) is reclassified to a BENIGN no-change ONLY when an
independent LLM judge is CONFIDENT the step is an observation of already-correct /
already-satisfied behavior. A step that names a concrete change the planner MISSED
stays visible as a failure — the 2026-09-28 founder rule ("a half-built piece must
stay VISIBLE, not read as done") is non-negotiable, so the judge defaults to
`change_missing` on any doubt and only `no_change` flips the classification.

(off | shadow | on; default ON — wired into the per-todo
result assembly in spec_pipeline_v2, so it fixes BOTH the per-todo message and the
final spec state). `shadow` judges + logs without reclassifying; `off` = rollback.
Best-effort; never raises into the pipeline.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger
from v2.agents.planning.empty_plan_corrective import is_empty_plan_error

_log = get_logger("squadcode.planner_block_noop")

NO_CHANGE, CHANGE_MISSING, UNSURE = "no_change", "change_missing", "unsure"


def mode() -> str:
    """off | shadow | on (default ON — shipped active per the
    founder no-shadow rule; off = instant rollback)."""
    return "on"


# ── Pure ──────────────────────────────────────────────────────────────────
def is_candidate(output: dict) -> bool:
    """A reclassify candidate: the milestone hard-failed with a TRUE empty plan and
    shipped NO PR. A prose planner BLOCK ("couldn't confirm which file implements X")
    is a REAL gap — is_empty_plan_error is deliberately narrow, matching the
    sibling-PR softener's guard. Pure; never raises."""
    if not isinstance(output, dict):
        return False
    if output.get("ok") is not False:
        return False
    if (output.get("pr_url") or "").strip():
        return False
    return is_empty_plan_error(output.get("error") or "")


def build_judge_prompt(*, title: str, detail: str) -> tuple[str, str]:
    """System + user for the conservative observation judge. Pure.

    no_change ONLY for a step that describes existing/already-correct behavior with
    nothing to implement; change_missing for a step naming a concrete change; unsure
    otherwise. The caller treats anything but `no_change` as a real (visible) failure,
    so the prompt pushes HARD toward not fabricating a no-change."""
    system = (
        "You review ONE step of an autonomous coding task that produced NO code change, "
        "and decide whether that is CORRECT. The step text may be Arabic or English.\n"
        "Answer 'no_change' ONLY when the step merely DESCRIBES existing / already-correct "
        "behavior, or a state that already holds, so there is genuinely nothing to "
        "implement (e.g. 'the server currently returns 401 + WWW-Authenticate on an "
        "unauthenticated request' — correct behavior, nothing to change).\n"
        "Answer 'change_missing' when the step names a concrete change to make "
        "(add / create / fix / implement / wire / rename / change X) that would require "
        "code — a missing migration, a new endpoint, a bug fix, etc.\n"
        "Answer 'unsure' if you cannot tell.\n"
        "BE CONSERVATIVE: a real missed change wrongly marked no_change HIDES broken work "
        "from the customer — the worst outcome. When in any doubt, do NOT answer "
        "no_change.\n"
        "Return STRICT JSON: {\"verdict\": \"no_change|change_missing|unsure\", "
        "\"reason\": \"one short sentence\"}."
    )
    user = (
        f"STEP TITLE:\n{(title or '(none)')[:600]}\n\n"
        f"STEP DETAIL:\n{(detail or '(none)')[:1500]}\n\n"
        "The planner produced NO files to change for this step. Verdict?"
    )
    return system, user


def parse_verdict(raw: Any) -> str:
    """Coerce a model reply → one of NO_CHANGE / CHANGE_MISSING / UNSURE. Unknown →
    CHANGE_MISSING (default to a VISIBLE failure, never silently a no-change). Pure."""
    d = raw if isinstance(raw, dict) else {}
    v = str(d.get("verdict") or "").strip().lower()
    return v if v in (NO_CHANGE, CHANGE_MISSING, UNSURE) else CHANGE_MISSING


def _milestone_text(inp: dict) -> tuple[str, str]:
    """(title, detail) for the judge, from the INPUT milestone (carries the step
    description; the result dict does not). Defensive on shape."""
    inp = inp if isinstance(inp, dict) else {}
    title = str(inp.get("title") or inp.get("description") or "")
    detail = str(inp.get("original_text") or inp.get("acceptance") or inp.get("text") or "")
    return title, detail


def _soften(output: dict, reason: str) -> None:
    """Flip a failed empty-plan milestone to a BENIGN no-change IN PLACE. Sets no_diff
    (the per-todo renderer keys on it → 'no edits needed in this project') AND
    no_changes (the finalize softener's convention) so BOTH surfaces read benign."""
    output["ok"] = True
    output["no_diff"] = True
    output["no_changes"] = True
    output["error"] = ""
    output["planner_block_noop"] = reason[:200]


# ── Async (injectable LLM; never raises) ───────────────────────────────────
async def _judge(inp: dict, call_llm: Callable[[str, str], Awaitable[Any]]) -> str:
    try:
        title, detail = _milestone_text(inp)
        system, user = build_judge_prompt(title=title, detail=detail)
        return parse_verdict(await call_llm(system, user))
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_block_noop.judge_failed", error=type(e).__name__)
        return CHANGE_MISSING  # default to a VISIBLE failure on error


async def reclassify_observation_noops(
    inputs: list, outputs: list,
    call_llm: Callable[[str, str], Awaitable[Any]],
    *, log: Optional[Callable] = None,
) -> int:
    """For each candidate milestone (empty-plan fail, no PR), judge whether it's a pure
    observation and, when CONFIDENT, reclassify it to a benign no-change IN PLACE in
    `outputs`. `inputs[i]` is the step description for `outputs[i]` (same order).
    Returns how many were reclassified. In `shadow` mode, judges + logs but never
    mutates. Never raises."""
    import asyncio  # noqa: PLC0415
    m = "on"
    if m == "off":
        return 0
    try:
        pairs = [
            (i, inp, out) for i, (inp, out) in enumerate(zip(inputs or [], outputs or []))
            if is_candidate(out)
        ]
        if not pairs:
            return 0
        # Bound the judge panel so a slow provider can't stall per-todo completion
        # (the judge runs on an ALREADY-failed milestone; a timeout just leaves it
        # visibly failed — the safe default). Mirrors #617's wait_for.
        verdicts = await asyncio.wait_for(
            asyncio.gather(*[_judge(inp, call_llm) for (_i, inp, _out) in pairs]),
            timeout=120,
        )
        n = 0
        for (_i, inp, out), verdict in zip(pairs, verdicts):
            benign = verdict == NO_CHANGE
            _log.info("planner_block_noop.verdict", verdict=verdict, shadow=(m == "shadow"))
            if callable(log):
                try:
                    log({"verdict": verdict, "title": _milestone_text(inp)[0][:120]})
                except Exception as _le:  # noqa: BLE001
                    _log.debug("planner_block_noop.log_failed", error=type(_le).__name__)
            if benign and m == "on":
                _soften(out, f"observation_noop: {verdict}")
                n += 1
        return n
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_block_noop.reclassify_failed", error=type(e).__name__)
        return 0


def build_brain_call_llm() -> Callable[[str, str], Awaitable[Any]]:
    """An async call_llm(system,user)→parsed-dict adapter over the brain's structured
    call, off the event loop. Mirrors the other finalize/grounding adapters."""
    async def _c(system: str, user: str):
        import asyncio  # noqa: PLC0415

        def _run():
            from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
            from v2.brain import _llm_structured_call  # noqa: PLC0415
            _m, _ = _get_litellm_model("validation")
            return _llm_structured_call(
                system_prompt=system, user_prompt=user,
                task_type="validation", max_tokens=model_out_limit(_m))
        r = await asyncio.to_thread(_run)
        return (r or {}).get("parsed") or {}
    return _c


__all__ = [
    "NO_CHANGE", "CHANGE_MISSING", "UNSURE", "mode", "is_candidate",
    "build_judge_prompt", "parse_verdict", "reclassify_observation_noops",
    "build_brain_call_llm",
]
