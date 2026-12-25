"""
v2/orchestration/spec_pipeline.py — end-to-end spec execution.

The sacred pipeline (per 2026-04-20 user contract, analyses
serialized 2026-05-05):

    intake → spec → approve → analyses (SERIAL) → approve (batch)
           → plans (parallel) → approve (batch)
           → executions (parallel) → build → PR
           → per-milestone summary → final task summary

This module owns every step AFTER spec approval. It does NOT go
through V1's session_orchestrator.handle_message. It drives a new
set of session states and reuses the existing spec/todo/milestone
tables + the emoji+keyword+scope approval grammar + the 7s
debounce window primitives.

Key contract:
  - Analyses run SERIALLY (one todo at a time, await each). Founder
    rule — see memory: feedback_serial_analyses. Do NOT reintroduce
    asyncio.gather / Semaphore fan-out for the analyses arm.
  - Plans run in parallel.
  - Milestone execution runs in parallel.
  - Approvals are BATCHED — user approves one/many/all at each gate.
  - No per-child approval dialog. No V1 intake.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Callable, Optional

from observability.log_privacy import text_tag
from observability.logging import get_logger
from security import superadmin_deploy as _sa_deploy
from v2 import memory_wiring as _mw  # Phase 8 memory hooks
from v2 import migration_integrity as _mig_integrity  # 2026-11-10 migfix2 migration-integrity-gate
from v2 import no_tests_guard as _ntg  # 2026-11-09 no-tests-guard
from v2 import progress_i18n as _progress  # customer lines in the reader's language
from v2.agents.planning import migration_authoring as _mig  # 2026-11-04 migfix
from v2.agents.planning import planner_tier as _pt  # plan-haiku-first / plan-capture-fix
from v2.contracts import drift_explain as _dx
from v2.orchestration import card_truth as _ct  # cardfix 2026-11-09: per-step truth on the card
from v2.orchestration import contract_redo as _credo
from v2.orchestration import failure_copy as _fcopy
from v2.orchestration import planner_clip_telemetry as _pct  # clipfix 2026-11-07: read-only clip telemetry
from v2.orchestration import planner_park as _pp
from v2.orchestration import planner_protected as _ppc  # 2026-11-09: protected planner section (never clipped)
from v2.orchestration import repair_brief as _repair_brief
from v2.orchestration import repair_fallback as _repair_fb
from v2.orchestration import success_gate as _sgate
from v2.orchestration import verified_step as _vs  # verifyfix 2026-11-12: verified steps, read ledger, same-answer stop
from v2.orchestration.pr_how_to_use import card_lines as _hwu_card  # howtouse 2026-11-10: card's short How to use

_log = get_logger("squadcode.spec_pipeline")

# Plain HTTP(S) URL extractor — used to tell the analyzer "here are
# the URLs the user mentioned; trace each to a frontend component, then
# to backend endpoints." Matches with or without trailing punctuation.
_URL_RE = re.compile(r"https?://[^\s<>\"'`\]\)]+", re.IGNORECASE)


# Phrases a planner uses to say "this todo needs no code changes" in prose
# (EN + AR — customer language) when it doesn't emit the literal
# NO_CHANGES_NEEDED marker. Used to reclassify an EMPTY machine_plan as a
# legitimate no-op instead of hard-failing it. See _plan_declares_no_changes.
_NO_CHANGE_PHRASES = (
    "no_changes_needed",
    "no changes needed", "no change needed",
    "no edits required", "no edit required",
    "no changes required", "no change required",
    "already contains", "already applied",
    "already present", "already implemented",
    "already in place", "nothing to change",
    "no code changes",
    # Arabic: "لا حاجة لتعديل/تغيير", "مطبق بالفعل", "موجود بالفعل",
    # "لا يلزم تعديل", "لا تعديل"
    "لا حاجة", "بالفعل", "لا يلزم", "لا تعديل",
)


def _plan_declares_no_changes(plan_obj: dict) -> bool:
    """True when a plan's prose (executor_brief / customer_summary) explicitly
    states no code change is required.

    Defense-in-depth for the LAYER2 empty-plan guard: a planner can correctly
    conclude there is nothing to edit yet phrase it in prose rather than the
    literal NO_CHANGES_NEEDED marker. Pre-fix that prose was invisible to the
    marker check, so a CORRECT no-op was hard-failed and the spec discarded
    (spec_a9153b2, 2026-06-16). Conservative by construction: callers only
    invoke this when the machine_plan is ALREADY empty, so a real research /
    placeholder leak (which carries no such phrase) still blocks as before.
    """
    if not isinstance(plan_obj, dict):
        return False
    blob = " ".join(
        str(plan_obj.get(_k) or "")
        for _k in ("executor_brief", "customer_summary")
    ).lower()
    return any(p in blob for p in _NO_CHANGE_PHRASES)


# Honest EXTERNAL-blocker phrases — deliberately narrow. These name blockers a
# planner CANNOT clear by trying harder (out-of-repo resource, missing
# credentials, needs manual/human/infra action), NOT a "couldn't localize it"
# empty plan (which the repair loop SHOULD retry with atlas localization).
_BLOCKED_PHRASES = (
    "cannot proceed without", "unable to proceed without",
    "not possible without", "cannot be done in code", "cannot be fixed in code",
    "requires access to", "need access to", "needs access to",
    "outside the repository", "outside this repository", "outside the repo",
    "not in this repository", "not in the repository", "not part of this repo",
    "external system", "external service", "third-party dashboard",
    "manual intervention", "requires manual", "human intervention",
    "missing credentials", "missing api key", "credentials are not available",
    "requires configuration outside", "requires infrastructure",
    "outside the scope of the code", "outside the codebase",
    # Arabic
    "خارج المستودع", "خارج نطاق الكود", "يتطلب صلاحية",
    "بحاجة إلى صلاحية", "لا يمكن المتابعة", "تدخل يدوي", "خارج الكود",
)


def _plan_declares_blocked(plan_obj: dict) -> bool:
    """True when an EMPTY plan's prose expresses an HONEST external blocker the
    planner cannot resolve by trying harder (missing credentials, out-of-repo
    resource, needs manual/human action) — as opposed to a placeholder /
    failed-to-localize empty plan the repair loop SHOULD retry.

    Finding 5.2 (2026-08-11 line audit): the empty-plan REPAIR loop
 re-prompts an empty machine_plan. When the planner
    HONESTLY concluded it is blocked but phrased it in prose (no BLOCKED
    marker), re-prompting wastes rounds AND pressures the planner to INVENT
    files to satisfy "list real files." Detect the honest block
    deterministically and reclassify to `blocked` (surfaced to the customer)
    so the repair loop is skipped. Conservative by construction: callers only
    invoke this on an ALREADY-empty plan that did NOT declare no-changes, and
    the phrase set is external-blocker-specific (not generic "not found").
    """
    if not isinstance(plan_obj, dict):
        return False
    blob = " ".join(
        str(plan_obj.get(_k) or "")
        for _k in ("executor_brief", "customer_summary", "blocked_reason", "reason")
    ).lower()
    return any(p in blob for p in _BLOCKED_PHRASES)


def _plan_declares_ask_user(plan_obj: dict) -> str:
    """The planner's clarifying question when an EMPTY plan carries an ASK_USER
    marker in its STRUCTURED prose (customer_summary / executor_brief) instead of
    on the raw response's first line. Returns the question, or "" when absent.

    Contract mismatch this closes (spec_cc88c9be6cbf4a93, 2026-08-18): the planner
    prompt (unified.py) instructs the model to put escape-hatch markers as the
    FIRST LINE of `customer_summary` — a machine_plan JSON field. But
    `_detect_planner_marker` only scans the first non-empty line of the RAW
    response, which for a submit_plan tool call is `{`, never customer_summary. So
    an ASK_USER placed exactly where the prompt says was invisible to the ask_user
    path: the empty plan fell through, got bucketed no_diff, and the question was
    buried in `no_diff_reason` ("ASK_USER: Which exact API route …") while the
    milestone silently completed — the customer never saw the question.

    Mirrors `_plan_declares_no_changes` / `_plan_declares_blocked` but STRICT:
    the marker must ANCHOR the first non-empty line of a prose field
    (`upper().startswith("ASK_USER:")`), matching `_detect_planner_marker`'s
    own contract — so a summary that merely DISCUSSES asking the user in prose
    does not false-trigger and wrongly park a completing spec.
    """
    if not isinstance(plan_obj, dict):
        return ""
    for _k in ("customer_summary", "executor_brief"):
        for _ln in str(plan_obj.get(_k) or "").splitlines():
            _ln = _ln.strip()
            if not _ln:
                continue
            # Only the FIRST non-empty line of each field may carry the marker.
            if _ln.upper().startswith("ASK_USER:"):
                return _ln.split(":", 1)[1].strip()[:_pp.QUESTION_MAX_CHARS]
            break
    return ""


def _plan_declares_blocked_anchored(plan_obj: dict) -> str:
    """The planner's blocker reason when an EMPTY plan carries a BLOCKED marker
    anchored on the first non-empty line of its STRUCTURED prose
    (customer_summary / executor_brief). Returns the reason, or "" when absent.

    Contract mismatch this closes (spec_3787efb7ec9c4931 / ms_dcbc9afd,
    2026-08-20, observed LIVE): the repair directives (PLAN_REPAIR /
    PLAN_CONTRACT_STRICT) explicitly offer the model "use ASK_USER (with the
    question) or BLOCKED (with the reason)" as escape hatches, and the planner
    prompt says markers go on the FIRST LINE of `customer_summary` — a
    machine_plan JSON field. The model complied exactly (`customer_summary`
    began "BLOCKED: The prior analysis did not include the exact implementation
    details needed to plan this change safely…") but BOTH repair loops were
    blind to it: `_detect_planner_marker` scans the raw response's first line
    (`{` for a submit_plan call) and `_plan_declares_blocked`'s fuzzy phrase
    list doesn't include the literal marker. The fuzzy no-change match then
    won, mislabeling an honest BLOCKED as NO_CHANGES_NEEDED — the exact
    dishonest-no-op class the suspect_no_change guard (#424) exists to stop.

    Mirrors `_plan_declares_ask_user`'s STRICT anchoring contract (first
    non-empty line only, upper() match) so prose that merely discusses being
    blocked does not false-trigger.
    """
    if not isinstance(plan_obj, dict):
        return ""
    for _k in ("customer_summary", "executor_brief"):
        for _ln in str(plan_obj.get(_k) or "").splitlines():
            _ln = _ln.strip()
            if not _ln:
                continue
            # Only the FIRST non-empty line of each field may carry the marker.
            if _ln.upper().startswith("BLOCKED:"):
                return _ln.split(":", 1)[1].strip()[:_pp.QUESTION_MAX_CHARS]
            break
    return ""


import db
from identity.resolver import load_json as _load_projects_json
from v2.spec import (
    create_milestone_for_todo,
    get_milestone,
    list_milestones_for_spec,
    list_milestones_for_todo,
    list_todos_for_spec,
    update_milestone_status,
    update_spec,
    update_todo,
)

from . import session_manager

# ── Progress-message humanizer ──────────────────────────────────────────
#
# The `💭 … — Analysis: …` bubbles forwarded by `_on_text` are raw model
# monologue ("Now I'll search for X", "Found the endpoint") — terse,
# repetitive, full of code identifiers. The tool bubbles also used to
# leak raw internal tool names ("⚙️ … Planning: atlas_endpoint").
#
# Two layers, both inside `_make_progress_callback`:
#   1. Always on — deterministic: internal tool names are mapped to a
#      friendly phrase or suppressed; thin/contentless sentences drop.
#   2. each surviving bubble is rewritten by a
#      cheap routing-tier LLM into one clean customer-language line.
#      NEVER blocks the pipeline: on timeout/failure the cleaned raw
#      sentence is sent instead.

_PROGRESS_HUMANIZE_PROMPT = """You turn a software developer's terse \
progress note into ONE short status line for a non-technical customer \
who is watching the work happen.

Rules:
- Reply in the SAME language as the note.
- ONE sentence, at most ~12 words. Active, present tense
  ("Checking…", "Found…") — never "I will…".
- Remove tool names, file paths, code identifiers and internal jargon
  (e.g. atlas_endpoint, DTO, AutoMapper, controller). Say the intent
  in plain words a non-developer understands.
- If the note carries no real information, return an empty message.

Return EXACTLY this JSON and nothing else: {"message": "<one line, or empty>"}"""


# Internal tools whose raw name must NEVER reach the customer. Mapped
# to a friendly phrase; tools absent from this map produce no bubble
# (the read/search/find/run bubbles already convey real progress).
_FRIENDLY_TOOL_LABELS = {
    "atlas": "mapping the codebase",
    "atlas_endpoint": "mapping the codebase",
    "atlas_search": "mapping the codebase",
    "atlas_symbol": "mapping the codebase",
    "atlas_file": "mapping the codebase",
    "grounding": "reviewing project context",
}


def _pretty_progress_enabled() -> bool:
    """gates the LLM rewrite of progress bubbles.
    Off → bubbles are still deterministically cleaned, just not
    LLM-rephrased."""
    return True


def _plan_repair_enabled() -> bool:
    """gates the empty-plan repair loop in
    `_plan_milestone` (Pillar 3).

    Default OFF. When OFF the planner behaves exactly as before: an
    empty machine_plan with no NO_CHANGES_NEEDED / ASK_USER / BLOCKED
    marker hard-fails at the LAYER2 guard (`_empty_machine_plan`). When
    ON, the planner gets up to two corrective re-prompts before that
    hard-fail still applies. Repair NEVER crashes the planner: on any
    exception the existing hard-fail path is preserved untouched.
    """
    return False


def _plan_contract_strict_enabled() -> bool:
    """makes the structured `machine_plan`
    (emitted via `submit_plan`) the ONLY trusted source of truth for a
    plan. The contract is the structured plan; prose plans are NOT
    accepted.

    Default OFF → zero behavior change (flag canary). When ON:
      1. CONTRACT-VIOLATION REPAIR — in `_plan_milestone`, a plan with
         NO valid structured machine_plan (`_parse_plan_json` returns
         None) and no escape-hatch marker (no_diff / ask_user / blocked)
         is a contract violation. We run the SAME corrective re-prompt
         the empty-plan repair loop uses, demanding `submit_plan` with a
         real machine_plan (or a NO_CHANGES_NEEDED / ASK_USER / BLOCKED
         marker). If repair still yields no structured plan, the
         existing hard-fail applies (safe fall-through).
      2. PLAN_PARSE_FAILED suppression — when a non-empty structured
         machine_plan exists, file paths come from Source 1 (machine_plan
         buckets), so the legacy prose `Changes:`-zero-paths gate is
         irrelevant and must NOT fire.

    NEVER crashes the planner: every strict path is wrapped in
    try/except and on any error preserves the existing behavior exactly.
    """
    return True


def _internal_tool_label(name: str) -> Optional[str]:
    """Friendly customer-facing label for an internal tool whose raw
    name must not be shown — or None to suppress the bubble entirely."""
    if not name:
        return None
    n = name.lower()
    if n in _FRIENDLY_TOOL_LABELS:
        return _FRIENDLY_TOOL_LABELS[n]
    for pfx, lbl in _FRIENDLY_TOOL_LABELS.items():
        if n.startswith(pfx):
            return lbl
    return None


def _clean_progress_sentence(text: str) -> str:
    """Deterministic cleanup of a raw progress sentence: first non-empty
    line, then its first sentence, markdown emphasis + surrounding
    whitespace stripped. Returns "" when nothing useful remains."""
    if not text:
        return ""
    import re as _re
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    s = (_re.split(r"(?<=[.?!])\s", first_line.strip()) or [""])[0].strip()
    return s.strip("*_`# ").strip()


def _rephrase_progress(sentence: str, session_id: str) -> Optional[str]:
    """Rewrite one progress sentence into clean customer prose via the
    dialogue-classification-tier LLM.

    Returns:
      str   — the rephrased line
      ""    — the model judged the note contentless (caller skips it)
      None  — the call failed (caller falls back to the cleaned raw)

    Never raises.

    ── 2026-05-25 task_type fix ──
    Previously used task_type="routing" — but routing's P1 is
    deepseek-v4-flash (non-thinking), which responds to this prompt
    with chain-of-thought prose, hits the 120-token cap mid-prose,
    and the parsed JSON is empty. _llm_structured_call then walks
    the routing chain to P2 (haiku-4.5) and P3 (deepseek.v3.2) which
    raise fast exceptions in real traffic — 2 wasted Bedrock round-
    trips per progress message. Customer-invisible (this is cosmetic
    rephrasing, fallback to raw works) but it adds up.

    dialogue_classification's P1 is haiku-4.5 — verified live to
    return clean ```json {"message":"..."} for this exact prompt
    shape. Direct hit. No chain walk needed.
    """
    try:
        from claude_runner import _get_litellm_model, model_out_limit
        from v2.brain import classify
        _ph_model, _ = _get_litellm_model("dialogue_classification")
        res = classify(
            system_prompt=_PROGRESS_HUMANIZE_PROMPT,
            user_prompt=f"Developer note:\n{sentence}",
            kind="progress_humanize",
            task_type="dialogue_classification",
            escalate_on_fail=False,  # cosmetic — not worth an escalation
            max_tokens=model_out_limit(_ph_model),
            session_id=session_id or "",
        )
        if not res:
            return None
        return (res.get("message") or "").strip()
    except Exception as _e:  # noqa: BLE001
        print(f"[progress] rephrase failed (non-fatal): {_e}", flush=True)
        return None


async def _send_progress_text(
    *,
    wa_send: Callable,
    phone: str,
    channel: str,
    chat_id: str,
    project_name: str,
    stage: str,
    raw_text: str,
    session_id: str,
) -> None:
    """Clean — and, when pretty-progress is on, LLM-rephrase — a raw
    `_on_text` progress sentence, then send it as a 💭 bubble. Skips
    bubbles with no real content. Never raises."""
    sentence = _clean_progress_sentence(raw_text)
    if len(sentence) < 15:
        return  # too thin to be a meaningful update
    final = sentence
    if _pretty_progress_enabled():
        try:
            loop = asyncio.get_event_loop()
            rephrased = await asyncio.wait_for(
                loop.run_in_executor(
                    None, lambda: _rephrase_progress(sentence, session_id)
                ),
                timeout=10.0,
            )
            if rephrased is None:
                final = sentence            # call failed → cleaned raw
            elif rephrased == "":
                return                      # model: contentless → skip
            else:
                final = rephrased
        except Exception:
            pass  # timeout / executor error → fall back to `sentence`
    msg = f"💭 *{project_name}* — {stage}: {final[:160]}"
    await _safe_wa_send(wa_send, phone, msg, channel, chat_id)


def _make_progress_callback(
    *,
    wa_send: Callable,
    phone: str,
    channel: str,
    chat_id: str,
    project_name: str,
    stage: str,
    session_id: str = "",
    heartbeat_interval: float = 30.0,
) -> tuple[Callable, Callable]:
    """Build (on_tool_call, on_text) callbacks for analysis/planning stages.

    on_tool_call fires on every tool completion:
    - file reads → "📖 reading filename.ts (N files so far)"
    - search → "🔍 searching 'keyword'"
    - heartbeat every heartbeat_interval seconds

    on_text fires on the model's reasoning text before each round of tools:
    - First sentence sent as "💭 project — stage: <model's plan>"
    - Throttled: only fires if nothing was sent in the last 5s
    """
    import time as _time

    _last_message = [_time.time()]
    _tool_count = [0]
    _files_read = [0]

    def _on_tool_call(tool_event: Any) -> None:
        # todo-reactions gate: when on, per-tool/per-thought progress
        # bubbles (📖/🔍/⚙️/💭) are suppressed — the per-todo announcement
        # reactions are the single status surface. Customer-visible
        # 2026-05-31 leak: analyzer + planner bubbles still scrolled the
        # channel post-deploy because _make_progress_callback wasn't in
        # the original 13-site gate sweep.
        if _todo_reactions_enabled():
            return
        _tool_count[0] += 1
        now = _time.time()

        # Per-call throttle: never fire more than once per 5s for ANY tool.
        # Avoids the 5-parallel-todos × 30s heartbeat spam pattern.
        if now - _last_message[0] < 5.0:
            return

        name = ""
        args: dict = {}
        try:
            name = getattr(tool_event, "name", "") or ""
            args = getattr(tool_event, "arguments", {}) or {}
            if isinstance(args, str):
                import json as _json
                try:
                    args = _json.loads(args)
                except Exception:
                    args = {}
        except Exception:
            return

        # Build a useful one-liner per tool. Falls through to a generic
        # tool name if unknown (still informative, not "0 files read" noise).
        msg = None
        if name in ("read_file", "get_file_content", "read_full_file", "read_file_preview"):
            path = args.get("path") or args.get("file_path") or ""
            if path:
                _files_read[0] += 1
                msg = f"📖 *{project_name}* — {stage}: reading `{path.split('/')[-1]}`"
        elif name in ("search_codebase", "grep_codebase"):
            q = args.get("query") or args.get("pattern") or ""
            if q:
                msg = f"🔍 *{project_name}* — {stage}: searching `{str(q)[:60]}`"
        elif name in ("find_files",):
            pat = args.get("pattern") or args.get("query") or ""
            if pat:
                msg = f"📂 *{project_name}* — {stage}: finding `{str(pat)[:60]}`"
        elif name in ("list_directory", "ls"):
            p = args.get("path") or args.get("directory") or ""
            if p:
                msg = f"📁 *{project_name}* — {stage}: exploring `{str(p)[:60]}`"
        elif name in ("run_command", "bash", "execute_bash"):
            cmd = args.get("command") or ""
            if cmd:
                msg = f"🛠 *{project_name}* — {stage}: running `{str(cmd)[:60]}`"
        elif name:
            # Internal tool — NEVER show the raw name to the customer
            # (e.g. `atlas_endpoint` leaked before this fix, against the
            # "Atlas is internal grounding" rule). Map known internal
            # tools to a friendly phrase; suppress the bubble entirely
            # for anything unrecognized — the read/search/find/run
            # bubbles above already convey real forward progress.
            _label = _internal_tool_label(name)
            if _label:
                msg = f"⚙️ *{project_name}* — {stage}: {_label}"
            # else: msg stays None → no bubble for this tool

        if msg:
            _last_message[0] = now
            asyncio.create_task(
                _safe_wa_send(wa_send, phone, msg, channel, chat_id)
            )

    def _on_text(round_n: int, text: str) -> None:
        # todo-reactions gate: same rationale as _on_tool_call above —
        # the 💭 thought bubbles ("Acme Backend V1 — Analysis:
        # Checking how block editing works") get replaced by the per-todo
        # announcement reactions when the flag is on.
        if _todo_reactions_enabled():
            return
        # Forward the model's reasoning prose as a 💭 bubble. Throttle
        # to once per 10s. The actual cleaning + (flag-gated) LLM
        # rephrase happens in `_send_progress_text`, off the hot path.
        now = _time.time()
        if now - _last_message[0] < 10.0:
            return
        # Cheap pre-check so obvious noise never spawns a task.
        if not text or len(text.strip()) < 15:
            return
        _last_message[0] = now
        asyncio.create_task(_send_progress_text(
            wa_send=wa_send, phone=phone, channel=channel, chat_id=chat_id,
            project_name=project_name, stage=stage,
            raw_text=text, session_id=session_id,
        ))

    return _on_tool_call, _on_text

# ─────────────────────────────────────────────────────────────────────
# States owned by this module
# ─────────────────────────────────────────────────────────────────────

STATE_AWAITING_DIALOGUE = "spec_awaiting_dialogue"
STATE_ANALYZING_TODOS = "spec_analyzing_todos"
STATE_TODOS_PENDING_APPROVAL = "spec_todos_pending_approval"
STATE_TODOS_PENDING_CONFIRMATION = "spec_todos_pending_confirmation"
STATE_PLANNING_MILESTONES = "spec_planning_milestones"
STATE_PLANS_PENDING_APPROVAL = "spec_plans_pending_approval"
STATE_PLANS_PENDING_CONFIRMATION = "spec_plans_pending_confirmation"
STATE_EXECUTING_PARALLEL = "spec_executing_parallel"
STATE_AWAITING_PREVIEW_APPROVAL = "spec_awaiting_preview_approval"
# Final preview gate — last todo executed, branch pushed, NO PR yet.
# Customer must reply ✅ before we open/ready-for-review the PR + bill.
# Distinct from STATE_AWAITING_PREVIEW_APPROVAL because the
# on-approval action differs (open PR + bill vs. run next todo).
STATE_AWAITING_FINAL_PREVIEW_APPROVAL = "spec_awaiting_final_preview_approval"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"


def preview_gate_before_pr_enabled() -> bool:
    """When True, NO PR opens until the customer explicitly approves
    the final preview. Default False until Phase 1 is canaried in
    production. Once on, branches push but PRs only open/flip-ready
    after the customer's ✅ on the final preview message.

    Founder rule: customer-facing visual changes must be seen before
    they're billed. This flag implements that gate end-to-end.
    """
    return os.getenv("SQ_PREVIEW_GATE_BEFORE_PR", "false").lower() in {"1", "true", "yes"}


# States where an approval window may be open. Must match the set
# used by the feedback_window sweep loop filter.
APPROVAL_STATES: frozenset[str] = frozenset({
    # spec gate is owned by spec_orchestrator; those states remain
    "spec_pending_approval",
    "spec_pending_confirmation",
    STATE_TODOS_PENDING_APPROVAL,
    STATE_TODOS_PENDING_CONFIRMATION,
    STATE_PLANS_PENDING_APPROVAL,
    STATE_PLANS_PENDING_CONFIRMATION,
    STATE_AWAITING_PREVIEW_APPROVAL,
    STATE_AWAITING_FINAL_PREVIEW_APPROVAL,
})


# ─────────────────────────────────────────────────────────────────────
# Entry 1 — spec approved → run analyses in parallel
# ─────────────────────────────────────────────────────────────────────


async def on_spec_approved(
    *,
    session: dict,
    spec: dict,
    approved_todos: list[dict],
    wa_send: Callable,
) -> None:
    """Called by spec_orchestrator when the spec-level approval fires.

    approved_todos is the subset the user greenlit (scope=all → every
    non-cancelled todo; scope=points → those specific ones). The rest
    are assumed already marked 'skipped'.
    """
    # ── V2 routing ────────────────────────────────────────────────────
    # When per-todo-pipeline-v2 1`, dispatch to the per-todo serial
    # driver in `spec_pipeline_v2.py` (analyze + plan + execute fully
    # inside each todo, todos run strictly in series, parallel across
    # projects within one todo). The v2 driver writes its own state
    # under `data["todo_pipeline_v2"]` and never touches the legacy
    # `serial_chain`. In-flight specs continue on whichever path they
    # started on (the flag is read at on_spec_approved time only).
    from observability.metrics import pipeline_driver_total  # noqa: PLC0415

    from . import spec_pipeline_v2 as _v2  # noqa: PLC0415 — local to avoid cycle
    if _v2.is_v2_enabled():
        pipeline_driver_total.labels(driver="v2").inc()
        await _v2.run_per_todo_pipeline_serial_v2(
            session=session, spec=spec,
            approved_todos=approved_todos, wa_send=wa_send,
        )
        return
    pipeline_driver_total.labels(driver="v1").inc()

    # ── Legacy 3-phase batch flow (analyses → plans → execution) ─────
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    tenant_id = session.get("tenant_id", "") or ""
    workspace_id = session.get("workspace_id", "") or ""

    if not approved_todos:
        await wa_send(
            phone,
            "No todos to execute. Send a fresh task when you're ready.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_FAILED)
        update_spec(spec["id"], state="failed")
        return

    session_manager.update(sid, state=STATE_ANALYZING_TODOS)
    # Spec state already went "executing" at approval time. Do NOT try
    # to set "analyzing" here — it isn't a valid spec_state (migration
    # 026 CHECK constraint). Session state drives the pipeline-stage
    # view; spec state is coarse (executing → completed/failed).

    print(f"[pipeline] ▶ ANALYSIS started — {len(approved_todos)} todo(s) | session={sid[:12]}", flush=True)
    from v2.pipeline_log import stage_start
    stage_start(
        "ANALYSIS",
        detail=f"Running {len(approved_todos)} todo(s) in parallel",
        session_id=sid[:12],
        spec_id=spec["id"][:12],
        todo_count=len(approved_todos),
    )
    if not _todo_reactions_enabled():
        await _safe_wa_send(
            wa_send, phone,
            f"🔎 Analyzing {len(approved_todos)} todo(s) one at a time...",
            channel, chat_id,
        )

    # Resolve all projects once (used across every analyzer task).
    all_projects = _load_projects_json("projects") or {}

    # SERIAL analyses — one todo at a time, await each. Founder rule
    # (memory: feedback_serial_analyses, 2026-05-05): N concurrent
    # analyzer LLM calls produced interleaved tool-call logs that
    # were impossible to read, burned Bedrock TPM, and the analyzer
    # engine has full read+write tools so concurrent writes against
    # sibling clones risked stepping on each other. Mirror the
    # `_execute_sprint` (session_orchestrator_v2.py) pattern: per-item
    # progress message + cancel-safe break + per-item completion log.
    # Do NOT reintroduce asyncio.gather / Semaphore for this arm.
    #
    # A crash on one todo still must NOT terminate the rest — each
    # failure becomes an error-shaped analysis the user sees in the
    # batch summary (founder rule: NO auto-kill of running tasks).
    from v2.orchestration.kill_registry import _is_session_active
    user_message = (spec.get("user_message") or "").strip()
    results: list[dict] = []
    _total = len(approved_todos)
    for _idx, _todo in enumerate(approved_todos):
        # Cancel-safe: if the customer killed the session while
        # analysis #N-1 was running, stop the chain rather than
        # spending more LLM tokens on a dead session.
        if not _is_session_active(sid):
            print(
                f"[spec_pipeline] session {sid[:12]} no longer active — "
                f"stopping serial analyses at {_idx}/{_total}",
                flush=True,
            )
            break

        # Per-item progress (matches _execute_sprint's
        # "Starting story N/total: *title*" surface).
        _todo_title = (_todo.get("title") or _todo.get("description") or "").strip()
        _todo_title = _todo_title[:80] or f"todo {_idx + 1}"
        try:
            if not _todo_reactions_enabled():
                await _safe_wa_send(
                    wa_send, phone,
                    f"🔍 Analyzing {_idx + 1}/{_total}: *{_todo_title}*...",
                    channel, chat_id,
                )
        except Exception:
            pass  # progress message is best-effort, never block the run

        try:
            _res = await _analyze_todo(
                session=session, todo=_todo, all_projects=all_projects,
                tenant_id=tenant_id, wa_send=wa_send,
                user_message=user_message,
            )
            results.append(_res)
            _ok = bool(_res.get("ok"))
            print(
                f"[spec_pipeline] analysis {_idx + 1}/{_total} "
                f"{'✅' if _ok else '❌'} todo={_res.get('todo_id', '?')[:12]} "
                f"model={_res.get('model', '?')}",
                flush=True,
            )
        except BaseException as _exc:
            _tid = _todo.get("id", f"todo_{_idx}")
            print(
                f"[spec_pipeline] _analyze_todo crashed {_idx + 1}/{_total} "
                f"todo={_tid}: {_exc!r}",
                flush=True,
            )
            results.append({
                "todo_id": _tid,
                "error": f"analysis_failed: {type(_exc).__name__}: {str(_exc)[:200]}",
                "summary": "Analysis crashed — see error above. Other todos completed normally.",
            })

    # Persist analyses onto the todo rows and transition.
    _ok_count = sum(1 for r in results if r.get("ok"))
    _fail_count = len(results) - _ok_count
    print(f"[pipeline] ✅ ANALYSIS done — {_ok_count} ok / {_fail_count} failed | session={sid[:12]}", flush=True)
    for res in results:
        _status = "✅" if res.get("ok") else "❌"
        _desc = (res.get("analysis") or res.get("error") or "")[:120].replace("\n", " ")
        print(f"[pipeline]   {_status} todo={res.get('todo_id','?')[:12]} model={res.get('model','?')} — {_desc}", flush=True)
        try:
            _write_todo_analysis(res["todo_id"], res)
        except Exception as e:
            print(f"[spec_pipeline] _write_todo_analysis failed: {e}", flush=True)

    # Move to batched analyses approval.
    _set_session_ctx(sid, {
        "pipeline_stage": "analyses",
        "analyzed_todo_ids": [r["todo_id"] for r in results],
    })
    session_manager.update(sid, state=STATE_TODOS_PENDING_APPROVAL)

    msg = _format_analyses_batch(
        approved_todos, results,
        spec_ref=(spec.get("ref_code") or ""),
    )
    try:
        await wa_send(phone, msg, channel, chat_id)
        session_manager.mark_delivered(sid)
    except Exception as e:
        print(f"[spec_pipeline] analyses batch send failed: {e}", flush=True)


async def _analyze_todo(
    *,
    session: dict,
    todo: dict,
    all_projects: dict,
    tenant_id: str,
    wa_send: Callable,
    user_message: str = "",
) -> dict:
    """Run the unified analyzer on one todo.

    Uses the FIRST project in todo.project_ids as the analyzer's
    primary workspace; other projects are passed as context so the
    analyzer can trace across boundaries. The ORIGINAL user message
    (verbatim, including any URLs) is passed in context so URL tracing
    works — previously the analyzer only saw todo.description which
    had already paraphrased away URLs and reproduction steps.
    """
    # ── 2026-05-16 resume short-circuit ─────────────────────────────
    # If a prior run already produced a passing analysis for this todo
    # (stored on todo.data by _write_todo_analysis), skip the analyzer
    # LLM call. Used after container rotation when recovery picks up a
    # mid-flight milestone — the analyzer's work is preserved, only
    # the stage that didn't finish needs to re-fire.
    #
    # 2026-05-24 bug fix (spec_77705fa9684746d1, S-S8NA0J):
    #   1. Resume MUST require analysis_ok=True. Resuming from a
    #      gate-failed analysis hands the planner unreliable text.
    #   2. The returned dict MUST satisfy the full caller contract
    #      (`ok`, `error`, `has_changes`, `model`, `rounds`). The
    #      previous version omitted these keys → downstream
    #      `_write_todo_analysis` saw `bool(None)` for ok and
    #      overwrote analysis_ok=True with False, wiping the
    #      analysis metadata. The spec_pipeline_v2 hard-stop then
    #      classified it as `analysis_failed: analysis produced no
    #      usable diagnosis` on every retry, burying real work as
    #      partial_success.
    _todo_data = todo.get("data") or {}
    _existing_analysis = (_todo_data.get("analysis") or "").strip()
    _existing_ok = bool(_todo_data.get("analysis_ok"))
    if _existing_analysis and len(_existing_analysis) > 200 and _existing_ok:
        pid_list_pre = [p for p in (todo.get("project_ids") or []) if p]
        primary_pid_pre = (
            _todo_data.get("analysis_primary_project_id")
            or (pid_list_pre[0] if pid_list_pre else "")
        )
        primary_project_pre = all_projects.get(primary_pid_pre) or {}
        print(
            f"[analyzer] resume: todo={todo.get('id', '?')[:14]} already has "
            f"ok analysis ({len(_existing_analysis)} chars) — skipping LLM call",
            flush=True,
        )
        return {
            "todo_id":         todo["id"],
            "project_id":      primary_pid_pre,
            "project_name":    primary_project_pre.get("name", primary_pid_pre),
            "all_project_ids": pid_list_pre,
            "ok":              True,
            "analysis":        _existing_analysis,
            "has_changes":     "no changes needed" not in _existing_analysis.lower(),
            "error":           "",
            "model":           _todo_data.get("analysis_model", "") or "",
            "rounds":          int(_todo_data.get("analysis_rounds", 0) or 0),
            "reproduce":       None,
            "resumed":         True,
        }

    pid_list = [p for p in (todo.get("project_ids") or []) if p]

    # Layer 4 — URL authority override.
    # If the user's message contains a URL whose hostname matches
    # exactly one of this todo's project_ids via domain_urls, pin
    # that project as `primary_pid`. Domain mapping is DB-backed
    # (projects.domain_urls), so it's ground truth — beats whatever
    # order the spec generator listed projects in. Prevents the
    # 2026-04-21 symptom where a student-portal URL was analyzed
    # against Admin Panel because Admin Panel happened to be first
    # in todo.project_ids.
    primary_pid = _pin_project_by_url(user_message, pid_list, all_projects)
    if not primary_pid:
        primary_pid = pid_list[0] if pid_list else ""
    primary_project = all_projects.get(primary_pid) or {}

    other_project_names = [
        (all_projects.get(p, {}) or {}).get("name", p)
        for p in pid_list if p != primary_pid
    ]
    other_projects_full = [
        all_projects.get(p) or {}
        for p in pid_list if p != primary_pid
    ]
    # Phase 5.2 — pull design_grounding from session.data when set
    # by spec_orchestrator (Phase 5.1). Behind same env flag.
    _grounding = None
    _grounding = (session.get("data") or {}).get("design_grounding")

    context = _build_analyzer_context(
        user_message=user_message,
        primary_project=primary_project,
        other_project_names=other_project_names,
        other_projects=other_projects_full,
        tenant_id=tenant_id,
        user_language=_get_user_language(session.get("phone", ""), session),
        design_grounding=_grounding,
    )

    # ── graft-adoption Phase 0 (SHADOW) ── Measure whether the vibe file's
    # wall-clock age-stamp agrees with the atlas's SHA-precise staleness — the
    # one number that decides whether binding vibe freshness to last_indexed_sha
    # is worth building. Log-only, flag-gated, never changes the prompt.
    try:
        from best_practices.loaders import vibe_sha_shadow as _vss  # noqa: PLC0415
        from v2.atlas_freshness import get_atlas_staleness as _gas  # noqa: PLC0415
        _vss(tenant_id, str(primary_pid or ""),
             bool(_gas(session, str(primary_pid or ""))))
    except Exception as _vss_err:  # noqa: BLE001
        _log.debug("vibe_sha_shadow_call_failed", error=str(_vss_err)[:120])
    try:
        from atlas.analyzer_grounding import build_analyzer_atlas_brief  # noqa: PLC0415
        _ws_for_brief = (
            (primary_project or {}).get("workspace_id")
            or session.get("workspace_id")
            or ""
        )
        _t_for_brief = (
            session.get("tenant_id")
            or tenant_id
            or (primary_project or {}).get("tenant_id")
            or ""
        )
        _brief_desc = (todo.get("description") or "")[:4000]
        _brief = build_analyzer_atlas_brief(
            tenant_id=str(_t_for_brief or ""),
            workspace_id=str(_ws_for_brief or ""),
            project_id=str(primary_pid or ""),
            todo_description=_brief_desc,
        ) or ""
        # 2026-05-27: if atlas_freshness flagged this project as
        # stale (background re-index in flight), prepend a warning
        # so the analyzer treats atlas facts as advisory until
        # verified via read_file. The block is empty when the
        # project is fresh, so this is a no-op in the happy path.
        try:
            from v2.atlas_freshness import build_staleness_warning  # noqa: PLC0415
            _stale_warn = build_staleness_warning(session, str(primary_pid or ""))
        except Exception:
            _stale_warn = ""
        if _stale_warn:
            _brief = _stale_warn + ("\n" + _brief if _brief else "")
        if _brief:
            # Prepend so the analyzer reads the brief BEFORE the
            # vibe-files + design-grounding blocks — per doctrine,
            # Atlas grounding is the first thing the model sees.
            context = _brief + "\n" + context
            print(
                f"[analyzer-grounding] todo={todo['id'][:12]} brief "
                f"injected ({len(_brief)} chars)",
                flush=True,
            )
        else:
            print(
                f"[analyzer-grounding] todo={todo['id'][:12]} brief "
                f"empty — atlas had no hits, running as before",
                flush=True,
            )
    except Exception as _brief_err:
        # Non-fatal: log and continue without the brief.
        print(
            f"[analyzer-grounding] todo={todo.get('id', '?')[:12]} "
            f"skipped: {type(_brief_err).__name__}: "
            f"{str(_brief_err)[:160]}",
            flush=True,
        )

    task_text = (
        f"{todo.get('description', '')}\n\n"
        f"Acceptance: {todo.get('acceptance', '')}"
    ).strip()

    # Fire-and-forget progress ping on start.
    try:
        pname = primary_project.get("name", primary_pid)
        if not _todo_reactions_enabled():
            await _safe_wa_send(
                wa_send, session["phone"],
                f"🔍 Analyzing todo: {_short(todo.get('description', ''), 70)} "
                f"(*{pname}*)...",
                session.get("channel", "web") or "web",
                session.get("chat_id", session["phone"]) or session["phone"],
            )
    except Exception:
        pass

    from v2.pipeline_log import analysis_result as _plog_analysis
    from v2.pipeline_log import stage_failed as _plog_fail
    from v2.pipeline_log import stage_start as _plog_start
    _plog_start(
        "ANALYZE_TODO",
        detail=todo.get("description", "")[:80],
        todo_id=todo["id"][:12],
        project=primary_project.get("name", primary_pid),
    )

    # Tag every LLM call inside this analysis with todo + project + stage
    # so admin views can group cost. set_context (not update) so we
    # don't depend on parent context being populated across async hops
    # — see claude_runner.py:1407 for the same fix in the executor.
    # Returns a token we reset in finally so parallel _analyze_todo
    # calls don't bleed into each other.
    from cost import context as _cost_ctx
    _resolved_spec_id = (
        (session.get("data") or {}).get("spec_id")
        or ((session.get("data") or {}).get("todo_pipeline_v2") or {}).get("spec_id")
        or None
    )
    _cost_token = _cost_ctx.set_context(
        spec_id=_resolved_spec_id,
        todo_id=todo.get("id"),
        project_id=primary_pid,
        tenant_id=tenant_id,
        stage="analysis",
    )

    try:
        from v2.agents.unified import run_unified_analysis

        # Reproduce phase runs in parallel with analysis when the todo
        # looks bug-shaped (user message contains a URL targeting a
        # repo that has preview config). For feature todos or repos
        # without preview config, _maybe_launch_reproduce returns None
        # / status=skipped nearly immediately and adds no latency.
        _reproduce_task = _maybe_launch_reproduce(
            todo=todo,
            primary_project=primary_project,
            user_message=user_message,
            session_id=session.get("id"),
        )
        _on_tool, _on_text = _make_progress_callback(
            wa_send=wa_send,
            phone=session["phone"],
            channel=session.get("channel", "web") or "web",
            chat_id=session.get("chat_id", session["phone"]) or session["phone"],
            project_name=primary_project.get("name", primary_pid),
            stage="Analysis",
            session_id=session.get("id", "") or "",
        )
        # 2026-05-16: pass `cancel_check` so the engine's per-round
        # cancel-poll actually fires. Pre-fix the engine's check was
        # dead code (no caller wired one in) — cancelling the session
        # didn't stop the in-flight analysis. The check reads
        # v2_sessions.state with a 2s TTL cache, raises
        # OperationCancelled on terminal states (cancelled/failed/expired).
        # `cancel_check` is a sync `() -> bool` per the engine contract,
        # so wrap our raising check in a try/except → bool.
        _sid_for_cancel = session.get("id", "") or ""

        def _engine_cancel_check() -> bool:
            try:
                from v2.cancellation import get_session_state  # noqa: PLC0415
                return get_session_state(_sid_for_cancel).lower() in {
                    "cancelled", "failed", "expired",
                }
            except Exception:
                return False

        # ── Per-stage chain-walk retry (2026-05-20) ──────────────────
        # Analysis is the highest-leverage stage — a wrong/empty
        # analysis ships a clean non-fix that nothing downstream
        # catches (PR #80: empty analysis → planner improvised a false
        # root cause → bad PR). So when an analysis attempt fails
        # (ok=False — no output, GATE-1 blocked, crash), retry on the
        # NEXT model in the `analysis` stage_model_config chain — not
        # the same model again. The stage fails only after the whole
        # chain (capped at 3) is exhausted.
        # ── 2026-05-25 Phase 1: submit_analysis tool (soft enforcement) ──
        # Mirror of the planner's submit_plan wiring. When
        # analyzer-submit-tool is on, offer a strict-schema
        # `submit_analysis` tool that captures structured output into
        # `_submit_analysis_capture`. If the model calls it, the
        # captured args are reconstructed into the exact markdown
        # downstream parsers (_extract_acceptance_check, _PLAN_FILE_RE,
        # has_changes detector) already accept — drop-in, no
        # downstream code changes. If the model ignores the tool,
        # legacy prompt+parse path remains unchanged.
        _submit_analysis_capture: dict = {}
        _analyzer_extra_tools = None
        try:
            from v2.tool_schemas import (  # noqa: PLC0415
                build_submit_analysis_tool,
                submit_analysis_tool_enabled,
            )
            if submit_analysis_tool_enabled():
                _sat = build_submit_analysis_tool(_submit_analysis_capture)
                if _sat is not None:
                    _analyzer_extra_tools = [_sat]
                    print(
                        f"[analyzer] submit_analysis tool ENABLED for "
                        f"todo={todo['id'][:12]}",
                        flush=True,
                    )
        except Exception as _sat_err:  # noqa: BLE001
            # Non-fatal — legacy prompt+parse path still works.
            print(
                f"[analyzer] submit_analysis tool wiring skipped: "
                f"{type(_sat_err).__name__}: {str(_sat_err)[:160]}",
                flush=True,
            )

        async def _analysis_chain_walk():
            from claude_runner import (  # noqa: PLC0415
                _get_litellm_fallback,
                _get_litellm_model,
            )
            from v2.agents.analysis_gate_corrective import build_analysis_corrective_block  # noqa: PLC0415
            _model, _provider = _get_litellm_model("analysis")
            _ATTEMPT_CAP = 3
            _last, _corrective = None, ""
            _tried: list[str] = []
            for _attempt in range(1, _ATTEMPT_CAP + 1):
                if not _model:
                    break
                _tried.append(_model)
                print(
                    f"[analysis-retry] todo={todo['id'][:12]} attempt "
                    f"{_attempt}/{_ATTEMPT_CAP} model={_model}",
                    flush=True,
                )
                _r = await run_unified_analysis(
                    task=task_text + _corrective,
                    project_id=primary_pid,
                    project=primary_project,
                    context=context,
                    tenant_id=tenant_id,
                    session_id=session["id"],
                    on_tool_call=_on_tool,
                    on_text=_on_text,
                    cancel_check=_engine_cancel_check,
                    model_override=(_model, _provider),
                    extra_tools=_analyzer_extra_tools,
                )
                # If the model called submit_analysis, the captured args ARE the
                # structured analysis — reconstruct into the markdown downstream parsers accept.
                if _submit_analysis_capture:
                    from v2.tool_schemas import (  # noqa: PLC0415
                        reconstruct_analysis_markdown,
                    )
                    _reconstructed = reconstruct_analysis_markdown(_submit_analysis_capture)
                    if _reconstructed:
                        _r.analysis = _reconstructed
                        _r.has_changes = not bool(
                            _submit_analysis_capture.get("no_changes")
                        )
                        # If we got here via the tool path the model
                        # produced a usable diagnosis even if the engine
                        # marked the attempt failed (rare). Treat tool-
                        # captured output as authoritative for ok.
                        _r.ok = True
                        _r.error = ""
                        print(
                            f"[analyzer] submit_analysis CAPTURED for "
                            f"todo={todo['id'][:12]} "
                            f"(changes={len(_submit_analysis_capture.get('proposed_changes') or [])}, "
                            f"no_changes={_submit_analysis_capture.get('no_changes')}, "
                            f"analysis_chars={len(_reconstructed)})",
                            flush=True,
                        )
                _last = _r
                if _r.ok:
                    return _r
                # Customer cancelled mid-retry — stop, don't burn the chain.
                if _engine_cancel_check():
                    return _r
                # Feed WHY this attempt was gate-rejected into the NEXT attempt's task.
                _corrective = build_analysis_corrective_block(_r.error)
                # Walk to the next model in the priority chain.
                _model, _provider = _get_litellm_fallback(_model, "analysis")
            if _last is None:
                from v2.agents.unified import UnifiedResult  # noqa: PLC0415
                return UnifiedResult(
                    ok=False,
                    error="no analysis model available in stage_model_config",
                )
            if not _last.ok:
                print(
                    f"[analysis-retry] todo={todo['id'][:12]} chain "
                    f"exhausted — tried {_tried}",
                    flush=True,
                )
                # Customer-facing reason — no raw model IDs.
                _last.error = (
                    f"analysis could not be completed after {len(_tried)} "
                    f"attempt(s) — {_last.error or 'the model produced no usable diagnosis'}"
                )
            return _last

        # return_exceptions=True so a reproduce crash doesn't cancel the
        # main analysis (founder rule: no auto-kill of running tasks).
        _gathered = await asyncio.gather(
            _analysis_chain_walk(), _reproduce_task, return_exceptions=True
        )
        result, reproduce_result = _gathered[0], _gathered[1]
        if isinstance(result, BaseException):
            # Re-raise the analysis failure — that's a real failure for
            # this todo (caller's gather will catch it as one element).
            raise result
        if isinstance(reproduce_result, BaseException):
            print(
                f"[spec_pipeline] reproduce crashed (non-blocking): "
                f"{reproduce_result!r}",
                flush=True,
            )
            reproduce_result = None
        out = {
            "todo_id": todo["id"],
            "project_id": primary_pid,
            "project_name": primary_project.get("name", primary_pid),
            "all_project_ids": pid_list,
            "ok": result.ok,
            "analysis": result.analysis or "",
            "has_changes": result.has_changes,
            "error": result.error or "",
            "model": result.model or "",
            "rounds": result.rounds,
        }
        if reproduce_result is not None:
            # PreviewResult (image-based previews, 792bba4) carries no
            # `evidence` field — the pre-rewrite Playwright result did.
            # getattr keeps this robust if the shape evolves again.
            out["reproduce"] = {
                "status":      reproduce_result.status,
                "preview_url": reproduce_result.preview_url,
                "summary":     reproduce_result.summary,
                "evidence":    getattr(reproduce_result, "evidence", ""),
            }
        _plog_analysis(
            todo_id=todo["id"],
            ok=result.ok,
            rounds=result.rounds,
            model=result.model or "",
            summary=(result.analysis or "")[:200],
            error=result.error or "",
        )

        # ── Atlas telemetry (Phase 1 of expert doctrine 2026-05-24) ──
        # Counterpart to the executor-side telemetry in claude_runner.
        # We track per-analysis whether the Atlas Analysis Brief was
        # injected, how many rounds the analyzer took, and how many
        # `ATLAS GAP:` reports the model emitted. Combined with the
        # executor counters this answers: "did Atlas reduce blind
        # discovery?" — the load-bearing question per the doctrine.
        try:
            _ana_pre_grounded = "ATLAS ANALYSIS BRIEF" in (context or "")
            _ana_gaps = (result.analysis or "").count("ATLAS GAP:")
            _spec_for_tel = (
                (session.get("data") or {}).get("spec_id")
                or ((session.get("data") or {}).get("todo_pipeline_v2") or {}).get("spec_id")
                or ""
            )
            print(
                f"[atlas.telemetry] stage=analyzer "
                f"spec={str(_spec_for_tel)[:14]} todo={todo['id'][:14]} "
                f"project={primary_pid[:14]} "
                f"atlas_pre_grounded={_ana_pre_grounded} "
                f"rounds={result.rounds} "
                f"ok={result.ok} "
                f"analysis_chars={len(result.analysis or '')} "
                f"atlas_gap_reports={_ana_gaps}",
                flush=True,
            )
        except Exception as _tel_err:  # noqa: BLE001
            # Telemetry MUST NEVER break the analyzer.
            print(
                f"[atlas.telemetry] analyzer emit failed: "
                f"{type(_tel_err).__name__}: {str(_tel_err)[:160]}",
                flush=True,
            )

        return out
    except Exception as e:
        import traceback
        traceback.print_exc()
        _plog_fail("ANALYZE_TODO", error=f"{type(e).__name__}: {str(e)[:200]}", todo_id=todo["id"][:12])
        return {
            "todo_id": todo["id"],
            "project_id": primary_pid,
            "project_name": primary_project.get("name", primary_pid),
            "all_project_ids": pid_list,
            "ok": False,
            "analysis": "",
            "has_changes": False,
            "error": f"{type(e).__name__}: {str(e)[:300]}",
            "model": "",
            "rounds": 0,
        }
    finally:
        _cost_ctx.reset(_cost_token)


async def _maybe_launch_reproduce(
    *,
    todo: dict,
    primary_project: dict,
    user_message: str,
    session_id: str | None,
):
    """Return an awaitable that produces a PreviewResult-or-None.

    Short-circuits when preview is not enabled, the project has no
    repo slug, or no URL appears in the user message. Resolved to
    None when skipped so the caller can branch cleanly."""
    try:
        from v2.orchestration import preview_phases as _pp
    except Exception:
        return None
    repo = _project_repo_slug(primary_project)
    if not repo:
        return None
    url = _first_url(user_message)
    if not url:
        return None
    from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
    branch = await aresolve_clone_branch(repo, primary_project.get("default_branch"),
                                         project_id=primary_project.get("id") or "",
                                         site="reproduce")
    spec = {
        "id": todo.get("id", ""),
        "raw_text": user_message,
        "url": url,
    }
    try:
        return await _pp.reproduce_bug(
            repo=repo, branch=branch, spec=spec, session_id=session_id,
        )
    except Exception as e:
        print(f"[spec_pipeline] reproduce failed for {repo}: {e}", flush=True)
        return None


def _truncate_path_smart(path: str, *, max_len: int = 72) -> str:
    """Truncate a long file path while ALWAYS preserving the basename
    + extension. The previous hard `[:60]` truncation lopped off
    extensions on long paths (e.g. `course-card.component.ts` →
    `course-card.c`), making `.ts` / `.html` / `.scss` edits look
    identical to the customer.

    Strategy: if the path fits, return as-is. Otherwise keep the
    full basename and ellipsis-fill from the front. If even the
    basename is longer than `max_len`, fall back to the basename
    truncated from the LEFT (so the extension is always visible).
    """
    p = (path or "").strip()
    if len(p) <= max_len:
        return p
    # Always preserve the last path segment (filename + extension).
    sep = "/" if "/" in p else "\\"
    base = p.rsplit(sep, 1)[-1] if sep in p else p
    if len(base) >= max_len - 3:
        # Even the basename is too long — keep the right side so the
        # extension is preserved. Customer sees `…component.ts` not
        # `course-card.c`.
        return "…" + base[-(max_len - 1):]
    # Reserve `…/` (2 chars) before the basename.
    head_budget = max_len - len(base) - 2
    if head_budget <= 0:
        return "…/" + base
    return p[:head_budget] + "…/" + base


def _project_repo_slug(project: dict) -> str:
    """Extract an `owner/repo` slug from a project record. Tries:
      1. direct field: github_repo_full / repo_full
      2. URL field: github_url / repo_url (parsed)
      3. `repos` dict — first value (string URL or dict with `url`)
         — added 2026-05-10 because Studyportal-shape projects don't
         carry the direct slug field but DO carry a `repos` dict that
         claude_runner uses for cloning. L-heavy finalize was failing
         "no github repo configured" while the same project's branch
         pushed fine via the same `repos` dict.
    """
    if not isinstance(project, dict):
        return ""
    slug = (project.get("github_repo_full") or project.get("repo_full") or "").strip()
    if slug and "/" in slug:
        return slug
    # Probe the `repos` dict (claude_runner's shape). Values may be:
    #   "owner/repo"                                 (bare slug — B2b Servicee)
    #   "https://github.com/owner/repo.git"          (full URL — Studyportal)
    #   "git@github.com:owner/repo.git"              (SSH URL)
    #   {"url": "..."}                               (dict wrapper)
    raw_from_repos = ""
    repos = project.get("repos") or {}
    if isinstance(repos, dict) and repos:
        _raw = next(iter(repos.values())) or ""
        if isinstance(_raw, dict):
            _raw = _raw.get("url", "") or ""
        raw_from_repos = str(_raw).strip()
    url = (project.get("github_url") or project.get("repo_url") or "").strip() or raw_from_repos
    if url:
        import re as _re
        cand = url
        if cand.startswith("git@github.com:"):
            cand = "https://github.com/" + cand[len("git@github.com:"):]
        # Try the URL pattern first (catches https/ssh github URLs).
        m = _re.search(r"github\.com[:/]([^/\s]+/[^/\s.]+?)(?:\.git)?(?:/|$)", cand)
        if m:
            return m.group(1)
        # Bare-slug shape: just `owner/repo` with no protocol prefix.
        # Strip a `.git` suffix if present and validate it looks like a slug.
        bare = cand.removesuffix(".git").strip("/")
        if "/" in bare and " " not in bare and "://" not in bare and bare.count("/") == 1:
            return bare
    return ""


def _first_url(text: str) -> str:
    for m in _URL_RE.finditer(text or ""):
        return m.group(0).rstrip(".,;:!?)")
    return ""


def _extract_urls(text: str) -> list[str]:
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:!?")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _pin_project_by_url(
    user_message: str,
    candidate_pids: list[str],
    all_projects: dict,
) -> str:
    """Pick the project_id whose domain_urls matches a hostname in
    the user's message. Returns "" if no unambiguous match.

    Only considers `candidate_pids` — i.e. projects the spec
    generator attached to this todo. If the generator missed the
    URL-owning project entirely, Layer 3 (spec_generator._inject_
    missing_projects) will have added it before we get here.
    """
    if not user_message or not candidate_pids:
        return ""

    hosts: list[str] = []
    for m in _URL_RE.finditer(user_message):
        url = m.group(0).rstrip(".,;:!?)")
        try:
            host = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
        except Exception:
            continue
        host = (host or "").strip().lower()
        if host:
            hosts.append(host)

    if not hosts:
        return ""

    for pid in candidate_pids:
        proj = all_projects.get(pid) or {}
        domains = [(d or "").strip().lower() for d in (proj.get("domain_urls") or [])]
        for h in hosts:
            if h in domains:
                return pid
    return ""


_LANG_NAME_FULL = {
    "ar": "Arabic",
    "tr": "Turkish",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "fa": "Persian",
    "pt": "Portuguese",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "it": "Italian",
}


def _get_user_language(phone: str, session: dict | None = None) -> str:
    """Resolve the customer's reply language, cross-process-safe.

    Runs in the background `worker` container — a DIFFERENT process from
    the API worker that got the inbound message, so the old per-process
    `main._phone_lang_cache` read was always empty here (2026-10-19 bug).
    Delegate to `session_manager.reply_lang` (persisted `[lang:xx]` tag on
    the shared session row; lang-from-session). Falls back to 'en'."""
    return session_manager.reply_lang(phone, session=session)


# best-practices/vibe loaders moved to the neutral best_practices.loaders so
# the API edge can use them without importing Core. Re-exported for this
# module's analyzer/planner call sites and back-compat.
from best_practices.loaders import (  # noqa: E402,F401
    _detect_framework_for_best_practices,
    _load_framework_best_practices,
    _load_project_vibe_context,
)


def _build_analyzer_context(
    *,
    user_message: str,
    primary_project: dict,
    other_project_names: Optional[list[str]] = None,
    extra: str = "",
    user_language: str = "en",
    require_acceptance_check: bool = True,
    tenant_id: str = "",
    other_projects: Optional[list[dict]] = None,
    other_vibe_max_chars: Optional[int] = None,
    design_grounding: Optional[dict] = None,
) -> str:
    """Stitch the analyzer's context block.

    Always includes:
      - The project's vibe files (CLAUDE.md / AGENTS.md) for the
        primary project AND each cross-project reference, so the
        analyzer/planner know the actual stack/conventions before
        naming files (2026-05-06: customer's Angular project hit
        plan_incomplete_block because the planner emitted generic
        TypeScript paths without reading the project's vibe files).
      - The user's original message verbatim (so URLs + repro steps
        aren't lost in spec/todo paraphrase).
      - Explicit URL-tracing instructions when URLs are detected:
        identify the frontend route/component that serves each URL,
        then trace fetch/axios/SignalR calls to the backend endpoint.
        This is the behaviour V1/V2 got for free by feeding the raw
        message into the analyzer; the spec-first pipeline was
        filtering it out.
    """
    parts: list[str] = []

    # Vibe files first — the analyzer should see framework + project
    # conventions before any other context. tenant_id may be empty
    # in legacy/test call sites; _load_project_vibe_context returns
    # "" gracefully in that case.
    if tenant_id:
        primary_vibe = _load_project_vibe_context(primary_project, tenant_id, consumer="analyzer_planner")
        if primary_vibe:
            parts.append(primary_vibe)
        for op in (other_projects or []):
            op_vibe = _load_project_vibe_context(
                op, tenant_id,
                max_chars_per_file=other_vibe_max_chars or 20000, design=False, consumer="analyzer_ref")
            if op_vibe:
                parts.append(op_vibe)

    # ── Phase 5.2: Design grounding (canonical brand tokens) ───────
    # If spec_orchestrator extracted design_grounding at spec-gen time
    # (Phase 5.1), render it here as an authoritative reference. The
    # analyzer/planner MUST use these values verbatim — no invention,
    # no Tailwind-default colors, no admin-panel-derived hex.
    if design_grounding and isinstance(design_grounding, dict):
        gb_lines = ["## Design grounding (AUTHORITATIVE — use these values)"]
        bs_name = design_grounding.get("brand_source_name") or ""
        bs_repo = design_grounding.get("brand_source_repo") or ""
        if bs_name or bs_repo:
            gb_lines.append(
                f"Source: {bs_name}"
                + (f" ({bs_repo})" if bs_repo else "")
            )
        tokens = design_grounding.get("tokens") or {}
        colors = tokens.get("colors") or {}
        if colors:
            gb_lines.append("\n### Color tokens")
            gb_lines.append("Use ONLY these CSS custom properties / hex values. Do NOT introduce new hex literals or Tailwind default-palette classes.")
            for name, hex_val in sorted(colors.items()):
                gb_lines.append(f"- `--{name}`: `{hex_val}`")
        fonts = tokens.get("fonts") or []
        if fonts:
            gb_lines.append("\n### Font stack")
            gb_lines.append("Use ONLY these font families:")
            for f in fonts[:8]:
                gb_lines.append(f"- {f}")
        tw = design_grounding.get("tailwind") or {}
        if tw.get("exists"):
            gb_lines.append("\n### Tailwind config")
            gb_lines.append(
                f"Tailwind is configured at `{tw.get('config_path')}` "
                f"with prefix `{tw.get('prefix') or ''}`. "
                "Use existing utility classes (with prefix) only — do NOT "
                "invent new utility classes from the default palette."
            )
        else:
            gb_lines.append(
                "\n### Tailwind\nNo `tailwind.config.js` in brand source. "
                "Do NOT emit `tw-*` classes unless creating the config in "
                "this milestone."
            )
        token_files = design_grounding.get("tokens_file_paths") or []
        if token_files:
            gb_lines.append(
                "\n### Tokens file(s)\n"
                + "\n".join(f"- `{p}`" for p in token_files)
            )
        gb_lines.append(
            "\nIf you need a value not listed above, STOP and surface it "
            "as a question — do not invent."
        )
        parts.append("\n".join(gb_lines))

    if user_message:
        parts.append("## Original user request\n" + user_message.strip())

    urls = _extract_urls(user_message)
    if urls:
        url_block = ["## URLs to trace"]
        for u in urls:
            url_block.append(f"- {u}")
        url_block.append(
            "\nFor each URL above:\n"
            "1. Identify the frontend route / component that serves "
            "that path (match the URL path against the router config "
            "or page/route files in the relevant project).\n"
            "2. Open that component and trace every network call "
            "(fetch / axios / SignalR) it triggers — quote file paths "
            "+ line numbers.\n"
            "3. Follow those calls to the backend handler (controller / "
            "service) and identify authorization, validation, and "
            "data-access layers they hit.\n"
            "4. If you cannot map a URL to code, state that explicitly "
            "— do NOT invent endpoints or hallucinate components."
        )
        parts.append("\n".join(url_block))

    if other_project_names:
        parts.append(
            "## Cross-project hint\n"
            "This work also touches: "
            + ", ".join(other_project_names)
            + ". Check cross-project references (shared models, API "
            "contracts, auth middleware) while analyzing."
        )

    # Goal-driven execution (Karpathy rule 4): require a verifiable
    # success criterion on every ANALYSIS (not planning) run, so the
    # executor has a concrete target instead of a prose instruction.
    # Planner calls reuse this helper but pass
    # require_acceptance_check=False — planners emit diffs, analyzers
    # emit acceptance criteria.
    if require_acceptance_check:
        parts.append(
            "## Acceptance check (REQUIRED)\n"
            "End your analysis with a section titled exactly "
            "`## Acceptance check`. This section is shown directly "
            "to the customer — a non-technical product owner who "
            "uses the live product, not a developer. Write it as "
            "plain steps they can follow themselves in their "
            "browser or app, in their own language.\n\n"
            "Use this shape:\n\n"
            "```\n"
            "## Acceptance check\n"
            "Before:\n"
            "  <one or two plain steps the customer takes today "
            "that show the broken behaviour, and what they see>\n"
            "After:\n"
            "  <the same steps, after the change is shipped, and "
            "what they should see instead>\n"
            "```\n\n"
            "Rules:\n"
            "- Steps must be things a non-technical user does in "
            "the live product: open a page, click a button, type "
            "something, watch the result. Describe the visible, "
            "user-facing outcome.\n"
            "- FORBIDDEN inside the steps: DevTools, browser "
            "console, Network tab, Heap Snapshot, Lighthouse, any "
            "shell/CLI command (curl, npm, ng, dotnet, pytest, "
            "git…), test names, file paths, code snippets, log "
            "output, HTTP status codes, build configurations. The "
            "customer cannot run any of those.\n"
            "- Do NOT include a `Type:` line, an `Expected:` line, "
            "or any other meta label — just `Before:` and `After:` "
            "with plain prose steps underneath.\n"
            "- Write the acceptance check IN THE SAME LANGUAGE as "
            "the rest of your analysis. Match the customer's "
            "wording for screens, buttons, and features.\n"
            "- Do NOT invent UI elements, screens, or buttons. "
            "Reference only things you verified exist."
        )

    if extra:
        parts.append(extra.strip())

    if user_language and user_language != "en":
        _lang_full = _LANG_NAME_FULL.get(user_language, user_language)
        parts.append(
            f"## Output language\n"
            f"Write the prose sections of your output (Root Cause, "
            f"Investigation Summary, What I traced, narrative "
            f"paragraphs) IN {_lang_full}. Keep these strictly in "
            f"English: file paths, function/class/variable names, "
            f"HTTP methods, CLI commands, code snippets, log lines, "
            f"JSON keys, and the '**Changes:**' + '**File:**' markers."
        )

    return "\n\n".join(p for p in parts if p.strip())


def _write_todo_analysis(todo_id: str, result: dict) -> None:
    """Store the analyzer output on the todo row so later stages can
    read it without re-running the analyzer. Also extracts the
    acceptance-check block so the executor can reference it as a
    verification target (Karpathy rule 4 — goal-driven execution)."""
    analysis_text = result.get("analysis", "") or ""
    new_ok = bool(result.get("ok"))

    # 2026-05-25 — refuse to wipe a good cached analysis with an empty
    # failure. Incident: spec_8fed9931 todo_4b793cd5b. DAG-parallel
    # retry re-ran the analyzer from a stale todo snapshot, the engine
    # cancel_check fired at round 1 (sibling milestone had flipped
    # session.state='failed'), and the empty UnifiedResult overwrote the
    # 4207-char success that attempt 1 had just persisted. The merge
    # semantics (jsonb || jsonb) make the new write win, so the guard
    # has to live here. Belt-and-suspenders to the per-attempt todo
    # refresh in _run_one_todo_parallel_v2.
    if not new_ok and not analysis_text.strip():
        try:
            with db.get_cursor() as _cur_chk:
                _cur_chk.execute(
                    "SELECT data->>'analysis_ok' AS ok, "
                    "       length(coalesce(data->>'analysis','')) AS alen "
                    "FROM todos WHERE id = %s",
                    (todo_id,),
                )
                _row = _cur_chk.fetchone()
                if _row and (_row.get("ok") or "").lower() == "true" and int(_row.get("alen") or 0) > 200:
                    print(
                        f"[_write_todo_analysis] REFUSING to overwrite cached "
                        f"analysis_ok=True ({_row.get('alen')} chars) with "
                        f"empty failure for todo={todo_id[:14]} "
                        f"(err={(result.get('error') or '')[:120]!r})",
                        flush=True,
                    )
                    return
        except Exception as _chk_err:
            print(
                f"[_write_todo_analysis] guard check failed for "
                f"{todo_id[:14]}: {_chk_err} — proceeding with write",
                flush=True,
            )

    acceptance = _extract_acceptance_check(analysis_text)
    payload: dict = {
        "analysis": analysis_text[:200000],
        "analysis_ok": new_ok,
        "analysis_error": result.get("error", "")[:500],
        "analysis_model": result.get("model", ""),
        "analysis_rounds": int(result.get("rounds", 0) or 0),
        "analysis_primary_project_id": result.get("project_id", ""),
        "acceptance_check": acceptance[:20000],
    }
    reproduce = result.get("reproduce")
    if isinstance(reproduce, dict) and reproduce.get("status") and reproduce["status"] != "skipped":
        payload["reproduce"] = {
            "status":      reproduce.get("status", ""),
            "preview_url": reproduce.get("preview_url", ""),
            "summary":     (reproduce.get("summary") or "")[:4000],
        }
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE todos SET "
            "data = COALESCE(data, '{}'::jsonb) || %s::jsonb, "
            "updated_at = NOW() "
            "WHERE id = %s",
            (json.dumps(payload), todo_id),
        )


# ─────────────────────────────────────────────────────────────────────
# Entry 2 — analyses approved → run plans in parallel
# ─────────────────────────────────────────────────────────────────────


async def on_analyses_approved(
    *,
    session: dict,
    spec: dict,
    approved_indices: list[int],
    wa_send: Callable,
) -> None:
    """approved_indices: 1-indexed positions in the analyses batch the
    user greenlit. Empty + scope=all → every analyzed todo.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    tenant_id = session.get("tenant_id", "") or ""
    workspace_id = session.get("workspace_id", "") or ""

    data = _session_data(session)
    analyzed_ids = list((data.get("ctx") or {}).get("analyzed_todo_ids") or [])
    if not analyzed_ids:
        # Fallback: re-read from spec.
        analyzed_ids = [t["id"] for t in list_todos_for_spec(spec["id"])
                        if (t.get("state") or "pending") not in ("cancelled", "skipped")]

    if approved_indices:
        # 1-indexed selection
        picked = [analyzed_ids[i - 1] for i in approved_indices
                  if 1 <= i <= len(analyzed_ids)]
    else:
        picked = list(analyzed_ids)

    if not picked:
        await _safe_wa_send(
            wa_send, phone,
            "No analyses approved. Send a fresh intent when ready.",
            channel, chat_id,
        )
        session_manager.update(sid, state="spec_pending_approval")
        return

    # Mark the NON-picked as skipped.
    for tid in analyzed_ids:
        if tid not in picked:
            update_todo(tid, state="skipped", data={"skip_reason": "not in approved analyses scope"})

    # Create milestones for picked todos — one per project_id — then
    # plan each milestone in parallel.
    session_manager.update(sid, state=STATE_PLANNING_MILESTONES)
    print(f"[pipeline] ▶ PLANNING started — {len(picked)} todo(s) approved | session={sid[:12]}", flush=True)
    from v2.pipeline_log import stage_start as _ps
    _ps("PLANNING", detail=f"Planning {len(picked)} todo(s) in parallel", session_id=sid[:12])
    if not _todo_reactions_enabled():
        await _safe_wa_send(
            wa_send, phone,
            "🗺️ Planning milestones in parallel...",
            channel, chat_id,
        )

    all_projects = _load_projects_json("projects") or {}
    todos_by_id = {t["id"]: t for t in list_todos_for_spec(spec["id"])}

    # Fan out: one planning task per (todo, project_id) pair.
    #
    # Bug #132: pre-fix there was no upper bound on the fan-out. A spec
    # with 20 todos × 5 projects = 100 concurrent LLM calls overwhelms
    # Bedrock TPM and gets the whole batch rate-limited. Now we cap
    # parallel plans via a semaphore (default 5, env-tunable).
    import os as _os_plan_cap
    _max_plan_concurrent = max(1, int(_os_plan_cap.getenv("SQ_MAX_CONCURRENT_PLANS", "5")))
    _plan_sem = asyncio.Semaphore(_max_plan_concurrent)

    async def _bounded_plan(*, session, milestone, todo, project, wa_send, user_message):
        async with _plan_sem:
            return await _plan_milestone(
                session=session, milestone=milestone, todo=todo,
                project=project, wa_send=wa_send,
                user_message=user_message,
            )

    user_message = (spec.get("user_message") or "").strip()
    plan_tasks = []
    milestones_to_plan: list[dict] = []
    for tid in picked:
        todo = todos_by_id.get(tid)
        if not todo:
            continue
        for pid in (todo.get("project_ids") or []):
            ms = _ensure_milestone(
                todo=todo, project_id=pid,
                tenant_id=tenant_id, workspace_id=workspace_id,
                session_id=sid, phone=phone,
            )
            if not ms:
                continue
            milestones_to_plan.append(ms)
            plan_tasks.append(_bounded_plan(
                session=session, milestone=ms, todo=todo,
                project=all_projects.get(pid) or {},
                wa_send=wa_send,
                user_message=user_message,
            ))

    if not plan_tasks:
        await _safe_wa_send(
            wa_send, phone,
            "No milestones to plan — spec has no project targets.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_FAILED)
        update_spec(spec["id"], state="failed")
        return

    # return_exceptions=True so one crashed plan doesn't cancel siblings.
    # Founder rule: NO auto-kill of running tasks.
    raw_plan_results = await asyncio.gather(*plan_tasks, return_exceptions=True)
    plan_results: list[dict] = []
    for idx, res in enumerate(raw_plan_results):
        if isinstance(res, BaseException):
            _ms = milestones_to_plan[idx] if idx < len(milestones_to_plan) else {}
            _mid = _ms.get("id", f"milestone_{idx}")
            print(
                f"[spec_pipeline] _plan_milestone crashed for {_mid}: {res!r}",
                flush=True,
            )
            plan_results.append({
                "milestone_id": _mid,
                "plan_text": "",
                "error": f"plan_crashed: {type(res).__name__}: {str(res)[:200]}",
                "blocked": True,
                "blocked_reason": "Plan generation crashed — see error above.",
            })
        else:
            plan_results.append(res)

    # Persist each plan onto its milestone.
    _plan_ok = sum(1 for r in plan_results if r.get("ok"))
    _plan_fail = len(plan_results) - _plan_ok
    print(f"[pipeline] ✅ PLANNING done — {_plan_ok} ok / {_plan_fail} failed | session={sid[:12]}", flush=True)
    for res in plan_results:
        _pstatus = "✅" if res.get("ok") else ("🚫" if res.get("blocked") else "❌")
        _pdesc = (res.get("plan_text") or res.get("error") or res.get("blocked_reason") or "")[:100].replace("\n", " ")
        print(f"[pipeline]   {_pstatus} milestone={res.get('milestone_id','?')[:12]} project={res.get('project_name','?')} — {_pdesc}", flush=True)
        try:
            _write_milestone_plan(
                res["milestone_id"],
                res.get("plan_text", ""),
                res.get("error", ""),
                no_diff=bool(res.get("no_diff")),
                no_diff_reason=res.get("no_diff_reason", "") or "",
                ask_user=bool(res.get("ask_user")),
                ask_user_question=res.get("ask_user_question", "") or "",
                blocked=bool(res.get("blocked")),
                blocked_reason=res.get("blocked_reason", "") or "",
            )
        except Exception as e:
            print(f"[spec_pipeline] _write_milestone_plan failed: {e}", flush=True)

    _set_session_ctx(sid, {
        "pipeline_stage": "plans",
        "planned_milestone_ids": [r["milestone_id"] for r in plan_results],
    })
    session_manager.update(sid, state=STATE_PLANS_PENDING_APPROVAL)

    msg = _format_plans_batch(
        plan_results, milestones_to_plan, todos_by_id, all_projects,
        spec_ref=(spec.get("ref_code") or ""),
    )
    try:
        await wa_send(phone, msg, channel, chat_id)
        session_manager.mark_delivered(sid)
    except Exception as e:
        print(f"[spec_pipeline] plans batch send failed: {e}", flush=True)


def _ensure_milestone(
    *,
    todo: dict, project_id: str, tenant_id: str, workspace_id: str,
    session_id: str, phone: str,
) -> Optional[dict]:
    """Return an existing milestone row for (todo, project_id) if one
    already exists (e.g. from a prior plan gate re-run), else create a
    fresh one."""
    for existing in list_milestones_for_todo(todo["id"]):
        if existing.get("project_id") == project_id:
            return existing
    return create_milestone_for_todo(
        todo_id=todo["id"], project_id=project_id, owner_id=phone,
        tenant_id=tenant_id, workspace_id=workspace_id,
        session_id=session_id,
        title=(todo.get("description") or "")[:256],
        original_text=(todo.get("description") or "")[:4000],
        status="planning",
    )


def _planner_xproject_vibe(session: dict, project: dict, todo: dict):
    """P2 (harness fix): the SAME-TODO sibling projects' (names, full dicts,
    vibe char-cap) for the planner, or (None, None, None) when the flag is off
    or there are no siblings.

    Pre-fix the top-level planner got other_projects=None → ZERO sibling
    conventions, so on a cross-project todo it named files/paths for a sibling
    repo whose stack/rules it never saw (the exact class the analyzer's
    cross-project vibe load was added to prevent). Vibe is capped at 4K/file
    (vs the analyzer's 20K) to bound the planner prompt. Flag
    `planner_xproject_vibe` / planner-xproject-vibe, default OFF
    (shadow-first — measure the token delta before flipping). Never raises."""
    try:
        _xp_on = False
        if not _xp_on:
            from flags import is_on as _is_on  # noqa: PLC0415
            _xp_on = _is_on("planner_xproject_vibe",
                            tenant_id=(session.get("tenant_id") or None),
                            default=True)
        if not _xp_on:
            return None, None, None
        prim = (project or {}).get("id", "")
        sib = [p for p in (todo.get("project_ids") or []) if p and p != prim]
        if not sib:
            return None, None, None
        allp = _load_projects_json("projects") or {}
        names = [(allp.get(p, {}) or {}).get("name", p) for p in sib]
        full = [(allp.get(p) or {}) for p in sib]
        return names, full, 4000
    except Exception as _xp_err:  # noqa: BLE001
        _log.warning("planner_xproject_vibe_skipped", error=str(_xp_err)[:160])
        return None, None, None


async def _plan_milestone(
    *,
    session: dict, milestone: dict, todo: dict, project: dict,
    wa_send: Callable,
    user_message: str = "",
    merged_analysis: bool = False,
    sibling_branches: Optional[dict] = None,
    all_projects: Optional[dict] = None,
    _planner_tier: Optional[dict] = None,
) -> dict:
    """Generate a plan (concrete diffs) for one milestone.

    `merged_analysis=True` means the separate analysis stage was skipped and
    this planner must do the analysis reasoning IN ITS OWN loop (the cost-lever
    merge) — combined instructions are appended to its context below.

    Reuses run_unified_analysis in 'plan mode': the analyzer is already
    capable of emitting a Changes section with file-level diffs. We
    feed it the todo + prior analysis and extract the Changes block.
    """
    if _planner_tier is None and _pt.haiku_first_enabled(session.get("tenant_id") or milestone.get("tenant_id") or ""):
        return await _pt.run_tiered(  # tier decision + Sonnet line of defense
            _plan_milestone, session=session, milestone=milestone, todo=todo, project=project,
            wa_send=wa_send, user_message=user_message, merged_analysis=merged_analysis,
            sibling_branches=sibling_branches, all_projects=all_projects)
    # ── 2026-05-16 resume short-circuit ─────────────────────────────
    # Recovery agent (`v2.recovery_agent._run_stranded_scan`) preserves
    # `milestone.plan` when the planner already produced valid output
    # and only execution needs to re-run. If we re-enter planning with
    # a non-empty, non-erroring plan, skip the LLM call entirely and
    # return the existing plan. Saves ~one Qwen round + avoids the
    # degeneration loop window. Returning a synthetic ok=True result
    # mirrors the shape the rest of this function would produce.
    _existing_plan = (milestone.get("plan") or "").strip()
    _ms_data = milestone.get("data") or {}
    _existing_plan_error = ""
    if isinstance(_ms_data, dict):
        _existing_plan_error = (_ms_data.get("plan_error") or "").strip()
    _existing_plan_error = _existing_plan_error or _mig.resume_block_reason(_existing_plan, _ms_data, _extract_plan_file_paths)
    if _existing_plan and not _existing_plan_error:
        print(
            f"[planner] resume: milestone={milestone.get('id', '?')[:14]} "
            f"already has plan ({len(_existing_plan)} chars) — skipping "
            f"planner LLM call",
            flush=True,
        )
        return {
            "ok": True,
            "plan_text": _existing_plan,
            "error": "",
            "no_diff": False,
            "no_diff_reason": "",
            "ask_user": False,
            "ask_user_question": "",
            "blocked": False,
            "blocked_reason": "",
            "resumed": True,
        }

    # ── P2.2: cumulative planning-round budget (per todo, across re-fires) ──
    # The resume short-circuit above already returns when a USABLE plan exists.
    # Reaching here on a re-fire means this todo has been re-planned without a
    # usable plan. If it has already spent its cumulative planning budget, stop
    # thrashing and escalate honestly to a human instead of running yet another
    # chain + recovery cascade (the measured 34%-of-compute tail). Budget is
    # ops-tunable (planning_total_budget); default 400 = no-op on current
    # traffic — tuned DOWN live under completion monitoring.
    from v2 import planning_budget  # noqa: PLC0415
    _pb_tenant = (session.get("tenant_id") if isinstance(session, dict) else "") \
        or milestone.get("tenant_id") or (project or {}).get("tenant_id") or ""
    if planning_budget.exhausted(milestone, _pb_tenant):
        _pb_used = planning_budget.used(milestone)
        _pb_reason = (
            f"planning budget exhausted — {_pb_used} rounds across prior "
            f"attempts without a usable plan; escalated to human review"
        )
        print(
            f"[planner] P2.2 BUDGET EXHAUSTED milestone="
            f"{milestone.get('id', '?')[:14]}: {_pb_used} cumulative rounds",
            flush=True,
        )
        _write_milestone_plan(
            milestone["id"], "",
            f"planning_rounds_budget_exhausted: {_pb_used} rounds",
            blocked=True, blocked_reason=_pb_reason,
        )
        return {
            "ok": False,
            "plan_text": "",
            "error": f"planning_rounds_budget_exhausted: {_pb_used} rounds",
            "no_diff": False,
            "no_diff_reason": "",
            "ask_user": False,
            "ask_user_question": "",
            "blocked": True,
            "blocked_reason": _pb_reason,
        }

    todo_data = todo.get("data") or {}
    prior_analysis = (todo_data.get("analysis") or "")[:40000]
    pname = project.get("name", milestone.get("project_id", ""))
    # Phase 5.2 — pass design_grounding into planner too, so plans
    # cite tokens consistent with what the analyzer saw.
    _planner_grounding = None
    _planner_grounding = (session.get("data") or {}).get("design_grounding")

    # ── 2026-05-08 planner-time brand-source auto-injection ─────────
    # When the spec generator failed to route a brand-source reference
    # project (Studyportal customer task: 7 todos, all with empty
    # reference_projects, despite the user message saying "design that
    # matches Example's identity"), the planner has nothing to cite
    # and invents hex values. Phase 5.1 grounding extraction returned
    # None at spec time because there was no reference project to
    # extract from.
    #
    # Fix: at planner start, if no design_grounding is set AND the
    # milestone description looks like a UI rebuild, scan the
    # workspace's other projects for a brand source by name pattern
    # (Phase 5.1 picker), fetch its tokens, and inject. Independent
    # of the spec_gen LLM cooperating.
    if _planner_grounding is None:
        try:
            from v2.agents.design_grounding import (  # noqa: PLC0415
                _is_ui_rebuild_spec,
                _pick_brand_source,
                extract_design_grounding,
            )
            _ws_id = (project or {}).get("workspace_id") or session.get("workspace_id") or ""
            _t_id = session.get("tenant_id") or milestone.get("tenant_id") or (project or {}).get("tenant_id") or ""
            if _ws_id and _t_id:
                import db as _db_mod  # noqa: PLC0415
                _all_projects = _db_mod.get_projects_by_workspace(_ws_id) or []
                # Build a synthetic spec dict where every NON-edit project
                # is marked role=reference. _pick_brand_source uses this
                # to filter candidates.
                _edit_pid = milestone.get("project_id", "") or ""
                _synthetic_spec = {
                    "scope_hint": "sprint",
                    "intent": (todo.get("description") or "")[:300],
                    "todos": [{"description": todo.get("description") or ""}],
                    "projects": {
                        p.get("id"): {"role": "edit" if p.get("id") == _edit_pid else "reference"}
                        for p in _all_projects if p.get("id")
                    },
                }
                if _is_ui_rebuild_spec(_synthetic_spec):
                    _picked = _pick_brand_source(_synthetic_spec, _all_projects)
                    if _picked:
                        # _picked is a project record; ensure it has
                        # the fields extract_design_grounding needs.
                        _grounded = await extract_design_grounding(
                            _synthetic_spec, _all_projects,
                        )
                        if _grounded:
                            _planner_grounding = _grounded
                            print(
                                f"[planner] AUTO-INJECT brand source: "
                                f"{_picked.get('name')} ({_picked.get('id')}) "
                                f"colors={len(_grounded.get('tokens', {}).get('colors', {}))} "
                                f"milestone={milestone['id'][:12]}",
                                flush=True,
                            )
                        else:
                            print(
                                f"[planner] auto-inject picker found "
                                f"{_picked.get('name')} but extraction "
                                f"returned no tokens — milestone={milestone['id'][:12]}",
                                flush=True,
                            )
        except Exception as _ai_err:
            print(
                f"[planner] auto-inject crashed (continuing without): "
                f"{type(_ai_err).__name__}: {_ai_err}",
                flush=True,
            )

    # ── 2026-05-19 Atlas pre-grounding (Levers A + B + C) ──────────────
    # Inject indexed code symbols + URL/table resolutions + glob-resolved
    # file lists BEFORE planning starts, so the model can read_file
    # directly instead of grep-discovering. Live data 2026-05-19 showed
    # planning rounds growing input 8K → 32K tokens largely from
    # search_codebase fanout — most of that is preventable. Best-effort:
    # atlas DB errors leave the block empty and planning runs as before.
    _atlas_block = ""
    try:
        from atlas.planner_grounding import build_planner_atlas_block  # noqa: PLC0415
        _ws_for_atlas = (project or {}).get("workspace_id") or session.get("workspace_id") or ""
        _t_for_atlas = (
            session.get("tenant_id")
            or milestone.get("tenant_id")
            or (project or {}).get("tenant_id") or ""
        )
        _pid_for_atlas = milestone.get("project_id") or (project or {}).get("id") or ""
        _todo_desc = (todo.get("description") or "")[:4000]
        _touches = (todo_data.get("touches_files_glob") or [])
        if not isinstance(_touches, list):
            _touches = []
        _atlas_block = build_planner_atlas_block(
            tenant_id=str(_t_for_atlas or ""),
            workspace_id=str(_ws_for_atlas or ""),
            project_id=str(_pid_for_atlas or ""),
            todo_description=_todo_desc,
            touches_globs=[str(g) for g in _touches if isinstance(g, str)],
        ) or ""
        # 2026-05-27: prepend staleness warning when atlas_freshness
        # has flagged this project's atlas as out-of-date relative
        # to the default branch HEAD. Empty string when fresh.
        try:
            from v2.atlas_freshness import build_staleness_warning  # noqa: PLC0415
            _stale_warn = build_staleness_warning(
                session, str(_pid_for_atlas or "")
            )
        except Exception:
            _stale_warn = ""
        if _stale_warn:
            _atlas_block = _stale_warn + (
                "\n" + _atlas_block if _atlas_block else ""
            )
    except Exception as _atlas_err:
        print(
            f"[planner] atlas pre-grounding skipped (non-fatal): "
            f"{type(_atlas_err).__name__}: {str(_atlas_err)[:160]}",
            flush=True,
        )
        _atlas_block = ""

    _planner_extra_parts: list[str] = []
    _answer_block = _pp.customer_answer_block(milestone)
    if _answer_block:
        _planner_extra_parts.append(_answer_block)

    # ── 2026-07-11 discovery root-cause grounding (spec_edf2db40 fix) ──
    # Discovery often ALREADY localizes the exact file/symbol/line and a
    # minimal-fix target (session.data.discovery_root_cause). Pre-fix the
    # planner NEVER saw it → it re-derived from scratch and INVENTED
    # plausible-but-nonexistent files (spec_edf2db40 cited 4 C# files that
    # don't exist → PLAN_VERIFY_FAILED × 3 → spec failed on a bug we had
    # ALREADY correctly localized). Inject the grounded root cause FIRST
    # (highest-priority block) with a hard directive to anchor on the real
    # files. Best-effort; any shape issue leaves planning unchanged.
    try:
        _sess_data_rc = session.get("data") if isinstance(session, dict) else None
        _rc = (_sess_data_rc or {}).get("discovery_root_cause") \
            if isinstance(_sess_data_rc, dict) else None
        if isinstance(_rc, dict) and (_rc.get("file") or _rc.get("symbol")):
            _rc_lines = ["## Discovery root cause (GROUNDED — anchor here)"]
            if _rc.get("file"):
                _loc = str(_rc["file"])
                if _rc.get("line"):
                    _loc += f":{_rc['line']}"
                _rc_lines.append(f"- Location: `{_loc}`")
            if _rc.get("symbol"):
                _rc_lines.append(f"- Symbol: `{_rc['symbol']}`")
            if _rc.get("divergence"):
                _rc_lines.append(f"- Divergence: {str(_rc['divergence'])[:600]}")
            if _rc.get("minimal_fix_target"):
                _rc_lines.append(
                    f"- Minimal fix target: {str(_rc['minimal_fix_target'])[:600]}")
            _rc_lines.append(
                "You MUST anchor the plan on the real file(s) above. Do NOT "
                "invent or guess file paths — every file you cite to modify "
                "must actually exist in this repo (read_file to confirm). If "
                "the real fix needs a file not listed here, locate it in the "
                "atlas/file-list below, never fabricate a plausible name."
            )
            _planner_extra_parts.append("\n".join(_rc_lines))
    except Exception as _rc_err:  # noqa: BLE001
        print(
            f"[planner] discovery root-cause grounding skipped (non-fatal): "
            f"{type(_rc_err).__name__}: {str(_rc_err)[:160]}",
            flush=True,
        )

    _planner_extra_parts += _mw.planner_parts(session) + _vs.start_planning(milestone, todo, project)  # Phase 8: prior attempts; verifyfix: read ledger + check-step directive
    # ── Reuse-existing grounding (spec_e7e2c5 duplicate-work fix) ──────
    # Discovery marks components complete/partial/broken (they EXIST) vs missing.
    # That status reaches spec_generator but NOT the planner — so the planner,
    # blind to "this already exists", rebuilt a trainee cert-download endpoint that
    # already existed (shipped a functional duplicate). Hand the planner the
    # already-built components + evidence with a hard "reuse, never duplicate"
    # directive. New module (frozen planner source untouched); "" = no-op.
    # APPENDED BEFORE the pre-read block ON PURPOSE (fable): the per-milestone
    # context is HEAD-clipped to SQ_PLAN_CONTEXT_CHARS (16k) and the pre-read block
    # can be up to 24k — a later append would fall past the clip and vanish on
    # exactly the evidence-rich specs this targets. This ~1-2k block goes first.
    from v2.agents.planning.reuse_existing import build_reuse_existing_block
    _reuse_block = build_reuse_existing_block(
        session.get("data") if isinstance(session, dict) else None,
        project_id=milestone.get("project_id", "") or "")
    if _reuse_block:
        _planner_extra_parts.append(_reuse_block)

    # ── Cross-project sibling in-flight branch visibility (spec_fb6330d) ──
    # A dependent milestone in project X is BLIND to a file a sibling milestone
    # of the SAME spec just created on ITS in-flight branch (planner reads the
    # base-branch clone/atlas; the sibling branch isn't on base yet) → empty
    # plan → planner_blocked. Hand the planner the sibling's just-built files
    # (+ small excerpts) so a cross-project dependency is visible. Flag-gated
    # (default ON); no siblings ⇒ "" ⇒ single-project specs unchanged.
    if sibling_branches:
        from v2.agents.planning.planner_sibling_branch import (  # noqa: PLC0415
            build_sibling_branch_block,
        )
        _sib_block = await build_sibling_branch_block(
            session=session,
            all_projects=all_projects or {},
            branches_per_project=sibling_branches,
            current_project_id=milestone.get("project_id", "") or "",
            tenant_id=(session.get("tenant_id") if isinstance(session, dict) else "")
            or milestone.get("tenant_id") or (project or {}).get("tenant_id") or "",
        )
        if _sib_block:
            _planner_extra_parts.append(_sib_block)

    # ── Deterministic source pre-read (P1.4 radical fix) ──────────────
    from v2.orchestration.planner_preread import build_source_preread_block
    _preread_block = await build_source_preread_block(
        session=session, project=project,
        project_id=milestone.get("project_id", "") or (project or {}).get("id", "") or "",
        tenant_id=(session.get("tenant_id") if isinstance(session, dict) else "")
        or milestone.get("tenant_id") or (project or {}).get("tenant_id") or "",
    )
    if _preread_block:
        _planner_extra_parts.append(_preread_block)

    # ── Empty-plan re-plan loop breaker (spec_e2824 fix) ──────────────
    # Root cause of `planner_emitted_empty_plan` on FEATURE specs: the anchor
    # block above reads discovery_root_cause (bug-path only), so a feature planner
    # gets no concrete target, emits an empty plan, and re-plans ~42× identically.
    # On a re-plan AFTER an empty plan, hand it discovery's component-inventory
    # evidence files (features included) + a hard "plan real edits OR
    # NO_CHANGES_NEEDED" directive. New module (frozen planner source untouched);
    # fires only on an empty-plan prior error; best-effort → "" = no-op.
    from v2.agents.planning.empty_plan_corrective import build_corrective_block
    _empty_corrective = build_corrective_block(
        session.get("data") if isinstance(session, dict) else None,
        _existing_plan_error,
        project_id=milestone.get("project_id", "") or "")
    if _empty_corrective:
        _planner_extra_parts.append(_empty_corrective)

    # ── Verbatim-spec contract block (2026-07-12, spec_9c73c977) ──────
    # The customer pasted literal code — the extracted identifiers/types
    # are LAW for the planner. Post-exec check re-executes on any miss.
    try:
        _vb_ids = ((session.get("data") or {})
                   .get("discovery_verbatim_identifiers")
                   if isinstance(session, dict) else None)
        if isinstance(_vb_ids, list) and _vb_ids:
            from v2.verbatim_spec import render_contract_block  # noqa: PLC0415
            _vb_block = render_contract_block(_vb_ids)
            if _vb_block:
                _planner_extra_parts.append(_vb_block)
    except Exception:  # noqa: BLE001
        pass

    if _atlas_block:
        _planner_extra_parts.append(_atlas_block)
    # 2026-06-27 (dedup): prior_analysis is NOT appended here anymore; the identical
    # text already goes in the planner user prompt (task_text '## Prior analysis');
    # the copy wasted ~1.2K tokens/call and pushed atlas/contracts past the context cap.

    # ── Phase 7: inject cross-todo contracts relevant to THIS todo ────
    # The model sees every contract this todo participates in (producer
    # or consumer) as part of the planner context. The commit-time gate
    # (Phase 5) refuses non-conforming code, so the planner is
    # ALREADY incentivized to acknowledge the contract — but giving
    # it the contract as a prompt block lets it succeed first-attempt
    # instead of hitting the gate on a violation.
    #
    # Source of contracts (in priority order):
    #   0. specs.contracts DB column (DURABLE — the source of truth)
    #   1. session.data.spec.contracts (Phase 1 stash)
    #   2. session.data.parsed_spec.contracts (legacy session shape)
    #   3. session.data.contracts (flat shape)
    # 2026-07-22 fix: this block previously read session.data ONLY and wrongly
    # assumed the `specs.contracts` SQL column "doesn't exist". It DOES, and it
    # is the source of truth the finalize gate + route_lock + feedforward all
    # read. When contracts live only in the durable column (the common case on
    # a resumed session), the planner got NO contract block → it planned blind
    # and the repos diverged (OTP incident). Read durable-first, same as
    # feedforward.load_contracts_durable.
    try:
        _ct_session_data = session.get("data") if isinstance(session, dict) else None
        if not isinstance(_ct_session_data, dict):
            _ct_session_data = {}
        _ct_relevant: list[dict] = []
        _ct_todo_idx = _pp.contract_todo_idx(milestone, todo)
        _ct_todo_id = str(todo.get("id") or milestone.get("todo_id") or "")
        # Durable-first: the specs.contracts column survives session expiry.
        _ct_durable: list = []
        try:
            from v2.contracts.feedforward import (  # noqa: PLC0415
                load_contracts_durable as _lcd,
            )
            _spec_id_for_ct = (
                _ct_session_data.get("spec_id")
                or (_ct_session_data.get("todo_pipeline_v2") or {}).get("spec_id")
                or (_ct_session_data.get("spec") or {}).get("id")
                or ""
            )
            _ct_durable, _ = _lcd(
                session if isinstance(session, dict) else {},
                {"id": _spec_id_for_ct} if _spec_id_for_ct else None,
            )
        except Exception as _ct_dur_err:
            _ct_durable = []
            _log.debug("contract_planner_durable_load_failed",
                       error=str(_ct_dur_err)[:120])
        # Try each known location, durable first.
        _ct_raw_candidates = (
            _ct_durable,
            (_ct_session_data.get("spec") or {}).get("contracts"),
            (_ct_session_data.get("parsed_spec") or {}).get("contracts"),
            _ct_session_data.get("contracts"),
        )
        _ct_raw = next(
            (c for c in _ct_raw_candidates if isinstance(c, list) and c),
            [],
        )
        if _ct_raw and (_ct_todo_idx is not None or _ct_todo_id):
            _ct_pid = milestone.get("project_id") or ""
            _ct_relevant = [
                _c for _c in _ct_raw
                if isinstance(_c, dict) and _c.get("grounding") != "invented"
                and _pp.contract_is_party(
                    _c, project_id=_ct_pid, todo_idx=_ct_todo_idx,
                    todo_id=_ct_todo_id)
            ]
            if not _ct_relevant:
                _log.info(
                    "contract_planner_no_party_match", n_contracts=len(_ct_raw),
                    todo_idx=_ct_todo_idx, todo_id=_ct_todo_id[:12],
                    project_id=_ct_pid[:14])
        if _ct_relevant:
            import json as _ct_json2  # noqa: PLC0415
            _ct_block = (
                "## CONTRACTS YOU MUST SATISFY\n\n"
                "The contract is the SHARED SOURCE OF TRUTH binding this "
                "todo to its sibling todo(s) in OTHER projects. Producer "
                "and consumer MUST agree on the SAME HTTP method AND path "
                "— if they drift apart the call 404/405s in production. "
                "Implement exactly what the contract specifies:\n\n```json\n"
                + _ct_json2.dumps(_ct_relevant, indent=2)
                + "\n```\n\nRules:\n"
                "- PRODUCER: register the endpoint at the contract's "
                "EXACT method + path. Path params use `{name}` in the "
                "contract — use whatever syntax the framework requires "
                "(`:id` Express, `{id}` C#/Next); the verifier "
                "normalizes both sides.\n"
                "- CONSUMER: call the contract's EXACT **method AND "
                "path**. Do NOT change the HTTP method (e.g. GET↔POST) "
                "or the path — EVEN IF the current code calls a "
                "different one, CONFORM the call to the contract. "
                "Silently switching the method while the producer keeps "
                "the other is the #1 cause of the cross-project 404/405 "
                "cascade: it leaves the two sides disagreeing. If you "
                "believe the contract's method is wrong, still implement "
                "it as written — the contract, not your todo, owns the "
                "interface.\n"
                "- DTO field names declared in `required` MUST appear "
                "in your DTOs / request body.\n"
                "- RESPONSE fields: the exact field NAMES (and casing) the "
                "PRODUCER returns in its response body MUST be the SAME names "
                "the CONSUMER reads. Do NOT invent a second name for the same "
                "data (e.g. producer `skippedCourses` vs consumer "
                "`skippedCourseIds`) — the consumer would silently read "
                "`undefined`. One name per field, both sides.\n"
            )
            _planner_extra_parts.append(_ct_block)
            # ── Compile the contract's response type for BOTH sides (Tier 3) ──
            # A pinned response schema becomes the producer's C# DTO + the
            # consumer's TS interface with IDENTICAL field names, so neither todo
            # invents an alternate (spec_77d21d root kill: prevent-by-construction
            # on top of the prose rule above). Guidance only — the executor still
            # authors the code; inert when no typed response exists.
            try:
                from v2.contracts.compiler import (  # noqa: PLC0415
                    contract_type_directive,
                )
                from v2.contracts.schema import Contract as _CtCompile  # noqa: PLC0415
                _type_blocks = []
                for _cr in _ct_relevant:
                    if not isinstance(_cr, dict):
                        continue
                    try:
                        _dir = contract_type_directive(_CtCompile.from_dict(_cr))
                    except Exception:
                        _dir = ""
                    if _dir:
                        _type_blocks.append(
                            f"### Contract `{_cr.get('id', '?')}`\n{_dir}")
                if _type_blocks:
                    _planner_extra_parts.append(
                        "## COMPILED CONTRACT — ROUTE + RESPONSE TYPES "
                        "(build BOTH sides from these; the route is LAW)\n\n"
                        + "\n\n".join(_type_blocks))
                    # Gate 2: make the planner echo each contract back in
                    # submit_plan.machine_plan.contract_bindings so the pipeline
                    # can deterministically check the plan against the contract
                    # BEFORE execution.
                    _planner_extra_parts.append(
                        "## CONTRACT BINDINGS — REQUIRED IN submit_plan\n"
                        "For EACH contract above, add one entry to "
                        "machine_plan.contract_bindings echoing it EXACTLY: "
                        "{contract_id, role ('producer'|'consumer'), method, "
                        "path, fingerprint, request_fields, response_fields}. "
                        "Copy the method/path/field names AND the CONTRACT "
                        "FINGERPRINT value verbatim from the compiled contract — "
                        "do NOT adapt them to existing code. The plan is checked "
                        "against the contract and re-planned on drift.")
            except Exception:
                pass
            print(
                f"[planner] injected {len(_ct_relevant)} contract(s) "
                f"into milestone {milestone.get('id', '?')[:14]}",
                flush=True,
            )
    except Exception as _ct_outer_err:  # noqa: BLE001
        print(
            f"[planner] contract injection crashed "
            f"(non-fatal): {type(_ct_outer_err).__name__}: "
            f"{str(_ct_outer_err)[:160]}",
            flush=True,
        )

    if merged_analysis:
        # Analysis was fused into this planner (cost-lever merge): it does the
        # analysis reasoning itself, so append the combined instructions and take
        # over the acceptance check the skipped analysis stage used to run.
        try:
            from v2.orchestration.merge_analysis_planning import merged_planner_extra
            _planner_extra_parts.append(merged_planner_extra())
        except Exception:
            pass

    # P2 (2026-08-04): feed the planner its SAME-TODO cross-project vibe
    # (flag planner_xproject_vibe, shadow-first). See _planner_xproject_vibe.
    _pl_other_names, _pl_other_full, _pl_other_cap = _planner_xproject_vibe(
        session, project, todo)
    _ppc_parts = _ppc.take_contract_parts(_planner_extra_parts, session.get("tenant_id", "") or "")  # 2026-11-09: contracts -> protected section
    planner_context = _build_analyzer_context(
        user_message=user_message,
        primary_project=project,
        other_project_names=_pl_other_names,
        other_projects=_pl_other_full,
        other_vibe_max_chars=_pl_other_cap,
        tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
        extra="\n\n".join(_planner_extra_parts),
        user_language=_get_user_language(session.get("phone", ""), session),
        require_acceptance_check=bool(merged_analysis),
        design_grounding=_planner_grounding,
    )

    # ── Corrective planner feedback (2026-08-11 line audit, Subsystem 3 #3) ──
    # The prior attempt's plan failure was ALREADY persisted to
    # milestone.data.plan_error (see _write_milestone_plan) — but the planner
    # never SAW it on retry, so it replayed the same wrong plan up to 3× (the
    # "biggest single completion lever for planner buckets"). The persistence
    # exists; this closes the FEED gap. Fires only when a prior error is on the
    # milestone (i.e. a retry) — attempt 1 is byte-identical to before. Purely
    # additive context; never blocks planning.
    _prior_plan_fail = _existing_plan_error
    if not _prior_plan_fail and isinstance(_ms_data, dict):
        _prior_plan_fail = (_ms_data.get("blocked_reason") or "").strip()
    # Prior failure / contract-redo directive, the request and the contract blocks go to the PROTECTED section
    # outside unified.py's SQ_PLAN_CONTEXT_CHARS clip.
    planner_context = _ppc.compose(await _ppc.rules_ready(planner_context, session, user_message, project), user_message=user_message, contract_parts=_ppc_parts, prior_fail=_prior_plan_fail, project=project, session=session)
    if _prior_plan_fail:
        print(
            f"[planner] corrective retry: fed prior plan failure into planner "
            f"context (milestone={milestone['id'][:12]}, "
            f"{len(_prior_plan_fail)} chars)",
            flush=True,
        )
    _pct.emit(planner_context, extra_parts=_planner_extra_parts, user_message=user_message, milestone=milestone, session=session, todo=todo, prior_fail=bool(_prior_plan_fail))  # clipfix 2026-11-07: read-only clip telemetry, never raises
    # Tag every LLM call inside this planning run with todo + project + stage.
    # tenant_id is required for cap enforcement; pre-fix it was missing here
    # so all planning-stage cost rows landed with tenant_id=NULL even after
    # the contextvar propagation fix landed.
    # 2026-05-10: also switch update→set_context (don't rely on parent
    # context across async hops) and fix spec_id source (was session.id).
    from cost import context as _cost_ctx
    _resolved_spec_id_p = (
        (session.get("data") or {}).get("spec_id")
        or ((session.get("data") or {}).get("todo_pipeline_v2") or {}).get("spec_id")
        or None
    )
    _cost_token = _cost_ctx.set_context(
        spec_id=_resolved_spec_id_p,
        todo_id=todo.get("id"),
        project_id=milestone.get("project_id"),
        tenant_id=session.get("tenant_id") or milestone.get("tenant_id") or "",
        stage="planning",
    )

    from v2.pipeline_log import plan_result as _ms_plan
    from v2.pipeline_log import stage_failed as _ms_fail
    from v2.pipeline_log import stage_start as _ms_start
    _ms_start(
        "PLAN_MILESTONE",
        detail=todo.get("description", "")[:80],
        milestone_id=milestone["id"][:12],
        project=pname,
    )

    try:
        if not _todo_reactions_enabled():
            await _safe_wa_send(
                wa_send, session["phone"],
                f"🗺️ Planning milestone on *{pname}*: "
                f"{_short(todo.get('description', ''), 60)}...",
                session.get("channel", "web") or "web",
                session.get("chat_id", session["phone"]) or session["phone"],
            )
    except Exception:
        pass

    # 2026-06-09 (audit fix #1) — rewritten planner user-prompt. Was 3,500-4,500 tokens of contradictory
    # instructions (JSON ↔ markdown, "no prose" ↔ 800 words of forbidden-token rules, plain-text alternatives
    # inside a JSON-only contract). New shape: ~900 tokens, names submit_plan, examples FIRST, hard rules LAST.
    task_text = (
        f"# Plan milestone for {pname}\n\n"
        f"## Task\n"
        f"{todo.get('description', '')}\n\n"
        f"## Prior analysis\n"
        f"{prior_analysis}\n\n"
        f"## Output\n"
        f"Call `submit_plan` exactly ONCE. The tool's args ARE your output.\n"
        f"Required fields:\n"
        f"- `machine_plan.files_to_modify[]` — each item: `path`, "
        f"`line_start` (or null), `line_end` (or null), `reason`, "
        f"`change_intent`. Optionally: `files_to_create[]`, "
        f"`files_to_delete[]`, `tests_to_run[]`, `acceptance_criteria[]`, "
        f"`risk_level` (LOW|MEDIUM|HIGH|CRITICAL).\n"
        f"- `executor_brief` — prose for the executor LLM. Use "
        f"`━━━ FILE: <path> ━━━` blocks with `--- CURRENT (line X-Y) ---` "
        f"and `+++ NEW ---` sub-headers + a one-line WHY per file. The "
        f"executor LLM reads this verbatim to apply the diffs.\n"
        f"- `customer_summary` — 3-6 sentences in the customer's language, "
        f"plain prose, what they will SEE after the fix.\n\n"
        f"## If you cannot plan\n"
        f"Call `submit_plan` anyway. Put one of these markers as the "
        f"FIRST LINE of `customer_summary`, then keep the rest of the "
        f"summary short:\n"
        f"- `NO_CHANGES_NEEDED: <one-sentence reason>` — this project "
        f"genuinely needs no edits for this todo.\n"
        f"- `ASK_USER: <single highest-leverage question>` — the request "
        f"is ambiguous and one question would unblock you.\n"
        f"- `BLOCKED: <one-sentence reason>` — the prior analysis is "
        f"insufficient to plan and re-investigating wouldn't help. Don't "
        f"guess; surfacing the blocker IS the right answer.\n"
        f"An empty answer is never acceptable.\n\n"
        f"## customer_summary forbidden tokens\n"
        f"File paths, table/column names, migration names, raw URL "
        f"routes, API endpoints, framework names (unless the customer "
        f"used them), and raw terms like 'migration / schema / commented "
        f"out / wired / handler / endpoint'. Translate to user-visible "
        f"equivalents.\n\n"
        f"GOOD (Arabic): 'أصبح بإمكانك الآن تعيين تقييم رقمي (Rate) لكل "
        f"عميل محتمل، يُحفظ تلقائياً ويظهر في صفحة تفاصيل الـ Lead ولوحة "
        f"إدارة الفانل. يمكن تحديث التقييم يدوياً أو يحتسبه النظام بناءً "
        f"على تفاعل العميل.'\n\n"
        f"GOOD (English): 'You can now assign a rating to each lead. The "
        f"rating is saved automatically and visible in the lead detail "
        f"page and the funnel admin dashboard. Update it manually or let "
        f"the system score leads based on their activity.'\n\n"
        f"## Hard rules\n"
        f"1. `files_to_modify[*].path` must be a real repo-relative file "
        f"you've read. No globs, no placeholders.\n"
        f"2. `line_start` / `line_end` null when unknown — don't "
        f"fabricate; explain in `reason` instead.\n"
        f"3. `executor_brief` MUST contain EXACT current code copy-pasted "
        f"from the file + EXACT replacement code. The executor parses "
        f"these blocks; fuzzy copy = broken patch.\n"
        f"4. Cross-stack translation: when the prior analysis cites a "
        f"reference project on a DIFFERENT stack (C# vs Python vs Go, "
        f"Angular vs React, SQL Server vs Postgres), translate the "
        f"LOGIC into this project's idiom. Never paste reference syntax "
        f"verbatim into a different-stack file. The 2026-05-05 b2bService "
        f"incident pasted T-SQL `SELECT TOP 1 FROM dbo.MAS_QUI_Attendance` "
        f"directly into a `.py` file — don't do that.\n"
        f"5. No prose before or after the tool call. The call IS the answer."
    )

    # ── Net-new scaffold directive for the PLANNER (2026-10-15, Slice 2) ──
    # Slice 1 gave the EXECUTOR this directive; the planner is where the "do you want me to add it? /
    # it doesn't exist yet" clarification is BORN (spec_e4a920d5, 66-round loop). When the todo creates
    # a net-new artifact, steer the planner to PLAN a build-from-sibling instead of asking — the request
    # already asked for it. Advisory; todo description / title only (fable R1); off: additive-scaffold off.
    try:
        from v2.agents.planning.additive_todo import (  # noqa: PLC0415
            additive_scaffold_block,
        )
        _plan_add_lines = additive_scaffold_block(
            todo.get("description", "") or milestone.get("original_text", "")
            or milestone.get("title", ""))
        if _plan_add_lines:
            task_text += "\n" + "\n".join(_plan_add_lines)
    except Exception as _plan_add_err:  # noqa: BLE001
        _log.debug("planner_additive_scaffold_skipped",
                   error=str(_plan_add_err)[:120])
    task_text += _mig.planner_rule_for(todo, milestone)  # schema todo: plan the migration FILES, never a tool run
    _ntg_d = _ntg.plan_decision(session, todo, user_message)  # 2026-11-09 no-tests-guard (acmeAI#40)
    task_text += _ntg.planner_rule(_ntg_d["asked"])

    try:
        from v2.agents.unified import run_unified_analysis
        _plan_on_tool, _plan_on_text = _make_progress_callback(
            wa_send=wa_send,
            phone=session["phone"],
            channel=session.get("channel", "web") or "web",
            chat_id=session.get("chat_id", session["phone"]) or session["phone"],
            project_name=pname,
            stage="Planning",
            session_id=session.get("id", "") or "",
        )
        # Engine cancel check — same wiring as `_analyze_todo`.
        _sid_plan_cancel = session.get("id", "") or ""

        def _plan_cancel_check() -> bool:
            try:
                from v2.cancellation import get_session_state  # noqa: PLC0415
                return get_session_state(_sid_plan_cancel).lower() in {
                    "cancelled", "failed", "expired",
                }
            except Exception:
                return False

        # ── 2026-05-24 Phase 2: submit_plan tool (soft enforcement) ──
        # When `SQ_PLANNER_SUBMIT_PLAN_TOOL` is on, hand the planner a
        # `submit_plan` StructuredTool whose invocation captures the
        # parsed args into `_submit_plan_capture`. If the model calls
        # it, we get a strict-schema structured output. If it doesn't
        # (older model, ignores the tool, etc.), we fall through to
        # the existing prompt+parse path unchanged — the parser fix
        # from commit 5333f0c is still the safety net.
        _submit_plan_capture: dict = {}
        _planner_extra_tools = None
        try:
            from v2.tool_schemas import (  # noqa: PLC0415
                build_submit_plan_tool,
                submit_plan_tool_enabled,
            )
            if submit_plan_tool_enabled():
                _spt = build_submit_plan_tool(_submit_plan_capture)
                if _spt is not None:
                    _planner_extra_tools = [_spt]
                    print(
                        f"[planner] submit_plan tool ENABLED for "
                        f"milestone={milestone['id'][:12]}",
                        flush=True,
                    )
        except Exception as _spt_err:  # noqa: BLE001
            # Non-fatal: legacy prompt+parse path still works.
            print(
                f"[planner] submit_plan tool wiring skipped: "
                f"{type(_spt_err).__name__}: {str(_spt_err)[:160]}",
                flush=True,
            )

        # ONE shared path (planner_tier.followup_pass) for every
        # follow-up pass — same submit_plan tool + own capture as the primary pass.
        _fp_base = dict(task=task_text, project_id=milestone.get("project_id", ""), project=project,
                        tenant_id=milestone.get("tenant_id", "") or "", session_id=session["id"],
                        task_type="planning", on_tool_call=_plan_on_tool, on_text=_plan_on_text)

        async def _followup_planning_pass(_fp_ctx: str, _fp_kind: str, _with_cancel: bool = True):
            return await _pt.followup_pass(
                run_unified_analysis, base_kw=_fp_base, context=_fp_ctx, kind=_fp_kind,
                with_cancel=_with_cancel, cancel_check=_plan_cancel_check, tier_ctx=_planner_tier,
                tool_offered=bool(_planner_extra_tools), milestone_id=milestone["id"],
                tenant_id=milestone.get("tenant_id", "") or "")

        # ── 2026-06-03 planner chain-walk ─────────────────────────────
        # Pre-fix: a single run_unified_analysis call. When the primary
        # planning model (e.g. deepseek-v4-pro) burned its tool budget
        # without producing usable output and force_answer's 3 attempts
        # also failed, the planner returned a sub-500-char stub, gate1
        # rejected it ("analysis too short"), and the spec ended at
        # "Done" with no PR — even though glm-5 and kimi-k2.6 sat
        # unused in the chain. Customer-visible failure: spec
        # f1288ce0fb274ea2 (Acme Smart Qualification Funnel).
        #
        # Now: walk the `planning` chain via v2.chain_walker. Built-in
        # gates fire on:
        #   - provider error (HTTP / rate-limit / timeout)
        #   - no output (empty analysis text)
        #   - too short (< 500 chars deterministic floor — same as gate1)
        # Cancel-check + non-recoverable verdict still halt the walk
        # immediately (customer pressed ❌, cap exceeded, etc.).
        # 2026-06-04 unification: stages calling stage_model_config go
        # through brain. chain_walker is brain's private dependency —
        # we still import CallAttempt + gate primitives from there
        # (they describe the contract the call_fn / gate_fn must
        # satisfy) but the actual walk runs via `brain.run_with_chain`.
        from v2 import brain as _brain  # noqa: PLC0415
        from v2.chain_walker import (  # noqa: PLC0415
            CallAttempt as _CW_Attempt,
        )
        from v2.chain_walker import (
            compose_gates,
            gate_empty,
            gate_provider_error,
            gate_too_short,
        )

        async def _planner_call_fn(_model: str, _provider: str) -> _CW_Attempt:
            """Run the planner LLM call against one (model, provider).
            On exception, return a CallAttempt with .exception set so
            walk_chain treats it as a recoverable provider error.

            2026-06-09 — when the model called `submit_plan` (modern
            structured-output path), the captured args ARE the plan.
            Reconstruct the JSON now and hand it to `_CW_Attempt.content`
            so downstream gates (`gate_empty`, `gate_too_short`) see a
            non-empty payload. Pre-fix, a reasoning-mode model that
            correctly called the tool returned `content=""` →
            `gate_empty` walked the chain to the next model → captured
            plan was thrown away. spec_dd9f1107721941d4 ms_e28d5f284cd4
            failed this way: all 3 chain models called submit_plan
            successfully, each one's captured plan was discarded, and
            the milestone failed with "Analysis produced no output".
            """
            try:
                _r = await run_unified_analysis(
                    task=task_text,
                    project_id=milestone.get("project_id", ""),
                    project=project,
                    context=planner_context,
                    tenant_id=milestone.get("tenant_id", "") or "",
                    session_id=session["id"],
                    # Route through stage_model_config's `planning` tier
                    # (Qwen3-coder-next per the bake-off) instead of the
                    # `analysis` tier (Sonnet 4.6). Pre-fix this call
                    # inherited task_type="analysis" from
                    # run_unified_analysis's default, silently routing
                    # planning runs through Sonnet.
                    task_type="planning",
                    on_tool_call=_plan_on_tool,
                    on_text=_plan_on_text,
                    cancel_check=_plan_cancel_check,
                    extra_tools=_planner_extra_tools,
                    model_override=(_model, _provider),
                )
                # If the model called `submit_plan`, the captured args
                # are the authoritative plan. Reconstruct now so the
                # `content` field downstream gates inspect is non-empty,
                # AND mirror the reconstruction onto `_r.analysis` so
                # the post-walk code at line ~2583 sees the same plan
                # regardless of which chain rung produced it.
                if _submit_plan_capture:
                    try:
                        from v2.tool_schemas import (  # noqa: PLC0415
                            reconstruct_plan_json,
                        )
                        _captured_plan = reconstruct_plan_json(
                            _submit_plan_capture,
                        )
                        if _captured_plan:
                            _r.analysis = _captured_plan
                    except Exception as _rc_err:
                        print(
                            f"[planner] reconstruct_plan_json failed "
                            f"inside _planner_call_fn (will fall through "
                            f"to post-walk reconstruction): "
                            f"{type(_rc_err).__name__}: {_rc_err}",
                            flush=True,
                        )
                return _CW_Attempt(
                    model=_model, provider=_provider,
                    content=_r.analysis or "", payload=_r,
                )
            except BaseException as _call_err:  # noqa: BLE001
                return _CW_Attempt(
                    model=_model, provider=_provider,
                    exception=_call_err,
                )

        # Gate: walk on provider error / empty / too short. Reuses
        # the same 500-char floor as gate1 (v2.gates._ANALYSIS_MIN_LENGTH)
        # so the deterministic length contract is shared between the
        # in-walk check (cheap, no DB hit) and the post-walk gate1
        # (semantic classifier on the surviving attempt).
        #
        # ── 2026-06-04 BLOCKED-refusal gate ──
        # Customer-visible failure spec_5cc8cbda543e4d2e: the planner
        # returned a 3254-token output that PASSED the length floor but
        # was actually a BLOCKED refusal ("share exact lines before a
        # plan can be produced"). Without this gate the walker stopped
        # at the BLOCKED refusal; siblings (glm-5/kimi/qwen) never got
        # a chance to produce a real plan. The marker-detector is the
        # planner's source of truth for "is this a refusal or a real
        # plan" — feed it into the walker so a BLOCKED first line walks
        # the chain. NO_CHANGES_NEEDED / ASK_USER stay PASSES because
        # those are legitimate planner outcomes, not failures.
        from v2.chain_walker import GateVerdict as _CWGV  # noqa: PLC0415

        def _planner_gate_not_blocked(_attempt) -> "_CWGV | None":
            _txt = _attempt.content or ""
            if not _txt:
                return None  # let gate_empty handle it
            _marker = _detect_planner_marker(_txt)
            if _marker.get("blocked"):
                _reason = (
                    _marker.get("blocked_reason") or "planner refused"
                )[:160]
                return _CWGV(
                    passed=False,
                    reason=f"planner BLOCKED: {_reason}",
                    recoverable_with_chain=True,
                )
            return None

        # ── 2026-06-07 H4 gate ─────────────────────────────────────────
        # When `submit_plan` is offered to the planner, the LLM SHOULD
        # call the tool (structured output, no truncation risk). If it
        # ignores the tool and emits prose+JSON instead, the parser at
        # `_parse_plan_json` has to find the JSON inside prose — and
        # when the LLM's output token cap truncates mid-string, parse
        # fails. Forensics §H4 saw 4 retries on the SAME model for the
        # same milestone (ms_9e5a21eddf8d419f) because the legacy
        # retry strategy didn't recognise "model is ignoring the
        # tool" as a recoverable-by-different-model failure. With this
        # gate, the chain walker advances to the next model in the
        # planning chain on the first prose-instead-of-tool-call
        # attempt — same total retry budget, but spread across models
        # that may handle the tool better instead of burning 4 calls
        # on a single model that doesn't.
        _planner_gate_submit_plan_used = _make_planner_gate_submit_plan_used(
            tool_offered=bool(_planner_extra_tools),
            capture_ref=_submit_plan_capture,
        )

        # 2026-06-09 — capture-ok gate runs FIRST. When the model called
        # `submit_plan`, the captured args are authoritative regardless
        # of `content` length. Without this, `gate_empty` /
        # `gate_too_short` fire on the empty content from reasoning-mode
        # models and discard a perfectly good plan (spec_dd9f1107721941d4
        # ms_e28d5f284cd4 incident). _planner_call_fn already mirrors
        # the reconstructed plan into `_r.analysis`, but this gate
        # belt-and-braces the contract — if reconstruction returns
        # empty for any reason, the capture itself still counts as a
        # successful attempt.
        _planner_gate_capture_ok = _make_planner_gate_capture_ok(
            capture_ref=_submit_plan_capture,
        )

        _planner_gate = compose_gates(
            _planner_gate_capture_ok,
            gate_provider_error,
            gate_empty,
            # 2026-06-10 (over-forcing audit F3): 500 → 200, matching
            # gates._ANALYSIS_MIN_LENGTH. A terse-but-correct plan should
            # not walk the chain for being short; the capture-ok gate +
            # parse gates judge substance. (submit_plan captures usually
            # short-circuit before this gate anyway.)
            gate_too_short(min_chars=200),
            _planner_gate_not_blocked,
            _planner_gate_submit_plan_used,
        )
        # Cache-warm resume (2026-06-15): begin this milestone's walk on the
        # model a SIBLING milestone of this spec already settled on, instead
        # of cold-starting at the chain top every time. DeepSeek/Kimi/GLM
        # auto-cache the ~27K shared prefix only across calls on the SAME
        # model; cold-starting at model #1 each milestone (then walking)
        # threw that away — multi-model milestones cached 37-45% vs 88% for
        # single-model. This changes only WHERE the walk starts; all gates +
        # failover are unchanged (if the resumed model fails a gate it walks
        # exactly as before). Best-effort + opt-out via SQ_PLANNER_STICKY_MODEL.
        _sticky_start = None
        if os.getenv("SQ_PLANNER_STICKY_MODEL", "true").strip().lower() in {"1", "true", "yes", "on"}:
            try:
                _sd = session.get("data") if isinstance(session, dict) else None
                _last = (_sd or {}).get("_planner_last_model")
                if isinstance(_last, (list, tuple)) and _last and _last[0]:
                    _sticky_start = (str(_last[0]), str(_last[1] if len(_last) > 1 else ""))
            except Exception:
                _sticky_start = None

        # plan-haiku-first / SQ_PLAN_RETRY_DEEPSEEK_PCT: one cheap try; any failure escalates
        # (sticky) to the unchanged Sonnet walk below with a cleared capture.
        _planner_walk = await _pt.cheap_first_try(
            _planner_call_fn, capture=_submit_plan_capture, tier_ctx=_planner_tier, session=session,
            milestone=milestone, attempt_cls=_CW_Attempt, tool_offered=bool(_planner_extra_tools))
        _haiku_won = _planner_walk is not None
        if _planner_walk is None:
            with _pt.tier_scope(_planner_tier):
                _planner_walk = await _brain.run_with_chain(
                    stage="planning", call_fn=_planner_call_fn, gate_fn=_planner_gate,
                    cancel_check=_plan_cancel_check, start_model=_sticky_start)

        # Record the model this milestone settled on so the next sibling
        # resumes warm. Only on a passing walk (don't pin a failing model).
        try:
            if _planner_walk.ok and _planner_walk.last_attempt and not _haiku_won:
                _won = _planner_walk.last_attempt
                if _won.model and isinstance(session, dict):
                    session.setdefault("data", {})
                    if isinstance(session["data"], dict):
                        session["data"]["_planner_last_model"] = [
                            _won.model, getattr(_won, "provider", "") or "",
                        ]
        except Exception:
            pass

        # Unwrap to the existing UnifiedResult shape so the rest of
        # this function (submit_plan capture, BLOCKED self-recovery,
        # re-analysis injection) keeps working unchanged.
        if _planner_walk.last_attempt.payload is not None:
            result = _planner_walk.last_attempt.payload
        else:
            # Chain produced no payload at all (every attempt raised
            # before reaching run_unified_analysis). Synthesize a
            # failed UnifiedResult so downstream code sees a clean
            # ok=False/error result.
            from v2.agents.unified import UnifiedResult  # noqa: PLC0415
            result = UnifiedResult(
                ok=False,
                error=_planner_walk.error or "planner chain exhausted",
            )
        if not _planner_walk.ok and result.ok:
            # Walk says fail but payload says ok — trust the walk's
            # verdict (it sees what the gate decided).
            result.ok = False
            result.error = _planner_walk.error or result.error
        if not _planner_walk.ok:
            print(
                f"[planner] chain-walk failed for milestone="
                f"{milestone['id'][:12]} — tried {_planner_walk.tried} "
                f"— reason: {_planner_walk.error[:160]}",
                flush=True,
            )

        plan_text = result.analysis or ""

        # P2.2: bank this invocation's planning rounds onto the cumulative
        # per-todo counter (persisted on milestone.data → survives re-fires;
        # the entry gate above reads it). planning_budget never raises.
        planning_budget.persist(
            milestone["id"],
            planning_budget.used(milestone) + int(getattr(result, "rounds", 0) or 0),
        )

        # If the model called submit_plan, the captured args ARE the
        # structured plan — override the freeform text with the
        # reconstructed JSON the rest of the pipeline accepts.
        if _submit_plan_capture:
            from v2.tool_schemas import reconstruct_plan_json  # noqa: PLC0415
            plan_text = reconstruct_plan_json(_submit_plan_capture)
            result.analysis = plan_text
            print(
                f"[planner] submit_plan CAPTURED for milestone="
                f"{milestone['id'][:12]} (files_to_modify="
                f"{len((_submit_plan_capture.get('machine_plan') or {}).get('files_to_modify') or [])}, "
                f"brief_chars={len(_submit_plan_capture.get('executor_brief') or '')})",
                flush=True,
            )

        marker = _detect_planner_marker(plan_text)

        # ── Self-recovery: BLOCKED on missing source ──────────────────
        # Common failure mode: model spent its budget drafting tests or
        # specs in the analysis output and never read the actual
        # component files, so when planning starts it correctly refuses
        # ("I can't generate diffs without reading the source"). Before
        # surfacing BLOCKED to the user, re-run ONCE with an explicit
        # "READ source files FIRST, do not write tests" instruction.
        # This recovers ~80% of these cases without user intervention.
        from v2.agents.planner_exhaustion_trigger import persist_trigger, readfirst_recovery_trigger  # noqa: PLC0415
        from v2.agents.planner_readfirst_trigger import (  # noqa: PLC0415
            gate_block_fallback_reason,
            needs_read_first_recovery,
            readfirst_block_reason,
        )
        # SISA 2026-09-07 (spec_14216a0e): widen this recovery trigger to the
        # whole retryable read-first class AND read a submit_plan JSON's anchored
        # `BLOCKED:` reason (invisible to the raw marker). See module docstring.
        # SISA 2026-09-09: fire the SAME recovery on the STRUCTURAL exhaustion
        # signal too — a non-external block that burned (nearly) the whole
        # per-pass round budget is read-first thrash regardless of wording, so
        # it no longer has to match the phrase allowlist. planner_exhaustion_
        # trigger resolves the cap + threshold and records the trigger source;
        # all of its try/except lives in that module, not here.
        _rf_reason = gate_block_fallback_reason(readfirst_block_reason(marker, plan_text, parse_plan_json=_parse_plan_json, anchored_reason=_plan_declares_blocked_anchored), result_ok=bool(getattr(result, "ok", True)), result_error=str(getattr(result, "error", "") or ""))  # noqa: PLC0415 — SISA 2026-09-17: an analysis-GATE rejection (ok=False, "Analysis blocked: …") carries its reason on result.error with a refusal analysis that has NO BLOCKED marker, so both seams above yield "" and the read-first recovery (incl. the structural zero_exposure net, which returns "" on empty reason) never fires — hard-failing a zero-read milestone a sibling recovered (spec_bee4f091). Fall back to the gate error; the is_external_block re-test below still excludes external blockers phrased in it.
        _rf_trigger = readfirst_recovery_trigger(
            _rf_reason,
            rounds_used=int(getattr(result, "rounds", 0) or 0),
            text_match=needs_read_first_recovery(_rf_reason),
            is_external_block=_plan_declares_blocked(_parse_plan_json(plan_text) or {}) or _plan_declares_blocked({"blocked_reason": _rf_reason}),
            # STRUCTURAL, wording+round independent (2026-09-14): a non-external
            # block where the planner opened ZERO source (code_exposure == 0) is
            # blind — recover regardless of phrasing/rounds. Surfaced from the
            # engine on UnifiedResult; None on legacy/error results → old path.
            code_exposure=getattr(result, "code_exposure", None),
        )
        # Jev: the wording-independent read-first judgement. In shadow it only
        # LOGS against the live trigger; under `jev_enforce` a CONFIDENT Jev "yes"
        # ADDS a read-first recovery the live trigger missed (it never cancels a
        # live trigger, and only calls Jev when the live trigger is empty).
        from v2 import jev as _jev  # noqa: PLC0415
        if _jev.enforce_enabled():
            if not _rf_trigger:
                _jev_rf = _jev.decide_readfirst(_rf_reason, rounds=int(getattr(result, "rounds", 0) or 0), code_exposure=getattr(result, "code_exposure", None), plan_tail=str(plan_text or ""), spec_id=_resolved_spec_id_p)
                if _jev_rf is True:
                    _rf_trigger = "jev"
                    if not _rf_reason:
                        _rf_reason = "Jev is confident the planner concluded without reading the relevant source code"
        else:
            _jev.shadow_readfirst(_rf_reason, rounds=int(getattr(result, "rounds", 0) or 0), code_exposure=getattr(result, "code_exposure", None), trigger=_rf_trigger, plan_tail=str(plan_text or ""), spec_id=_resolved_spec_id_p)
        # ── Confabulated-plan recovery (2026-09-17) ──────────────────────
        # The block-recovery above fires only on a BLOCK reason; the engine's
        # read-first-on-conclude EXEMPTS the submit_plan path. So a NON-blocked
        # submit_plan that cites files but was written with ZERO grounding (no tool
        # reads AND no pre-read injected) — confabulated/guessed paths — slips past
        # both. Force the SAME read-source recovery for it. A plan grounded entirely
        # in injected pre-read legitimately has code_exposure==0, so this only fires
        # when NO pre-read was injected (no false-trip on the healthy path).
        _confab_recover = False
        if not _rf_trigger and not marker["blocked"]:
            from v2.agents.planner_read_first import (  # noqa: PLC0415
                plan_confabulated_no_grounding,
            )
            _rf_mp = (_parse_plan_json(plan_text) or {}).get("machine_plan") or {}
            _rf_has_files = any(
                isinstance(_rf_mp.get(_b), list) and _rf_mp.get(_b)
                for _b in ("files_to_modify", "files_to_create", "files_to_delete")
            )
            _confab_recover = plan_confabulated_no_grounding(
                int(getattr(result, "code_exposure", 0) or 0),
                preread_injected=bool(_preread_block),
                plan_has_files=_rf_has_files,
            )
            if _confab_recover:
                _rf_trigger = "confabulated_no_grounding"
                _rf_reason = (
                    "the plan cited files to edit but the planner read ZERO source "
                    "(no tool reads, no pre-read) — its paths are unverified guesses"
                )
        if _rf_trigger:
            print(
                f"[planner] read-first recovery ({_rf_trigger}) — auto-retry once with read-first directive: "
                f"{_rf_reason[:120]}",
                flush=True,
            )
            persist_trigger(milestone["id"], _rf_trigger)
            recovery_context = (
                planner_context
                + "\n\n## CRITICAL — read-source recovery pass\n"
                + "The previous attempt was rejected: "
                + (_rf_reason or "missing source context")[:300]
                + "\n\nRules for THIS attempt:\n"
                + "  1. Use search_codebase + read_file to read the ACTUAL source files for every component / module mentioned in the prior analysis. Do not skip this step.\n"
                + "  2. Do NOT draft tests, specs, or sample code in your output. Output is plan diffs only.\n"
                + "  3. Each plan entry MUST cite the source file you read with a one-line excerpt as evidence.\n"
                + "  4. If you genuinely cannot find a file after searching, output BLOCKED with the exact path searched. Do NOT block on 'might be useful to read' — only on 'I searched and it does not exist.' EXCEPTION: if discovery marked the component 'missing' or the request names a NEW/absent endpoint, its absence is EXPECTED — that is a BUILD target: plan to CREATE it from the existing sibling service, do NOT block.\n"
            )
            try:
                result = await _followup_planning_pass(recovery_context, "readfirst_recovery", False)
                plan_text = result.analysis or ""
                marker = _detect_planner_marker(plan_text)
                if not marker["blocked"]:
                    print(f"[planner] recovery succeeded — plan now {len(plan_text)} chars", flush=True)
                else:
                    print(
                        f"[planner] recovery still blocked: "
                        f"{(marker['blocked_reason'] or '')[:120]}",
                        flush=True,
                    )
            except Exception as _rec_err:
                print(f"[planner] recovery attempt crashed: {_rec_err}", flush=True)

        no_diff = marker["no_diff"]
        no_diff_reason = marker["no_diff_reason"]
        ask_user = marker["ask_user"]
        ask_user_question = marker["ask_user_question"]
        blocked = marker["blocked"]
        blocked_reason = marker["blocked_reason"]
        # ── no_diff PROVENANCE (review must-fix, 2026-08-21) ─────────────
        # True ONLY when the no_diff classification came from the RAW
        # FIRST-LINE MARKER (`_detect_planner_marker` /
        # `NO_CHANGES_NEEDED:` anchor) — NEVER from the fuzzy
        # `_plan_declares_no_changes` substring match (broad phrases incl.
        # Arabic "بالفعل" / "already contains"). The ok-resolution below may
        # force ok=True for a no_diff outcome ONLY when this is True:
        # otherwise a genuinely-FAILED analysis (GATE-1 refusal, chain
        # exhaustion) whose failure NARRATIVE happens to fuzzy-match a
        # no-change phrase ("حاولت بالفعل قراءة الملفات لكن فشل الاستدعاء…")
        # would be flipped into a SILENT "no changes needed" completion —
        # the #397/#410/#424 dishonest-no-op class, in the single-project
        # no_diff path that has NO downstream honesty guard.
        _no_diff_authoritative = bool(marker["no_diff"])

        # ── 2026-05-24 inject-and-re-analyze recovery (S-THXKVJ) ────
        # When the planner produced internal-thinking output (pivoted
        # mid-document between root causes, admitted hypothesis wrong,
        # asked the reader to verify), the right move is NOT to reject
        # the plan and try a different model — the planner's confusion
        # is itself signal. It DISCOVERED something the analyzer
        # missed. Capture what it discovered, inject as new analysis
        # context, re-run the planner with a fresh single-hypothesis
        # mandate. Founder rule (2026-05-24): "the LLM said 'must
        # re-analyze' — this is good to inject and re-analyze". Use
        # the brain classifier (NOT regex word lists) so we catch the
        # semantic signal regardless of how the model phrased it.
        #
        # Acme S-THXKVJ failure shape: planner prescribed a
        # stepType fix early, mid-plan discovered the column doesn't
        # exist on the OptInSubmission table ("So my root cause
        # hypothesis is wrong, we must re-analyze"), pivoted to a
        # lead-FK theory but never converged. Executor got the
        # 11000-char contradicting mess, read code for 76-110 rounds,
        # produced 0 file changes. With this recovery, the planner's
        # observation ("the column doesn't exist") becomes input to
        # a fresh planner pass that produces ONE clean root cause.
        if not (no_diff or ask_user or blocked):
            try:
                from v2.gates import (  # noqa: PLC0415
                    detect_plan_needs_reanalysis,
                )
                _needs_re, _findings, _why = detect_plan_needs_reanalysis(
                    plan_text,
                    session_id=session.get("id", "") or "",
                    phone=session.get("phone", "") or "",
                    tenant_id=milestone.get("tenant_id", "") or "",
                )
                if _needs_re and _findings:
                    print(
                        f"[planner] REANALYSIS REQUIRED milestone="
                        f"{milestone['id'][:14]}: {_why[:160]} — "
                        f"injecting planner findings + re-running",
                        flush=True,
                    )
                    reanalysis_context = (
                        planner_context
                        + "\n\n## CRITICAL — re-analysis pass\n"
                        + "Your previous attempt produced contradictory "
                        + "output. The validator flagged: "
                        + (_why or "self-contradiction")[:240]
                        + "\n\nThe planner's own observations (use as "
                        + "ground truth — these came from real file "
                        + "reads in the previous round):\n"
                        + _findings
                        + "\n\nRules for THIS attempt:\n"
                        + "  1. Adopt the observations above as fact. "
                        + "Do NOT re-derive what was already discovered.\n"
                        + "  2. Produce ONE root cause and ONE fix. No "
                        + "alternatives, no 'maybe X or maybe Y'.\n"
                        + "  3. If after the above observations the fix "
                        + "is still unclear, emit `BLOCKED: <one-sentence "
                        + "reason>` instead of speculating.\n"
                        + "  4. Each plan entry MUST cite the source "
                        + "file with a line excerpt — no assumptions "
                        + "about property names or table columns.\n"
                    )
                    try:
                        _re_prev = (plan_text, result)  # keep it if the pass fails
                        result = _pt.reanalysis_result(
                            *_re_prev, await _followup_planning_pass(reanalysis_context, "reanalysis"),
                            _parse_plan_json, _detect_planner_marker, milestone["id"],
                            milestone.get("tenant_id", "") or "")
                        plan_text = result.analysis or ""
                        marker = _detect_planner_marker(plan_text)
                        no_diff = marker["no_diff"]
                        no_diff_reason = marker["no_diff_reason"]
                        ask_user = marker["ask_user"]
                        ask_user_question = marker["ask_user_question"]
                        blocked = marker["blocked"]
                        blocked_reason = marker["blocked_reason"]
                        # Marker provenance: raw first-line marker.
                        _no_diff_authoritative = bool(marker["no_diff"])
                        print(
                            f"[planner] reanalysis pass produced "
                            f"{len(plan_text)} chars (blocked={blocked} "
                            f"no_diff={no_diff})",
                            flush=True,
                        )
                    except Exception as _re_err:  # noqa: BLE001
                        print(
                            f"[planner] reanalysis re-run crashed "
                            f"(falling through with original plan): "
                            f"{_re_err}",
                            flush=True,
                        )
            except Exception as _det_err:  # noqa: BLE001
                # Detector unavailable — log and pass-through. A
                # classifier hiccup must not block planning; better to
                # ship a possibly-confused plan once than deadlock
                # every customer's spec on a brain outage.
                print(
                    f"[planner] reanalysis detector unavailable "
                    f"(non-fatal): {_det_err}",
                    flush=True,
                )

        if no_diff or ask_user or blocked:
            changes_text = ""
        else:
            changes_text = _extract_changes_section(plan_text) or plan_text

        # ── Layer 2: empty-machine-plan validator (2026-05-07) ────────
        # The planner sometimes emits JSON with all empty file arrays
        # AND placeholder text in `executor_brief` (e.g. `[Read X]`
        # bracket markers literally interpolated into the brief) AND
        # NO marker (no_diff/ask_user/blocked). This produces a 2KB
        # "plan" that's actually template text — it then gets rejected
        # by Gate 1 as "Preamble only" with a useless error message.
        #
        # Customer-visible failure 2026-05-06 (S-B6MFPC.M1, Studyportal):
        # plan was 2178 chars JSON with files_to_modify=[], _create=[],
        # _delete=[] and `executor_brief` containing literal "[Read the
        # dashboard template to understand layout and components]".
        #
        # Catch this shape upfront with a clearer error so the customer
        # message points at the real issue (planner produced no
        # actionable file changes) instead of generic "Preamble only".
        _empty_machine_plan = False
        _strict_exhausted = False  # success gate 2026-10-29: strict contract exhausted → milestone stops
        _customer_summary_bad: list[tuple[str, str]] = []
        # Discovery gap signal (2026-09-16): when discovery already localized a
        # concrete root cause / flagged a partial|broken|missing component, an
        # EMPTY plan that only NARRATES "already present" is the blinded-planner
        # signature — refuse the FUZZY no-op (force re-plan / honest fail) so the
        # customer never gets a false "already in place" with zero code changed
        # (live: National-Day Tamara bug re-sent 4×). A deliberate
        # NO_CHANGES_NEEDED marker still wins. See v2.agents.no_diff_gap_guard.
        # 2026-09-17 generalization: discovery localizes a gap only when it's
        # CONFIDENT (root_cause needs ≥0.6); a bug it classified as a bug but could
        # NOT confidently localize still false-completes via the fuzzy arm (measured:
        # PLANNING is ~50% of failure roots, dominated by these give-ups). So also
        # refuse the fuzzy no-op for any BUG-intent spec — a "something is broken"
        # request almost never legitimately resolves to fuzzy "already present".
        from v2.agents.no_diff_gap_guard import discovery_is_bug_intent, discovery_localized_a_gap
        _sess_data = session.get("data") if isinstance(session, dict) else None
        _discovery_has_gap = discovery_localized_a_gap(_sess_data, todo=todo)  # gap-guard-per-step
        _discovery_bug_intent = discovery_is_bug_intent(_sess_data)
        _refuse_fuzzy_no_diff = _discovery_has_gap or _discovery_bug_intent
        if not (no_diff or ask_user or blocked):
            _plan_obj = _parse_plan_json(plan_text)
            if _plan_obj is not None:
                _mp = _plan_obj.get("machine_plan") or {}
                _has_any = False
                for _bucket in ("files_to_modify", "files_to_create", "files_to_delete"):
                    _v = _mp.get(_bucket) or []
                    if isinstance(_v, list) and len(_v) > 0:
                        _has_any = True
                        break
                if not _has_any:
                    _empty_machine_plan = True
                    # Jev: is this empty "already present" plan a disguised
                    # give-up on a real gap? In shadow it only LOGS against the
                    # live guard; under `jev_enforce` a CONFIDENT Jev "yes" ADDS a
                    # refusal (→ PLAN_REPAIR / honest fail) the live guard missed.
                    # It never clears a live refusal.
                    from v2 import jev as _jev_nd  # noqa: PLC0415
                    if _jev_nd.enforce_enabled():
                        if not _refuse_fuzzy_no_diff:
                            _jev_ndv = _jev_nd.decide_no_diff(task_text, discovery_gap=_discovery_has_gap, bug_intent=_discovery_bug_intent, plan_tail=str(plan_text or ""), spec_id=_resolved_spec_id_p)
                            if _jev_ndv is True:
                                _refuse_fuzzy_no_diff = True
                    else:
                        _jev_nd.shadow_no_diff(task_text, discovery_gap=_discovery_has_gap, bug_intent=_discovery_bug_intent, refused=_refuse_fuzzy_no_diff, plan_tail=str(plan_text or ""), spec_id=_resolved_spec_id_p)
                    # ── 2026-06-16 hardening: empty plan that EXPLAINS it
                    # found nothing to change → treat as NO_CHANGES_NEEDED,
                    # not a hard block. The root-cause fix (analysis/planning
                    # read-only, unified.py) stops the workspace-poisoning
                    # that produced this, but a planner can still legitimately
                    # conclude "no edits required" (e.g. the requested state
                    # already holds) and phrase it in prose instead of the
                    # literal marker. Pre-fix that prose was invisible to the
                    # marker check → LAYER2 hard-failed a CORRECT no-op,
                    # discarding the spec (spec_a9153b2: planner wrote "No
                    # edits required. The working tree already contains the
                    # requested changes" in executor_brief → blocked → fail).
                    # Recognize the intent deterministically and reclassify as
                    # no_diff so the pipeline finishes cleanly instead of
                    # chain-walking + failing. Conservative: only fires on an
                    # EMPTY plan AND an explicit no-change phrase, so a real
                    # research-only/placeholder leak (no such phrase) still
                    # blocks as before.
                    #
                    # An ANCHORED ASK_USER in the structured prose is the
                    # planner's OWN explicit question — the strongest, most
                    # specific signal — and must beat the fuzzy no-change /
                    # blocked phrase heuristics below (the inversion where a
                    # fuzzy no-change match swallows an anchored ASK_USER is the
                    # defect: the question ends up dumped in no_diff_reason and
                    # the milestone silently completes). Route it into the
                    # existing ask_user park path so the customer is actually
                    # asked; skip the plan-repair loop (like the blocked
                    # branch) so the planner isn't pressured to invent files for
                    # a genuine ambiguity.
                    _asked_q = _plan_declares_ask_user(_plan_obj)
                    if _asked_q:
                        _empty_machine_plan = False
                        ask_user = True
                        ask_user_question = _asked_q
                        changes_text = ""
                        print(
                            f"[planner] empty plan + anchored ASK_USER in "
                            f"customer_summary → reclassified as ASK_USER "
                            f"(park + ask customer) (milestone="
                            f"{milestone['id'][:12]})",
                            flush=True,
                        )
                    elif _plan_declares_blocked_anchored(_plan_obj):
                        # An ANCHORED BLOCKED in the structured prose is the
                        # planner's OWN explicit escape hatch (the prompt and
                        # both repair directives tell it to put the marker
                        # exactly there) — it must beat the FUZZY no-change
                        # phrase match below. Observed live (spec_3787efb7,
                        # 2026-08-20): "BLOCKED: The prior analysis did not
                        # include…" fuzzy-matched a no-change phrase and was
                        # mislabeled NO_CHANGES_NEEDED — a dishonest no-op.
                        _empty_machine_plan = False
                        blocked = True
                        blocked_reason = _plan_declares_blocked_anchored(
                            _plan_obj
                        )
                        changes_text = ""
                        print(
                            f"[planner] empty plan + anchored BLOCKED in "
                            f"customer_summary → reclassified as BLOCKED "
                            f"(skip PLAN_REPAIR) (milestone="
                            f"{milestone['id'][:12]})",
                            flush=True,
                        )
                    elif _plan_declares_no_changes(_plan_obj) and _refuse_fuzzy_no_diff:
                        # Discovery localized a real gap OR classified this as a bug,
                        # yet the planner emitted an EMPTY plan claiming "already
                        # present" — the blinded-planner signature. Do NOT accept the
                        # fuzzy no-op: leave _empty_machine_plan=True so PLAN_REPAIR
                        # (forced below, even if the flag is off) re-plans for a real
                        # fix, or the LAYER2 guard hard-fails HONESTLY — never a false
                        # "already in place" with zero diff (National-Day Tamara,
                        # re-sent 5× → 4 PRs, 0 fixes, "THE BUG IS NOT BEING RESOLVED").
                        print(
                            f"[planner] empty plan + FUZZY no-change REFUSED — "
                            f"{'gap-localized' if _discovery_has_gap else 'bug-intent'}; "
                            f"forcing re-plan/honest fail instead of a false no-op "
                            f"(milestone={milestone['id'][:12]})",
                            flush=True,
                        )
                    elif _plan_declares_no_changes(_plan_obj):
                        _empty_machine_plan = False
                        no_diff = True
                        # FUZZY provenance — a broad substring match, NOT the
                        # raw first-line marker. The ok-resolution below must
                        # NOT force ok=True on this classification: when the
                        # same output carries the gate's ok=False (GATE-1
                        # refusal / chain exhaustion), main's fail-safe
                        # (honest hard-fail + retry, error preserved) wins.
                        _no_diff_authoritative = False
                        # Carry the planner's own justification to the
                        # customer so the no-op outcome is explained, not
                        # silent. Prefer customer_summary (customer-facing,
                        # in their language); fall back to executor_brief.
                        no_diff_reason = (
                            str(_plan_obj.get("customer_summary") or "").strip()
                            or str(_plan_obj.get("executor_brief") or "").strip()
                            or "No changes were required."
                        )[:500]
                        print(
                            f"[planner] empty plan + explicit no-change "
                            f"justification → reclassified as "
                            f"NO_CHANGES_NEEDED (milestone="
                            f"{milestone['id'][:12]})",
                            flush=True,
                        )
                    elif _plan_declares_blocked(_plan_obj):
                        # Finding 5.2 (2026-08-11 audit): the empty plan's prose
                        # is an HONEST external blocker (missing credentials /
                        # out-of-repo resource / needs manual action), not a
                        # placeholder. Reclassify to BLOCKED so the plan-repair
                        # loop below is SKIPPED (re-prompting can't unblock it and
                        # pressures the planner to INVENT files) and the customer
                        # gets an honest "blocked because X" — the `if blocked:`
                        # path wins over the empty-plan hard-fail downstream.
                        _empty_machine_plan = False
                        blocked = True
                        blocked_reason = (
                            str(_plan_obj.get("customer_summary") or "").strip()
                            or str(_plan_obj.get("executor_brief") or "").strip()
                            or str(_plan_obj.get("blocked_reason") or "").strip()
                            or "The planner reported an external blocker it "
                               "cannot resolve in code."
                        )[:500]
                        changes_text = ""
                        print(
                            f"[planner] empty plan + honest-blocker prose → "
                            f"reclassified as BLOCKED (skip PLAN_REPAIR) "
                            f"(milestone={milestone['id'][:12]})",
                            flush=True,
                        )

                # ── Pillar 3: empty-plan REPAIR loop ───
                # 2026-06-27 — the #1 FIXABLE planner failure
                # (`planner_emitted_empty_plan`) had ZERO repair: the
                # planner emits a machine_plan with all-empty file
                # buckets AND no NO_CHANGES_NEEDED/ASK_USER/BLOCKED
                # marker, and the LAYER2 guard below hard-fails it with
                # no second chance — detection happens DOWNSTREAM of the
                # chain-walk + force_answer retry machinery. A clean
                # re-prompt that names the specific defect ("your plan
                # was EMPTY — do exactly one of: list real files OR emit
                # NO_CHANGES_NEEDED") recovers most of these.
                #
                # (default OFF → zero behavior
                # change). Up to TWO corrective re-prompts. Each outcome:
                #   - repaired plan has files in any bucket → adopt it,
                #     clear _empty_machine_plan, break.
                #   - valid no_diff (marker or no-change prose) → set
                #     no_diff + reason, clear flag, break.
                #   - ask_user → set ask_user + question, clear flag, break.
                #   - else → loop again.
                # Wrapped in try/except: on ANY error we leave
                # _empty_machine_plan as-is so the existing hard-fail
                # still fires. Repair must never crash the planner.
                if _empty_machine_plan and (_plan_repair_enabled() or _refuse_fuzzy_no_diff):
                    try:
                        _repair_directive = (
                            "\n\n## CRITICAL — empty-plan repair pass\n"
                            "Your previous submit_plan was EMPTY — zero "
                            "files_to_modify / files_to_create / "
                            "files_to_delete AND no NO_CHANGES_NEEDED / "
                            "ASK_USER / BLOCKED marker. That is a hard "
                            "error that loops the pipeline.\n\n"
                            "Do EXACTLY ONE of these:\n"
                            "  (1) List the REAL files to edit in "
                            "machine_plan.files_to_modify — each a "
                            "repo-relative path you have READ, with the "
                            "exact change and its executor_brief block.\n"
                            "  (2) If this todo needs NO code changes "
                            "(research / analysis / already done), put "
                            "`NO_CHANGES_NEEDED: <reason>` as the FIRST "
                            "LINE of customer_summary.\n"
                            "  (3) If you genuinely CANNOT proceed without a "
                            "specific answer from the customer (a real "
                            "ambiguity reading files cannot resolve), put "
                            "`ASK_USER: <single question>` as the FIRST LINE "
                            "of customer_summary — do NOT fake a no-change or "
                            "invent files to escape the loop.\n\n"
                            "Decide NOW — do not keep investigating unless "
                            "you have read zero files."
                        )
                        _repair_max = 2
                        for _repair_attempt in _vs.repair_attempts(_repair_max):  # planner-same-answer-stop
                            print(
                                f"[planner] PLAN_REPAIR attempt "
                                f"{_repair_attempt}/{_repair_max}: empty "
                                f"machine_plan with no marker — re-prompting "
                                f"(milestone={milestone['id'][:12]})",
                                flush=True,
                            )
                            _repair_context = planner_context + _repair_directive
                            _repair_result = await _followup_planning_pass(_repair_context, "plan_repair")
                            _repair_text = _repair_result.analysis or ""
                            _repair_marker = _detect_planner_marker(_repair_text)
                            _repair_obj = _parse_plan_json(_repair_text)

                            # Outcome A — repaired plan HAS files.
                            _repair_has_files = False
                            if _repair_obj is not None:
                                _r_mp = _repair_obj.get("machine_plan") or {}
                                for _bk in (
                                    "files_to_modify",
                                    "files_to_create",
                                    "files_to_delete",
                                ):
                                    _bv = _r_mp.get(_bk) or []
                                    if isinstance(_bv, list) and len(_bv) > 0:
                                        _repair_has_files = True
                                        break
                            if _repair_has_files:
                                plan_text = _repair_text
                                _plan_obj = _repair_obj
                                result = _repair_result
                                result.analysis = plan_text
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_REPAIR attempt "
                                    f"{_repair_attempt} SUCCEEDED — repaired "
                                    f"plan now has file changes "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome C — ASK_USER. Checked BEFORE no_diff: an
                            # anchored ASK_USER in the repaired plan's STRUCTURED
                            # customer_summary (not just the raw first line) is a
                            # genuine question that must PARK — otherwise Outcome
                            # B's no-change prose fallback swallows it into
                            # no_diff_reason (the same asymmetry the initial-plan
                            # path above closes).
                            _repair_asked_q = _plan_declares_ask_user(_repair_obj or {})
                            if _repair_marker["ask_user"] or _repair_asked_q:
                                plan_text = _repair_text
                                # `_repair_obj` is None when the repair arrived
                                # as a BARE first-line marker (not JSON) — a
                                # valid escape-hatch the directive invites. Keep
                                # `_plan_obj` a dict so the `_plan_obj is not
                                # None` branch invariant (customer-summary scan
                                # below, line ~3828) is never broken by a
                                # marker-only outcome.
                                _plan_obj = _repair_obj or {}
                                result = _repair_result
                                result.analysis = plan_text
                                ask_user = True
                                ask_user_question = (
                                    _repair_marker["ask_user_question"]
                                    or _repair_asked_q
                                    or ""
                                )
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_REPAIR attempt "
                                    f"{_repair_attempt} → ASK_USER "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome C2 — BLOCKED. The repair directive
                            # itself offers "BLOCKED (with the reason)" as an
                            # escape hatch; honor it whether it arrives as the
                            # raw first-line marker OR anchored in the
                            # structured customer_summary/executor_brief (the
                            # exact place the planner prompt says markers go).
                            # Checked BEFORE no_diff so an honest blocker is
                            # never fuzzy-matched into a dishonest no-op
                            # (spec_3787efb7, 2026-08-20). Re-prompting can't
                            # unblock it — stop the loop and surface it.
                            _repair_blocked_q = _plan_declares_blocked_anchored(
                                _repair_obj or {}
                            )
                            if _repair_marker["blocked"] or _repair_blocked_q:
                                plan_text = _repair_text
                                # Marker-only (non-JSON) repair → `_repair_obj`
                                # is None; coerce to {} so the shared
                                # `_plan_obj is not None` branch below never
                                # dereferences None (see Outcome C note).
                                _plan_obj = _repair_obj or {}
                                result = _repair_result
                                result.analysis = plan_text
                                blocked = True
                                blocked_reason = (
                                    _repair_marker["blocked_reason"]
                                    or _repair_blocked_q
                                    or ""
                                )
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_REPAIR attempt "
                                    f"{_repair_attempt} → BLOCKED "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome B — valid NO_CHANGES_NEEDED. On a gap-localized
                            # OR bug-intent spec the FUZZY prose arm is disabled — only
                            # a DELIBERATE first-line marker is honored, so the planner
                            # can't rationalize the same empty no-op back into a false
                            # completion inside repair.
                            if _repair_marker["no_diff"] or (
                                _repair_obj is not None
                                and not _refuse_fuzzy_no_diff
                                and _plan_declares_no_changes(_repair_obj)
                            ):
                                plan_text = _repair_text
                                # A bare first-line `NO_CHANGES_NEEDED:` marker
                                # parses to None (not JSON) yet is a valid
                                # outcome; coerce to {} so the customer-summary
                                # scan (~line 3828) in this same branch never
                                # hits `None.get(...)` (the AttributeError that
                                # failed spec_a92978d9 todo#4 live, 2026-10-01).
                                _plan_obj = _repair_obj or {}
                                result = _repair_result
                                result.analysis = plan_text
                                no_diff = True
                                # Authoritative ONLY via the raw first-line
                                # marker; the fuzzy prose arm must not let
                                # the ok-resolution void a gate ok=False.
                                _no_diff_authoritative = bool(
                                    _repair_marker["no_diff"]
                                )
                                no_diff_reason = (
                                    (_repair_marker["no_diff_reason"] or "").strip()
                                    or (
                                        str((_repair_obj or {}).get("customer_summary") or "").strip()
                                        if _repair_obj is not None else ""
                                    )
                                    or "No changes were required."
                                )[:500]
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_REPAIR attempt "
                                    f"{_repair_attempt} → NO_CHANGES_NEEDED "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome D — still empty: loop (or exhaust).
                            print(
                                f"[planner] PLAN_REPAIR attempt "
                                f"{_repair_attempt} still empty/no-op — "
                                f"{'retrying' if _repair_attempt < _repair_max else 'exhausted, hard-fail will apply'} "
                                f"(milestone={milestone['id'][:12]})",
                                flush=True,
                            )
                    except Exception as _repair_err:  # noqa: BLE001
                        # Never crash the planner. Leave _empty_machine_plan
                        # untouched so the existing LAYER2 hard-fail below
                        # still applies exactly as before repair was added.
                        print(
                            f"[planner] PLAN_REPAIR crashed (non-fatal, "
                            f"falling through to hard-fail): "
                            f"{type(_repair_err).__name__}: "
                            f"{str(_repair_err)[:160]} "
                            f"(milestone={milestone['id'][:12]})",
                            flush=True,
                        )

                # ── Plan-time contract check ───────────────────────────────
                # Deterministically compare the plan's machine_plan.contract_
                # bindings echo against the COMPILED contracts THIS todo is party
                # to; on drift (wrong method/path/fields, or a contract never
                # echoed), re-plan ONCE with the exact divergence named — BEFORE
                # paying execution cost (the finalize conformance check is the
                # last line, this is the first). Enforced directly. Never crashes
                # the planner.
                if _plan_obj is not None and not (
                        no_diff or ask_user or blocked or _empty_machine_plan):
                    try:
                        from v2.contracts import plan_gate as _pg  # noqa: PLC0415
                        from v2.contracts import route_lock as _pg_rl  # noqa: PLC0415
                        _pg_sd = session.get("data") or {} if isinstance(session, dict) else {}
                        _pg_sid = (_pg_sd.get("spec_id")
                                   or (_pg_sd.get("todo_pipeline_v2") or {}).get("spec_id")
                                   or (_pg_sd.get("spec") or {}).get("id") or "")
                        _pid, _tidx, _tid = _pg_rl._todo_identity(todo, {})
                        _pg_directive = _pg.enforce(
                            session=session,
                            spec={"id": _pg_sid} if _pg_sid else None,
                            plan_obj=_plan_obj,
                            project_id=_pid or milestone.get("project_id", ""),
                            todo_idx=_tidx, todo_id=_tid or "",
                            tenant_id=milestone.get("tenant_id", "") or "")
                        if _pg_directive:
                            print(f"[planner] GATE2 contract drift → re-plan "
                                  f"(milestone={milestone['id'][:12]})", flush=True)
                            _pg_res = await _followup_planning_pass(
                                planner_context + "\n\n" + _pg_directive, "gate2_contract")
                            _pg_obj = _parse_plan_json(_pg_res.analysis or "")
                            # Adopt ONLY a re-plan that still has real file
                            # changes — never let an empty / NO_CHANGES / ASK_USER
                            # re-plan slip past the empty-plan guard (already
                            # evaluated on the original). If the re-plan is not a
                            # clean actionable plan, keep the original + log.
                            _pg_has_files = False
                            if _pg_obj is not None:
                                _pg_mp = _pg_obj.get("machine_plan") or {}
                                for _pg_bk in ("files_to_modify", "files_to_create",
                                               "files_to_delete"):
                                    if (_pg_mp.get(_pg_bk) or []):
                                        _pg_has_files = True
                                        break
                            if _pg_has_files and not _detect_planner_marker(
                                    _pg_res.analysis or "")["ask_user"]:
                                plan_text = _pg_res.analysis or ""
                                _plan_obj = _pg_obj
                                result = _pg_res
                                result.analysis = plan_text
                            else:
                                print(f"[planner] GATE2 re-plan not adopted "
                                      f"(empty/marker) — kept original "
                                      f"(milestone={milestone['id'][:12]})",
                                      flush=True)
                    except Exception as _pg_err:  # noqa: BLE001
                        print(f"[planner] GATE2 skipped (non-fatal): "
                              f"{type(_pg_err).__name__}", flush=True)

                    # Contract-derived acceptance criteria — the pipeline adds
                    # them (not the planner's invention) so "it works" is checked
                    # against the pinned interface. Merged into the plan.
                    try:
                        from v2.contracts import plan_gate as _pgc  # noqa: PLC0415
                        _cc = _pgc.contract_acceptance_criteria(
                            session=session,
                            spec={"id": _pg_sid} if _pg_sid else None,
                            project_id=_pid or milestone.get("project_id", ""),
                            todo_idx=_tidx, todo_id=_tid or "")
                        if _cc and isinstance(_plan_obj, dict):
                            _mp2 = _plan_obj.setdefault("machine_plan", {})
                            _ac = list(_mp2.get("acceptance_criteria") or [])
                            for _c in _cc:
                                if _c not in _ac:
                                    _ac.append(_c)
                            _mp2["acceptance_criteria"] = _ac
                            plan_text = json.dumps(_plan_obj, ensure_ascii=False)
                            if result is not None:
                                result.analysis = plan_text
                    except Exception as _cc_err:  # noqa: BLE001
                        print(f"[planner] contract-acceptance skipped: "
                              f"{type(_cc_err).__name__}", flush=True)

                # ── Customer summary Layer 2 — 2026-05-28 ───────────────
                # The planner's prompt (line ~2165) forbids file paths,
                # table names, migration filenames, SDK CLI commands,
                # SQL types in `customer_summary`. Strong models still
                # violate it (deepseek-v4-pro shipped
                # "إضافة عمود `bridgeConfig` من نوع `nvarchar(max)` …
                #  شغّل `dotnet ef migrations add`" to a customer on
                # 2026-05-27). Layer 1 prompt rules cannot be the only
                # defense. Scan the emitted summary deterministically;
                # any hit triggers chain-walk to the next model in
                # `stage_model_config`, same mechanism that handles
                # `_empty_machine_plan`. Cleared models often re-emit
                # the same string verbatim; the chain-walker then runs
                # the next model, which usually produces a clean
                # summary because the prompt itself is sound — only
                # this specific model invocation went off-policy.
                _customer_summary_bad = find_customer_summary_violations(
                    (_plan_obj.get("customer_summary") or "")
                )
                # ── 2026-06-10 (over-forcing audit F5): rescue tier ──
                # Pre-fix ANY violation chain-walked the WHOLE plan —
                # a near-miss summary (1-2 tokens, e.g. one table name
                # in a DB-schema task) threw away a good machine_plan +
                # executor_brief and re-ran the full planner on the
                # next model. Under that pressure the surviving model
                # learns vagueness: precision punished, mush passes.
                # New: ≤2 violations → rewrite JUST the summary via the
                # metadata tier, re-validate, keep the plan. ≥3 (a real
                # engineering changelog) or rewrite failure → original
                # chain-walk path unchanged.
                if _customer_summary_bad and len(_customer_summary_bad) <= 2:
                    try:
                        from claude_runner import quick_llm  # noqa: PLC0415
                        _dirty = _plan_obj.get("customer_summary") or ""
                        _toks = ", ".join(
                            repr(t) for _, t in _customer_summary_bad
                        )
                        _rw = await asyncio.to_thread(
                            quick_llm,
                            [{
                                "role": "user",
                                "content": (
                                    "Rewrite this customer-facing summary "
                                    "so it no longer contains these "
                                    f"technical tokens: {_toks}. Replace "
                                    "each with a plain product-language "
                                    "description (e.g. a table name "
                                    "becomes 'the new coaching products "
                                    "record'). Keep the SAME language, "
                                    "meaning and roughly the same length. "
                                    "Return ONLY the rewritten summary "
                                    "text, nothing else.\n\n"
                                    f"{_dirty}"
                                ),
                            }],
                            "metadata",
                            500,
                        )
                        _rw = (_rw or "").strip()
                        if _rw and not find_customer_summary_violations(_rw):
                            _plan_obj["customer_summary"] = _rw
                            plan_text = json.dumps(
                                _plan_obj, ensure_ascii=False,
                            )
                            result.analysis = plan_text
                            print(
                                f"[planner] customer_summary REWRITTEN "
                                f"in-place ({len(_customer_summary_bad)} "
                                f"violation(s) scrubbed, plan kept) "
                                f"milestone={milestone['id'][:12]}",
                                flush=True,
                            )
                            _customer_summary_bad = []
                        else:
                            # Deterministic scrub — the LLM rewrite is unreliable
                            # when the customer's own request names the token
                            # (spec_8f028efc: 'MAS_TRA_Courses'). Strip it and
                            # KEEP the plan; never fail a viable spec on a cosmetic
                            # summary token (I1: never block the customer's task).
                            from v2.summary_scrub import scrub_summary_tokens  # noqa: PLC0415
                            _plan_obj["customer_summary"] = scrub_summary_tokens(
                                _dirty, _customer_summary_bad)
                            plan_text = json.dumps(_plan_obj, ensure_ascii=False)
                            result.analysis = plan_text
                            print(
                                f"[planner] customer_summary DETERMINISTICALLY "
                                f"scrubbed ({len(_customer_summary_bad)} token(s), "
                                f"plan kept) milestone={milestone['id'][:12]}",
                                flush=True,
                            )
                            _customer_summary_bad = []
                    except Exception as _rw_err:  # noqa: BLE001
                        # Even if the rewrite crashed, scrub deterministically +
                        # keep the plan rather than fail the task.
                        from v2.summary_scrub import scrub_summary_tokens  # noqa: PLC0415
                        _plan_obj["customer_summary"] = scrub_summary_tokens(
                            _dirty, _customer_summary_bad)
                        plan_text = json.dumps(_plan_obj, ensure_ascii=False)
                        result.analysis = plan_text
                        _customer_summary_bad = []
                        print(
                            f"[planner] customer_summary rewrite crashed; "
                            f"deterministically scrubbed instead: "
                            f"{type(_rw_err).__name__}: {str(_rw_err)[:100]}",
                            flush=True,
                        )
            else:
                # ── Pillar 3b: CONTRACT-VIOLATION REPAIR ──
                # 2026-06-27 — make the structured machine_plan the ONLY
                # trusted source of truth. We are in the `_plan_obj is None`
                # branch: `_parse_plan_json(plan_text)` found NO structured
                # machine_plan at all (the model emitted prose, or JSON
                # without a `machine_plan` key). Under the strict flag that
                # IS a contract violation — prose plans are not accepted —
                # so we run the SAME corrective re-prompt the empty-plan
                # repair loop uses, but with a directive that names the
                # specific defect: "your output had no structured
                # machine_plan; call submit_plan or use an escape-hatch
                # marker." Mirrors the Pillar-3 loop's outcome handling
                # (A=repaired-has-files, B=no_diff, C=ask_user, D=loop).
                #
                # Only fires when there's NO escape-hatch marker — the
                # enclosing `if not (no_diff or ask_user or blocked):`
                # already guarantees that. . On exhaustion
                # the milestone STOPS (success gate 2026-10-29); on ANY exception the
                # existing detection applies. Repair must never crash the planner.
                if _plan_repair_enabled() and _plan_contract_strict_enabled():
                    try:
                        _contract_directive = (
                            "\n\n## CRITICAL — contract-violation repair pass\n"
                            "Your output did NOT contain a structured "
                            "machine_plan via submit_plan. The machine_plan "
                            "IS the contract — prose plans are NOT accepted.\n\n"
                            "Do EXACTLY ONE of these:\n"
                            "  (1) Call submit_plan with "
                            "machine_plan.files_to_modify — each a "
                            "repo-relative path you have READ, with the "
                            "exact change in its executor_brief block.\n"
                            "  (2) If this todo needs NO code changes "
                            "(research / analysis / already done), use "
                            "NO_CHANGES_NEEDED with a reason.\n"
                            "  (3) If you cannot proceed, use ASK_USER "
                            "(with the question) or BLOCKED (with the "
                            "reason).\n\n"
                            "Do it now — call submit_plan."
                        )
                        _contract_max = 2
                        for _contract_attempt in range(1, _contract_max + 1):
                            print(
                                f"[planner] PLAN_CONTRACT_STRICT repair attempt "
                                f"{_contract_attempt}/{_contract_max}: no "
                                f"structured machine_plan — re-prompting "
                                f"(milestone={milestone['id'][:12]})",
                                flush=True,
                            )
                            _contract_context = planner_context + _contract_directive
                            _contract_result = await _followup_planning_pass(_contract_context, "contract_strict")
                            _contract_text = _contract_result.analysis or ""
                            _contract_marker = _detect_planner_marker(_contract_text)
                            _contract_obj = _parse_plan_json(_contract_text)

                            # Outcome A — repaired plan now HAS a structured
                            # machine_plan with files in any bucket.
                            _contract_has_files = False
                            if _contract_obj is not None:
                                _c_mp = _contract_obj.get("machine_plan") or {}
                                for _cbk in (
                                    "files_to_modify",
                                    "files_to_create",
                                    "files_to_delete",
                                ):
                                    _cbv = _c_mp.get(_cbk) or []
                                    if isinstance(_cbv, list) and len(_cbv) > 0:
                                        _contract_has_files = True
                                        break
                            if _contract_has_files:
                                plan_text = _contract_text
                                _plan_obj = _contract_obj
                                result = _contract_result
                                result.analysis = plan_text
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_CONTRACT_STRICT attempt "
                                    f"{_contract_attempt} SUCCEEDED — output now "
                                    f"carries a structured machine_plan with "
                                    f"file changes "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome C — ASK_USER. Checked FIRST among the
                            # escape hatches (mirrors the PLAN_REPAIR loop,
                            # resolving the standing TODO): an anchored
                            # ASK_USER in the structured customer_summary —
                            # the exact place the planner prompt says markers
                            # go — is a genuine question that must PARK, not
                            # fall through to a fuzzy no-change match.
                            _contract_asked_q = _plan_declares_ask_user(
                                _contract_obj or {}
                            )
                            if _contract_marker["ask_user"] or _contract_asked_q:
                                plan_text = _contract_text
                                _plan_obj = _contract_obj
                                result = _contract_result
                                result.analysis = plan_text
                                ask_user = True
                                ask_user_question = (
                                    _contract_marker["ask_user_question"]
                                    or _contract_asked_q
                                    or ""
                                )
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_CONTRACT_STRICT attempt "
                                    f"{_contract_attempt} → ASK_USER "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome C2 — BLOCKED. A genuine block is a
                            # valid escape hatch; honor it and stop — whether
                            # it arrives as the raw first-line marker OR
                            # anchored in the structured prose. Checked BEFORE
                            # no_diff so an honest "BLOCKED: …" is never
                            # fuzzy-matched into a dishonest NO_CHANGES_NEEDED
                            # (observed LIVE on spec_3787efb7 / ms_dcbc9afd,
                            # 2026-08-20 22:02 UTC: customer_summary began
                            # "BLOCKED: The prior analysis did not include…"
                            # yet was adopted as no_diff).
                            _contract_blocked_q = _plan_declares_blocked_anchored(
                                _contract_obj or {}
                            )
                            if _contract_marker["blocked"] or _contract_blocked_q:
                                plan_text = _contract_text
                                _plan_obj = _contract_obj
                                result = _contract_result
                                result.analysis = plan_text
                                blocked = True
                                blocked_reason = (
                                    _contract_marker["blocked_reason"]
                                    or _contract_blocked_q
                                    or ""
                                )
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_CONTRACT_STRICT attempt "
                                    f"{_contract_attempt} → BLOCKED "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome B — valid NO_CHANGES_NEEDED (raw marker
                            # or explicit no-change prose). Deliberately AFTER
                            # the ASK_USER / BLOCKED hatches: fuzzy phrases
                            # must never swallow an explicit escape marker.
                            if _contract_marker["no_diff"] or (
                                _contract_obj is not None
                                and _plan_declares_no_changes(_contract_obj)
                            ):
                                plan_text = _contract_text
                                _plan_obj = _contract_obj
                                result = _contract_result
                                result.analysis = plan_text
                                no_diff = True
                                # Authoritative ONLY via the raw first-line
                                # marker; the fuzzy prose arm must not let
                                # the ok-resolution void a gate ok=False.
                                _no_diff_authoritative = bool(
                                    _contract_marker["no_diff"]
                                )
                                no_diff_reason = (
                                    (_contract_marker["no_diff_reason"] or "").strip()
                                    or (
                                        str((_contract_obj or {}).get("customer_summary") or "").strip()
                                        if _contract_obj is not None else ""
                                    )
                                    or "No changes were required."
                                )[:500]
                                _empty_machine_plan = False
                                print(
                                    f"[planner] PLAN_CONTRACT_STRICT attempt "
                                    f"{_contract_attempt} → NO_CHANGES_NEEDED "
                                    f"(milestone={milestone['id'][:12]})",
                                    flush=True,
                                )
                                break

                            # Outcome D — still no structured machine_plan: loop; on exhaustion the
                            # milestone STOPS (success gate 2026-10-29 — never run a prose plan).
                            _strict_exhausted = _contract_attempt >= _contract_max
                            print(
                                f"[planner] PLAN_CONTRACT_STRICT attempt "
                                f"{_contract_attempt} still has no structured "
                                f"machine_plan — "
                                f"{'retrying' if _contract_attempt < _contract_max else 'exhausted, existing failure path applies'} "
                                f"(milestone={milestone['id'][:12]})",
                                flush=True,
                            )
                    except Exception as _contract_err:  # noqa: BLE001
                        # Never crash the planner. Leave _plan_obj /
                        # _empty_machine_plan untouched so the existing
                        # JSON-without-machine_plan detection + downstream
                        # PLAN_PARSE_FAILED behavior apply exactly as before.
                        print(
                            f"[planner] PLAN_CONTRACT_STRICT repair crashed "
                            f"(non-fatal, falling through to existing path): "
                            f"{type(_contract_err).__name__}: "
                            f"{str(_contract_err)[:160]} "
                            f"(milestone={milestone['id'][:12]})",
                            flush=True,
                        )

                # ── 2026-05-24 upstream-cause fix (spec_0983ce59b31b4771) ──
                # _parse_plan_json above is STRICT — it returns None when
                # the plan is a JSON object missing the `machine_plan` key.
                # That case (planner emitted only `executor_brief` +
                # `customer_summary`) silently slipped through this layer-2
                # validator because the `if _plan_obj is not None` branch
                # never entered. The plan then died downstream at the
                # pre-execution PLAN_PARSE_FAILED gate.
                #
                # Catch it here so the planner chain-walks to the next
                # model instead. Same flag, same error path — the chain
                # walker treats this as "this model couldn't comply, try
                # the next one in stage_model_config".
                try:
                    _raw = (plan_text or "").lstrip()
                    if _raw.startswith("```"):
                        _nl = _raw.find("\n")
                        if _nl != -1:
                            _raw = _raw[_nl + 1:]
                        if _raw.rstrip().endswith("```"):
                            _raw = _raw.rstrip()[:-3]
                        _raw = _raw.strip()
                    if _raw.startswith("{"):
                        _loose = json.loads(_raw)
                        if isinstance(_loose, dict) and "machine_plan" not in _loose:
                            _empty_machine_plan = True
                            print(
                                f"[planner] LAYER2 detected JSON plan WITHOUT "
                                f"machine_plan (keys={sorted(_loose.keys())[:4]}) "
                                f"— treating as empty plan; chain-walker will "
                                f"try the next model. milestone={milestone['id'][:12]}",
                                flush=True,
                            )
                except Exception:
                    # Not parseable JSON — let other layers (regex,
                    # changes_text checks) handle it. This branch is
                    # additive, not authoritative.
                    pass

        (plan_text, result, changes_text, no_diff, _no_diff_authoritative, no_diff_reason, ask_user, ask_user_question,
         blocked, blocked_reason, _empty_machine_plan, _pf_err) = await _mig.plan_files_gate(_mig.PlanState(  # plan-require-files
            plan_text, result, changes_text, no_diff, _no_diff_authoritative, no_diff_reason, ask_user, ask_user_question,
            blocked, blocked_reason, _empty_machine_plan, ""), strict_exhausted=_strict_exhausted, followup=_followup_planning_pass,
            context=planner_context, extract=_extract_plan_file_paths, marker=_detect_planner_marker,
            changes=_extract_changes_section, mid=milestone["id"])
        plan_text = _ntg.strip_result(plan_text, result, _ntg_d, milestone["id"])  # planned test files leave
        # CLAUDE.md Law #3 (Evidence > Assumption) + Law #6 (Fail
        # Loud): ok=True with empty plan and NO explicit marker is
        # ambiguous — fail. BLOCKED is also a hard failure; ASK_USER
        # and NO_CHANGES_NEEDED are valid non-plan outcomes.
        ok_flag = result.ok
        err_str = result.error or ""
        if blocked:
            ok_flag = False
            err_str = blocked_reason or "planner emitted BLOCKED"
        elif _customer_summary_bad:
            # Layer 2: the summary carries forbidden engineering tokens. Rather
            # than chain-walk/fail a VIABLE plan (spec_8f028efc died this way),
            # deterministically scrub the summary and ship — never fail the
            # customer's task on a cosmetic summary token (I1). Chain-walk stays
            # ONLY as the fallback if the scrub itself can't run.
            from v2.summary_scrub import scrub_summary_tokens  # noqa: PLC0415
            _n_bad = len(_customer_summary_bad)
            try:
                _po = json.loads(plan_text)
                _po["customer_summary"] = scrub_summary_tokens(
                    _po.get("customer_summary") or "", _customer_summary_bad)
                plan_text = json.dumps(_po, ensure_ascii=False)
                result.analysis = plan_text
                _customer_summary_bad = []
                print(
                    f"[planner] customer_summary Layer-2: {_n_bad} token(s) "
                    f"scrubbed deterministically (plan kept) "
                    f"milestone={milestone['id'][:12]}",
                    flush=True,
                )
            except Exception:
                ok_flag = False
                err_str = "customer_summary_engineering_changelog: scrub failed"
        elif _empty_machine_plan:
            # Layer 2 fires — explicit error name so the customer
            # message + ops triage clearly attributes the failure
            # to a planner emitting no actionable file changes.
            ok_flag = False
            err_str = _pf_err or _vs.empty_plan_error(milestone["id"], (
                "planner_emitted_empty_plan: machine_plan has no "
                "files_to_modify, files_to_create, or files_to_delete "
                "and the planner did not raise NO_CHANGES_NEEDED / "
                "ASK_USER / BLOCKED. This is a research-only or "
                "placeholder output that shouldn't have reached planning."
            ))
            print(
                f"[planner] LAYER2 BLOCKED: empty machine_plan with no marker "
                f"(plan_chars={len(plan_text)}, milestone={milestone['id'][:12]})",
                flush=True,
            )
        elif _strict_exhausted and not (ask_user or no_diff):  # success gate: a prose plan never runs
            ok_flag, err_str = False, _sgate.PLAN_STRICT_ERR
        elif (ask_user or (no_diff and _no_diff_authoritative)) and not ok_flag:
            # A classified non-plan outcome (NO_CHANGES_NEEDED / ASK_USER) is
            # authoritative — never voided by a stale ok=False on the SAME
            # output. The exposed path (observed LIVE, spec_3787efb7 /
            # ms_dcbc9afd 2026-08-20 22:02 UTC): a repair-loop run's free-text
            # validation gate blocks the raw output (`Analysis blocked:
            # Refusal…` → UnifiedResult.ok=False, analysis preserved), the
            # repair loop then parses that preserved analysis and adopts a
            # valid marker outcome (`result = _contract_result`) — but
            # `ok_flag = result.ok` above re-imports the gate's False, so the
            # milestone hard-fails ANYWAY and the DAG burns another full
            # attempt. Worse, `_ms_plan(ok=False, no_diff=True, error=…)`
            # persisted a self-contradictory row (data.no_diff=true AND
            # data.last_error set) that poisons downstream triage.
            #
            # PROVENANCE GATE (review must-fix, 2026-08-21): no_diff earns
            # this override ONLY when `_no_diff_authoritative` — i.e. it came
            # from the RAW FIRST-LINE `NO_CHANGES_NEEDED:` marker. A no_diff
            # from the FUZZY `_plan_declares_no_changes` substring match does
            # NOT: a genuinely-FAILED analysis (GATE-1 refusal, chain
            # exhaustion) whose failure narrative fuzzy-matches a no-change
            # phrase must keep main's fail-safe — honest hard-fail + retry,
            # error trail preserved — never a silent "no changes needed"
            # completion (the #397/#410/#424 dishonest-no-op class; the
            # single-project no_diff path has NO downstream honesty guard).
            # ask_user is ungated: all its sources are marker/strict-anchored
            # (`_detect_planner_marker` / `_plan_declares_ask_user`).
            # (BLOCKED stays a hard failure via the branch above.)
            ok_flag = True
            err_str = ""
        elif ok_flag and not (no_diff or ask_user) and not changes_text.strip():
            ok_flag = False
            err_str = (
                "planner returned no actionable changes and no "
                "NO_CHANGES_NEEDED / ASK_USER / BLOCKED marker"
            )

        # ── Phase 2.1: hex literal enforcement gate ────────────────
        # Reject plans that introduce hex color literals not cited from
        # any token source (edit project's existing tokens OR brand-source
        # project's design system). Customer-visible 2026-05-07 PR #52:
        # planner emitted `#ec5252` red-pink as primary fallback while
        # Example Website's actual primary is `#FF5655` coral. Caught
        # only by manual review; the gate makes it deterministic.
        #
        # Gated by SQ_HEX_LITERAL_GATE_ENABLED — default off until canaried
        # green. When on, this gate runs on every plan after the
        # empty-machine-plan check and before persistence. On reject the
        # planner self-heal loop fires (existing path) with the
        # rejection reason as feedback.
        if (
            ok_flag
            and not (no_diff or ask_user or blocked)
            and os.getenv("SQ_HEX_LITERAL_GATE_ENABLED", "false").lower()
                in {"1", "true", "yes"}
        ):
            try:
                from v2.gates import (  # noqa: PLC0415
                    extract_hex_from_token_files,
                    validate_plan_no_invented_hex,
                )
                # Build the allowed-set from edit project + any
                # role=reference projects (brand sources). Best-effort —
                # if reads fail, we pass empty allowed set so the gate
                # rejects ALL non-neutral hex literals (safer default).
                _allowed_token_files: list[str] = []
                _brand_pid_for_msg = ""
                try:
                    import base64  # noqa: PLC0415

                    import httpx  # noqa: PLC0415

                    from identity.github_token import get_github_token_for_repo  # noqa: PLC0415

                    async def _fetch(_repo: str, _path: str) -> str:
                        _t = get_github_token_for_repo(_repo) or ""
                        if not _t:
                            return ""
                        async with httpx.AsyncClient(timeout=10) as _c:
                            _r = await _c.get(
                                f"https://api.github.com/repos/{_repo}/contents/{_path}",
                                headers={"Authorization": f"Bearer {_t}",
                                         "Accept": "application/vnd.github+json"},
                            )
                            if _r.status_code == 200:
                                _b64 = _r.json().get("content", "")
                                return base64.b64decode(_b64).decode("utf-8", errors="replace")
                        return ""

                    _candidates = ["tailwind.config.js", "src/styles.scss",
                                   "src/styles/_variables.scss", "src/styles/variables.scss"]
                    # Edit project (always one project here in this code path).
                    _edit_repo = _project_repo_slug(project)
                    if _edit_repo:
                        for _path in _candidates:
                            _content = await _fetch(_edit_repo, _path)
                            if _content:
                                _allowed_token_files.append(_content)
                    # Brand-source / reference projects.
                    _spec = session.get("data", {}).get("spec", {}) if isinstance(session.get("data"), dict) else {}
                    _proj_routing = (_spec.get("projects") or {}) if isinstance(_spec, dict) else {}
                    _all_proj = _load_projects_json("projects") or {}
                    for _ref_pid, _ref_data in _proj_routing.items():
                        if (_ref_data or {}).get("role") != "reference":
                            continue
                        _ref_proj = _all_proj.get(_ref_pid) or {}
                        _ref_repo = _project_repo_slug(_ref_proj)
                        if not _ref_repo:
                            continue
                        for _path in _candidates:
                            _content = await _fetch(_ref_repo, _path)
                            if _content:
                                _allowed_token_files.append(_content)
                                if not _brand_pid_for_msg:
                                    _brand_pid_for_msg = _ref_pid
                except Exception as _gate_setup_err:
                    print(
                        f"[planner] hex gate setup failed (proceeding with empty allow-set): "
                        f"{_gate_setup_err}",
                        flush=True,
                    )

                _allowed_hex = extract_hex_from_token_files(*_allowed_token_files)

                # 2026-05-08 — also union with auto-injected planner
                # grounding's hex list. When the spec didn't route a
                # reference project but the planner's auto-inject
                # found one, the grounding holds the brand-source hex
                # values that the hex-gate's spec-based loop above
                # would have missed.
                if _planner_grounding and isinstance(_planner_grounding, dict):
                    _grd_hex = (_planner_grounding.get("tokens") or {}).get("color_hex_list") or []
                    if _grd_hex:
                        _seen = {h.lower() for h in _allowed_hex}
                        for h in _grd_hex:
                            if h and h.lower() not in _seen:
                                _allowed_hex.append(h)
                                _seen.add(h.lower())
                    if not _brand_pid_for_msg:
                        _brand_pid_for_msg = _planner_grounding.get("brand_source_pid") or ""
                    # Also expose the grounding's token file CONTENTS
                    # to the brand-source-verify gate (3.2). We don't
                    # have the raw file content here — the grounding
                    # only stashed extracted values. Synthesize a
                    # minimal token-file payload from the colors map
                    # so `extract_token_names_from_styles` works.
                    _grd_colors = (_planner_grounding.get("tokens") or {}).get("colors") or {}
                    if _grd_colors and not _allowed_token_files:
                        _synth = ":root {\n" + "\n".join(
                            f"  --{name}: {hex_};"
                            for name, hex_ in _grd_colors.items()
                        ) + "\n}\n"
                        _allowed_token_files.append(_synth)

                _hex_ok, _hex_reason = validate_plan_no_invented_hex(
                    plan_text,
                    allowed_hex_values=_allowed_hex,
                    edit_project_id=milestone.get("project_id", "") or "",
                    brand_source_project_id=_brand_pid_for_msg,
                )
                if not _hex_ok:
                    ok_flag = False
                    err_str = _hex_reason
                    print(
                        f"[planner] HEX GATE BLOCKED: milestone={milestone['id'][:12]} "
                        f"reason={_hex_reason[:200]}",
                        flush=True,
                    )
                    try:
                        from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                        log_gate_decision(
                            gate="phase_2_1_hex_literal", verdict="blocked",
                            reason_short=_hex_reason[:200],
                            session_id=session.get("id", "") or "",
                            milestone_id=milestone.get("id", "") or "",
                            tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                            project_id=milestone.get("project_id", "") or "",
                        )
                    except Exception:
                        pass

                # ── Phase 2.2: Tailwind-default-class gate ────────────
                if (
                    ok_flag
                    and os.getenv("SQ_TAILWIND_DEFAULT_GATE_ENABLED", "false").lower()
                        in {"1", "true", "yes"}
                ):
                    from v2.gates import validate_plan_no_tailwind_defaults  # noqa: PLC0415
                    _tw_ok, _tw_reason = validate_plan_no_tailwind_defaults(plan_text)
                    if not _tw_ok:
                        ok_flag = False
                        err_str = _tw_reason
                        print(
                            f"[planner] TAILWIND GATE BLOCKED: milestone={milestone['id'][:12]} "
                            f"reason={_tw_reason[:200]}",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate="phase_2_2_tw_default", verdict="blocked",
                                reason_short=_tw_reason[:200],
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass

                # ── Phase 2.3: Hardcoded UI string gate ───────────────
                if (
                    ok_flag
                    and os.getenv("SQ_I18N_STRING_GATE_ENABLED", "false").lower()
                        in {"1", "true", "yes"}
                ):
                    from v2.gates import validate_plan_no_hardcoded_ui_strings  # noqa: PLC0415
                    _i18n_ok, _i18n_reason = validate_plan_no_hardcoded_ui_strings(plan_text)
                    if not _i18n_ok:
                        ok_flag = False
                        err_str = _i18n_reason
                        print(
                            f"[planner] I18N GATE BLOCKED: milestone={milestone['id'][:12]} "
                            f"reason={_i18n_reason[:200]}",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate="phase_2_3_i18n", verdict="blocked",
                                reason_short=_i18n_reason[:200],
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass

                # ── Phase 2.4: Wrapper-component-removal gate ─────────
                if (
                    ok_flag
                    and os.getenv("SQ_WRAPPER_REMOVAL_GATE_ENABLED", "false").lower()
                        in {"1", "true", "yes"}
                ):
                    from v2.gates import validate_plan_no_wrapper_removal  # noqa: PLC0415
                    _wr_ok, _wr_reason = validate_plan_no_wrapper_removal(plan_text)
                    if not _wr_ok:
                        ok_flag = False
                        err_str = _wr_reason
                        print(
                            f"[planner] WRAPPER GATE BLOCKED: milestone={milestone['id'][:12]} "
                            f"reason={_wr_reason[:200]}",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate="phase_2_4_wrapper_removal", verdict="blocked",
                                reason_short=_wr_reason[:200],
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass

                # ── Phase 3.1: Plan prerequisite gate ─────────────────
                # Catches plans that emit tw-* classes / var(--token)
                # references without ensuring the prerequisite files
                # (tailwind.config, tokens.scss) are created or pre-
                # existing.
                if (
                    ok_flag
                    and os.getenv("SQ_PLAN_PREREQ_GATE_ENABLED", "false").lower()
                        in {"1", "true", "yes"}
                ):
                    from v2.gates import validate_plan_prerequisites  # noqa: PLC0415
                    # Best-effort: list the edit project's existing files
                    # so the gate knows what's already there.
                    _existing_files: set[str] = set()
                    try:
                        import httpx  # noqa: PLC0415

                        from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
                        _edit_repo_p3 = _project_repo_slug(project)
                        if _edit_repo_p3:
                            _t = get_github_token_for_repo(_edit_repo_p3) or ""
                            if _t:
                                async with httpx.AsyncClient(timeout=8) as _c:
                                    _r = await _c.get(
                                        f"https://api.github.com/repos/{_edit_repo_p3}/git/trees/HEAD?recursive=1",
                                        headers={
                                            "Authorization": f"Bearer {_t}",
                                            "Accept": "application/vnd.github+json",
                                        },
                                    )
                                    if _r.status_code == 200:
                                        for _node in (_r.json().get("tree") or []):
                                            if _node.get("type") == "blob":
                                                _existing_files.add(
                                                    (_node.get("path") or "").lower()
                                                )
                    except Exception as _list_err:
                        print(
                            f"[planner] prereq gate file-list failed (using empty set): "
                            f"{_list_err}",
                            flush=True,
                        )
                    _prereq_ok, _prereq_reason = validate_plan_prerequisites(
                        plan_text,
                        existing_files=_existing_files,
                        project_id=milestone.get("project_id", "") or "",
                    )
                    if not _prereq_ok:
                        ok_flag = False
                        err_str = _prereq_reason
                        print(
                            f"[planner] PREREQ GATE BLOCKED: milestone={milestone['id'][:12]} "
                            f"reason={_prereq_reason[:200]}",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate="phase_3_1_prereq", verdict="blocked",
                                reason_short=_prereq_reason[:200],
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass

                # ── Phase 3.2: Brand-source value match gate ──────────
                # When plan claims to extract from brand source, verify
                # cited values actually appear in that source.
                if (
                    ok_flag
                    and os.getenv("SQ_BRAND_SOURCE_VERIFY_GATE_ENABLED", "false").lower()
                        in {"1", "true", "yes"}
                    and _allowed_token_files  # already fetched in 2.1 setup
                ):
                    from v2.gates import (  # noqa: PLC0415
                        extract_token_names_from_styles,
                        validate_plan_token_values_match_source,
                    )
                    # _allowed_hex was already extracted from token files
                    # above (Phase 2.1). Re-use.
                    _source_token_names = extract_token_names_from_styles(*_allowed_token_files)
                    _bsv_ok, _bsv_reason = validate_plan_token_values_match_source(
                        plan_text,
                        brand_source_hex=_allowed_hex,
                        brand_source_token_names=_source_token_names,
                        brand_source_project_id=_brand_pid_for_msg,
                    )
                    if not _bsv_ok:
                        ok_flag = False
                        err_str = _bsv_reason
                        print(
                            f"[planner] BRAND-SOURCE-VERIFY BLOCKED: milestone={milestone['id'][:12]} "
                            f"reason={_bsv_reason[:200]}",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate="phase_3_2_brand_source_verify", verdict="blocked",
                                reason_short=_bsv_reason[:200],
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass
            except Exception as _gate_err:
                # Gate crash should NOT block the pipeline (fail-open
                # for robustness during canary). Log loud + continue.
                print(
                    f"[planner] gates crashed (continuing without): "
                    f"{type(_gate_err).__name__}: {_gate_err}",
                    flush=True,
                )

        # ═══════════════════════════════════════════════════════════════
        # Self-heal: silent retry when an AI-failure pattern blocks
        # the plan. Customer should NEVER see "plan_invented_hex_literal"
        # — that's the agent being wrong, not the customer being unclear.
        # When detectable, re-run the planner ONCE with corrective
        # context. If retry passes, customer sees only the final preview.
        # If retry still fails, original failure surfaces (no loop).
        #
        # Founder rule (2026-05-08): "the user should be able to send
        # feedback, but failure because of AI stupidity is not the user's
        # responsibility." Feedback prompts stay; AI-failure prompts go.
        # ═══════════════════════════════════════════════════════════════
        if (not ok_flag
            and err_str):
            # Pattern → corrective directive. Each entry is a known
            # AI-failure mode + the prompt addition that fixes it.
            _heal_directive = ""
            _heal_pattern = ""
            err_lower = err_str.lower()
            if "plan_invented_hex_literal" in err_lower:
                _heal_pattern = "plan_invented_hex_literal"
                # Inject the brand-source's actual hex values + repo so
                # the planner can cite them. _allowed_hex / _allowed_token_files
                # were extracted earlier in the gate setup (Phase 2.1).
                _hex_list = ", ".join(f"`{h}`" for h in (_allowed_hex or [])[:20]) or "(none extracted — read source files yourself)"
                _heal_directive = (
                    "## CRITICAL — invented-hex recovery pass\n"
                    "Your previous plan introduced hex literals that are "
                    "NOT in any cited token source. The customer's brand "
                    f"source is project `{_brand_pid_for_msg or 'unknown'}`.\n\n"
                    f"Allowed hex values from that source (use these "
                    f"verbatim or reference via var(--token-name)):\n"
                    f"{_hex_list}\n\n"
                    "Rules for THIS attempt:\n"
                    "  1. Replace EVERY hex literal in your plan with one "
                    "of the allowed values above OR a `var(--token-name)` "
                    "reference to a token defined in the brand source.\n"
                    "  2. Do NOT introduce new hex values. If you think "
                    "the brand needs a new color, output BLOCKED with the "
                    "explanation — do not invent.\n"
                    "  3. Cite the token-source file path for any hex "
                    "you use (one-line excerpt as evidence).\n"
                )
            elif "plan_invented_tailwind_default" in err_lower:
                _heal_pattern = "plan_invented_tailwind_default"
                _heal_directive = (
                    "## CRITICAL — Tailwind-default recovery pass\n"
                    "Your previous plan used Tailwind default-palette "
                    "utility classes (e.g. `tw-bg-orange-500`, "
                    "`tw-text-blue-600`). This project does NOT use the "
                    "Tailwind default palette — it uses brand tokens.\n\n"
                    "Rules for THIS attempt:\n"
                    "  1. Replace every default-palette class with a "
                    "brand-token class (e.g. `tw-bg-primary`, "
                    "`tw-text-ui-1`).\n"
                    "  2. If a brand class doesn't exist for the use "
                    "case, use a CSS custom property: "
                    "`style=\"background: var(--primary-color);\"`.\n"
                    "  3. Do NOT use color names (orange, blue, red) "
                    "from Tailwind's default palette anywhere in this "
                    "plan.\n"
                )
            elif "plan_missing_prerequisites" in err_lower:
                _heal_pattern = "plan_missing_prerequisites"
                _heal_directive = (
                    "## CRITICAL — missing-prerequisite recovery pass\n"
                    "Your previous plan emitted Tailwind utility classes "
                    "or `var(--token)` references but did NOT include "
                    "the prerequisite config / tokens file in "
                    "files_to_create. The classes / vars will silently "
                    "render as unstyled / unresolved.\n\n"
                    "Rules for THIS attempt:\n"
                    "  1. If you emit any `tw-*` class, ADD "
                    "`tailwind.config.js` to `files_to_create` with the "
                    "complete config (prefix, content paths, theme).\n"
                    "  2. If you emit any `var(--token)` reference, ADD "
                    "`src/styles/_tokens.scss` (or equivalent) to "
                    "`files_to_create` with the `:root { --... }` "
                    "declarations matching brand-source values.\n"
                )
            elif "plan_token_values_mismatch_source" in err_lower:
                _heal_pattern = "plan_token_values_mismatch_source"
                _hex_list = ", ".join(f"`{h}`" for h in (_allowed_hex or [])[:20]) or "(none)"
                _heal_directive = (
                    "## CRITICAL — token-value mismatch recovery pass\n"
                    f"Your previous plan claimed tokens were extracted "
                    f"from the brand source but the cited hex values "
                    f"don't appear in that source.\n\n"
                    f"Actual brand-source hex values: {_hex_list}\n\n"
                    "Rules for THIS attempt:\n"
                    "  1. Use ONLY the hex values listed above.\n"
                    "  2. Drop any hex literal not in that list.\n"
                    "  3. If a needed color isn't in the source, output "
                    "BLOCKED — do not fabricate.\n"
                )

            if _heal_directive:
                print(
                    f"[planner] SELF-HEAL triggered: pattern={_heal_pattern} "
                    f"milestone={milestone['id'][:12]}",
                    flush=True,
                )
                try:
                    _heal_context = planner_context + "\n\n" + _heal_directive
                    _heal_result = await _followup_planning_pass(_heal_context, "self_heal", False)
                    _heal_plan_text = _heal_result.analysis or ""
                    _heal_marker = _detect_planner_marker(_heal_plan_text)

                    # Re-run the same gate that originally fired against
                    # the new plan. If it passes, swap in the new plan.
                    _heal_passed_gate = False
                    if not _heal_marker["blocked"]:
                        try:
                            if _heal_pattern == "plan_invented_hex_literal":
                                from v2.gates import validate_plan_no_invented_hex  # noqa: PLC0415
                                _hp_ok, _hp_reason = validate_plan_no_invented_hex(
                                    _heal_plan_text,
                                    allowed_hex_values=_allowed_hex,
                                    edit_project_id=milestone.get("project_id", "") or "",
                                    brand_source_project_id=_brand_pid_for_msg,
                                )
                                _heal_passed_gate = _hp_ok
                                _heal_reason_after = _hp_reason
                            elif _heal_pattern == "plan_invented_tailwind_default":
                                from v2.gates import validate_plan_no_tailwind_defaults  # noqa: PLC0415
                                _hp_ok, _hp_reason = validate_plan_no_tailwind_defaults(_heal_plan_text)
                                _heal_passed_gate = _hp_ok
                                _heal_reason_after = _hp_reason
                            elif _heal_pattern == "plan_missing_prerequisites":
                                from v2.gates import validate_plan_prerequisites  # noqa: PLC0415
                                _hp_ok, _hp_reason = validate_plan_prerequisites(
                                    _heal_plan_text,
                                    existing_files=set(),
                                    project_id=milestone.get("project_id", "") or "",
                                )
                                _heal_passed_gate = _hp_ok
                                _heal_reason_after = _hp_reason
                            elif _heal_pattern == "plan_token_values_mismatch_source":
                                from v2.gates import (  # noqa: PLC0415
                                    extract_token_names_from_styles,
                                    validate_plan_token_values_match_source,
                                )
                                _src_names = extract_token_names_from_styles(*(_allowed_token_files or []))
                                _hp_ok, _hp_reason = validate_plan_token_values_match_source(
                                    _heal_plan_text,
                                    brand_source_hex=_allowed_hex,
                                    brand_source_token_names=_src_names,
                                    brand_source_project_id=_brand_pid_for_msg,
                                )
                                _heal_passed_gate = _hp_ok
                                _heal_reason_after = _hp_reason
                        except Exception as _hg_err:
                            print(
                                f"[planner] self-heal gate re-check crashed: "
                                f"{type(_hg_err).__name__}: {_hg_err}",
                                flush=True,
                            )
                            _heal_passed_gate = False

                    if _heal_passed_gate:
                        print(
                            f"[planner] SELF-HEAL succeeded: pattern={_heal_pattern} "
                            f"milestone={milestone['id'][:12]} — swapping in healed plan",
                            flush=True,
                        )
                        # Swap in the healed plan. Do NOT re-run the
                        # full gate stack — only the gate that fired
                        # was re-checked. Other gates may catch new
                        # issues, but we'd recurse; cap at one pass.
                        plan_text = _heal_plan_text
                        marker = _heal_marker
                        no_diff = marker["no_diff"]
                        no_diff_reason = marker["no_diff_reason"]
                        ask_user = marker["ask_user"]
                        ask_user_question = marker["ask_user_question"]
                        blocked = marker["blocked"]
                        blocked_reason = marker["blocked_reason"]
                        # Marker provenance: raw first-line marker.
                        _no_diff_authoritative = bool(marker["no_diff"])
                        if no_diff or ask_user or blocked:
                            changes_text = ""
                        else:
                            changes_text = _extract_changes_section(plan_text) or plan_text
                        ok_flag = True
                        err_str = ""
                        # Emit observability event so dashboards can
                        # track self-heal success rate.
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate=f"self_heal_{_heal_pattern}",
                                verdict="pass",
                                reason_short="self-heal succeeded after one retry",
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass
                    else:
                        print(
                            f"[planner] SELF-HEAL still blocked: pattern={_heal_pattern} "
                            f"milestone={milestone['id'][:12]} — surfacing original error",
                            flush=True,
                        )
                        try:
                            from v2.observability.gate_events import log_gate_decision  # noqa: PLC0415
                            log_gate_decision(
                                gate=f"self_heal_{_heal_pattern}",
                                verdict="blocked",
                                reason_short="self-heal failed; original error surfaced",
                                session_id=session.get("id", "") or "",
                                milestone_id=milestone.get("id", "") or "",
                                tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
                                project_id=milestone.get("project_id", "") or "",
                            )
                        except Exception:
                            pass
                except Exception as _heal_err:
                    print(
                        f"[planner] SELF-HEAL crashed (surfacing original): "
                        f"{type(_heal_err).__name__}: {_heal_err}",
                        flush=True,
                    )
        changes_text = "" if (no_diff or ask_user or blocked) else (
            _extract_changes_section(plan_text) or plan_text if plan_text else changes_text)
        _ms_plan(
            milestone_id=milestone["id"],
            ok=ok_flag,
            no_diff=no_diff,
            blocked=blocked,
            ask_user=ask_user,
            plan_chars=len(changes_text),
            error=err_str,
        )
        return {
            "milestone_id": milestone["id"],
            "todo_id": todo["id"],
            "project_id": milestone.get("project_id", ""),
            "project_name": pname,
            "ok": ok_flag,
            "plan_text": changes_text[:60000],
            "no_diff": no_diff,
            "no_diff_reason": no_diff_reason[:500], **_vs.plan_fields(no_diff),
            "ask_user": ask_user,
            "ask_user_question": ask_user_question[:_pp.QUESTION_MAX_CHARS],
            "blocked": blocked,
            "blocked_reason": blocked_reason[:_pp.QUESTION_MAX_CHARS],
            "error": err_str,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        # This is the ONLY catch that persists a BARE `{type}: {msg}` (the
        # external gather handlers prefix `plan_crashed:`), so when CloudWatch is
        # purged the milestone's own plan_error/last_error is the last record of
        # WHY planning crashed. A bare `AttributeError: 'NoneType' object has no
        # attribute 'get'` with NO location (spec_a92978d9) ate a customer
        # milestone's root cause permanently. Append the deepest-frame locator so
        # the next occurrence of this recurring crash class self-localizes.
        # Classification-safe + fail-open (see plan_crash_site docstring).
        from v2.agents.planning.plan_crash_site import crash_site_suffix  # noqa: PLC0415
        _site = crash_site_suffix(e)
        _ms_fail("PLAN_MILESTONE", error=f"{type(e).__name__}: {str(e)[:200]}{_site}", milestone_id=milestone["id"][:12])
        return {
            "milestone_id": milestone["id"],
            "todo_id": todo["id"],
            "project_id": milestone.get("project_id", ""),
            "project_name": pname,
            "ok": False,
            "plan_text": "",
            "no_diff": False,
            "no_diff_reason": "",
            "ask_user": False,
            "ask_user_question": "",
            "blocked": False,
            "blocked_reason": "",
            "error": f"{type(e).__name__}: {str(e)[:300]}{_site}",
        }
    finally:
        _cost_ctx.reset(_cost_token)


def _write_milestone_plan(
    milestone_id: str, plan_text: str, error: str,
    *,
    no_diff: bool = False, no_diff_reason: str = "",
    ask_user: bool = False, ask_user_question: str = "",
    blocked: bool = False, blocked_reason: str = "",
) -> None:
    """Persist a plan outcome. Distinct terminal shapes:
      - blocked=True OR error present → status=failed (hard terminal)
      - ask_user=True                 → status=planning, data.ask_user_question
                                        set; on_plans_approved filters it out
                                        of the picked set until user revises
      - no_diff=True                  → status=planning, data.no_diff=true;
                                        executor marks completed w/o PR
      - normal plan                   → status=planning, plan populated
    Keeping these distinct is required by CLAUDE.md Law #2 (State
    Integrity) + Law #6 (Fail Loud): "planner crashed", "needs user
    input", "truly no changes", and "real plan" are four different
    states and must not be conflated.
    """
    # blocked piggy-backs on the existing error-=>failed path — its
    # reason is stored both as plan_error (for generic consumers) and
    # as planner_blocked=true (so the batch formatter can render it
    # with 🚫 instead of ❌).
    new_status = "failed" if (error or blocked) else "planning"
    data_patch: dict = {}
    if error:
        data_patch["plan_error"] = error[:500]
        # 2026-06-08 (FAQ-spec incident) — also write to `last_error`
        # so the customer-facing summary, admin panel, and reconciler
        # can find the reason via the same key as analyzer/executor
        # failures. Pre-fix, planner failures only wrote `plan_error`
        # which only `_render_milestone_block` reads; everywhere else
        # saw `last_error=null` and showed generic "failed" text.
        data_patch["last_error"] = error[:500]
    if blocked:
        data_patch["planner_blocked"] = True
        if blocked_reason:
            data_patch["blocked_reason"] = blocked_reason[:_pp.QUESTION_MAX_CHARS]
            # Same reasoning — surface the blocked reason as a last_error
            # so generic consumers see it.
            data_patch["last_error"] = f"planner blocked: {blocked_reason}"[:500]
    if no_diff:
        data_patch["no_diff"] = True
        if no_diff_reason:
            data_patch["no_diff_reason"] = no_diff_reason[:500]
    if ask_user:
        data_patch["ask_user"] = True
        if ask_user_question:
            data_patch["ask_user_question"] = ask_user_question[:_pp.QUESTION_MAX_CHARS]
    if not (error or blocked):
        # A clean plan (or no_diff / ask_user) SUPERSEDES any prior plan failure
        # — clear the stale PLAN markers (2026-08-11 line audit). Otherwise a
        # later recovery re-plan (and the corrective-feedback injector in
        # _plan_milestone) resurrect a plan_error/blocked_reason that was
        # already resolved this attempt. Scoped to plan-specific keys (NOT the
        # shared last_error). JSONB `||` overwrites the keys.
        data_patch["plan_error"] = ""
        data_patch["planner_blocked"] = False
        data_patch["blocked_reason"] = ""
    # Capture pre-status so the audit log gets the real `from_state`.
    # One PK lookup before the UPDATE — cheap, scoped to the rare
    # plan-write path. Using SELECT-then-UPDATE rather than CTE so the
    # existing data merge stays untouched.
    _prev_status: str | None = None
    try:
        _prev = db.fetch_one(
            "SELECT status FROM milestones WHERE id = %s",
            (milestone_id,),
        )
        _prev_status = (_prev or {}).get("status")
    except Exception:
        _prev_status = None

    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE milestones SET "
            "plan = %s, "
            "status = %s, "
            "data = COALESCE(data, '{}'::jsonb) || %s::jsonb, "
            "updated_at = NOW() "
            "WHERE id = %s",
            (
                plan_text[:100000] if plan_text else "",
                new_status,
                json.dumps(data_patch),
                milestone_id,
            ),
        )

    # Audit the status change. Bypasses v2/spec.py because this writer
    # mutates `plan` (a 100kb column) which the generic update_milestone_status
    # signature doesn't expose. Direct call to transitions keeps audit
    # parity with the CRUD path.
    if _prev_status is not None and _prev_status != new_status:
        try:
            from v2.orchestration import transitions as _tr_local
            _tr_local.record_event(
                entity_type="milestone",
                entity_id=milestone_id,
                event_type="milestone.transition",
                actor="agent",
                payload={
                    "from_state": _prev_status,
                    "to_state": new_status,
                    "reason": "plan_written",
                    "blocked": bool(blocked),
                    "no_diff": bool(no_diff),
                    "ask_user": bool(ask_user),
                    "has_error": bool(error),
                },
            )
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────
# Entry 3 — plans approved → run executions in parallel
# ─────────────────────────────────────────────────────────────────────


async def on_plans_approved(
    *,
    session: dict,
    spec: dict,
    approved_indices: list[int],
    wa_send: Callable,
) -> None:
    """Fire-and-forget execution for every approved milestone."""
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    data = _session_data(session)
    planned_ids = list((data.get("ctx") or {}).get("planned_milestone_ids") or [])
    if not planned_ids:
        planned_ids = [m["id"] for m in list_milestones_for_spec(spec["id"])
                       if m.get("status") not in ("cancelled", "failed")]

    if approved_indices:
        picked = [planned_ids[i - 1] for i in approved_indices
                  if 1 <= i <= len(planned_ids)]
    else:
        picked = list(planned_ids)

    # Partition `picked` by plan outcome. Three groups get short-
    # circuited here instead of being spawned as parallel executor
    # tasks (wastes clone time, DB writes, and inflates the
    # "Executing N in parallel" count the user sees):
    #   - status=failed  → planner crashed, recoverable via Revise
    #   - ask_user=True  → planner needs clarification
    #   - no_diff=True   → planner already decided no code changes
    # Only plans with a real diff make it into the executor fan-out.
    _fresh = {m["id"]: m for m in list_milestones_for_spec(spec["id"])}

    def _get_data(mid: str) -> dict:
        row = _fresh.get(mid) or {}
        d = row.get("data") or {}
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except Exception:
                d = {}
        return d

    def _pending_input(mid: str) -> bool:
        return bool(_get_data(mid).get("ask_user"))

    def _is_no_diff(mid: str) -> bool:
        return bool(_get_data(mid).get("no_diff"))

    _failed_picked = [mid for mid in picked
                      if (_fresh.get(mid) or {}).get("status") == "failed"]
    _ask_picked = [mid for mid in picked
                   if mid not in _failed_picked and _pending_input(mid)]
    _no_diff_picked = [mid for mid in picked
                       if mid not in _failed_picked
                       and mid not in _ask_picked
                       and _is_no_diff(mid)]
    picked = [mid for mid in picked
              if mid not in _failed_picked
              and mid not in _ask_picked
              and mid not in _no_diff_picked]

    # Resolve the no_diff batch inline: mark each as completed (valid
    # outcome — planner emitted NO_CHANGES_NEEDED) and emit ONE rollup
    # message naming every project. Much cheaper than spawning a task
    # per milestone just to hit the early-exit branch inside
    # _execute_milestone, and the single message reads better than
    # N separate "no changes needed" lines interleaved with real
    # executor progress.
    _no_diff_results: list[dict] = []
    _no_diff_summaries: list[str] = []
    all_projects_cache = _load_projects_json("projects") or {}
    for mid in _no_diff_picked:
        row = _fresh.get(mid) or {}
        pid = row.get("project_id", "") or ""
        project = all_projects_cache.get(pid) or {}
        pname = project.get("name", pid)
        d = _get_data(mid)
        reason = (d.get("no_diff_reason") or "").strip()

        update_milestone_status(mid, status="complete")
        _no_diff_summaries.append(
            f"{pname}" + (f" — {reason}" if reason else "")
        )
        _no_diff_results.append({
            "ok": True,
            "milestone_id": mid,
            "project_name": pname,
            "pr_url": "",
            "branch": "",
            "no_changes": True,
            "error": "",
        })

    # Mark non-picked as cancelled (but leave already-failed,
    # awaiting-input, and no_diff alone — they each preserve their
    # real state for the rollup + a future revise).
    _preserved = set(_failed_picked) | set(_ask_picked) | set(_no_diff_picked)
    for mid in planned_ids:
        if mid in picked or mid in _preserved:
            continue
        update_milestone_status(mid, status="cancelled", error="not in approved plans scope")

    if _failed_picked:
        # Pull the actual failure reasons so the customer knows WHY
        # each plan was rejected and HOW to make it work — re-sending
        # the same prompt verbatim doesn't help when the analyzer
        # already refused or produced an empty diff. The reason lives
        # at milestone.data.plan_error (or blocked_reason for the
        # gate-blocked variant). Show up to 3 lines; cap longer reasons.
        _todo_list = list_todos_for_spec(spec["id"]) if spec.get("id") else []
        _todo_pos: dict[str, int] = {
            t.get("id"): i + 1 for i, t in enumerate(_todo_list)
        }
        _bullets: list[str] = []
        for _mid in _failed_picked[:3]:
            try:
                _md = get_milestone(_mid) or {}
                _data = _md.get("data") or {}
                if isinstance(_data, str):
                    try:
                        import json as _j
                        _data = _j.loads(_data)
                    except Exception:
                        _data = {}
                # Failure reasons land in three different keys depending
                # on which path marked the milestone failed:
                #   plan_error      — _write_milestone_plan(error=...)
                #   blocked_reason  — _write_milestone_plan(blocked=True)
                #   last_error      — update_milestone_status(error=...)
                # All three are real reasons; missing any of them means
                # the customer sees a useless "no specific reason recorded"
                # for failures that DID record a reason elsewhere.
                _why = (_data.get("plan_error")
                        or _data.get("blocked_reason")
                        or _data.get("last_error")
                        or "no specific reason recorded")
                _why = (_why or "")[:160].rstrip(".")
                _t_id = _md.get("todo_id") or ""
                _pos = _todo_pos.get(_t_id, 0)
                _label = f"Todo {_pos}" if _pos else "Todo"
                _bullets.append(f"• *{_label}:* {_why}")
            except Exception:
                continue
        _more = ""
        if len(_failed_picked) > 3:
            _more = f"\n• …and {len(_failed_picked) - 3} more"

        await _safe_wa_send(
            wa_send, phone,
            (
                f"⚠️ Skipping {len(_failed_picked)} todo(s) — "
                f"the planner couldn't produce a clean change.\n"
                f"{chr(10).join(_bullets)}{_more}\n\n"
                f"To re-run any of these, send a more specific version "
                f"of the request — e.g. name the exact component or "
                f"the exact behavior you want changed. Repeating the "
                f"same prompt verbatim will hit the same problem."
            ),
            channel, chat_id,
        )
    if _ask_picked:
        await _safe_wa_send(
            wa_send, phone,
            f"❓ Skipping {len(_ask_picked)} plan(s) awaiting your answer. "
            f"Use `📝 Revise <n> <your answer>` on those numbers to "
            f"answer the planner's question.",
            channel, chat_id,
        )
    if _no_diff_picked:
        _bullet_list = "\n".join(f"• {s}" for s in _no_diff_summaries)
        await _safe_wa_send(
            wa_send, phone,
            (
                f"ℹ️ {len(_no_diff_picked)} project(s) need no changes "
                f"— skipping execution:\n{_bullet_list}"
            ),
            channel, chat_id,
        )

    if not picked:
        # Nothing left to execute. If everything resolved as no_diff
        # (valid success) emit a final rollup and mark the spec done;
        # otherwise bounce back to pending-approval.
        if _no_diff_results and not _failed_picked and not _ask_picked:
            session_manager.update(sid, state=STATE_COMPLETED)
            update_spec(spec["id"], state="completed")
            try:
                msg = _format_final_summary(_no_diff_results)
                await _safe_wa_send(wa_send, phone, msg, channel, chat_id)
            except Exception as e:
                print(f"[spec_pipeline] no-diff-only rollup send failed: {e}", flush=True)
            try:
                from ops_notify import notify_spec_finished
                await notify_spec_finished(spec["id"], _no_diff_results)
            except Exception as _ops_err:
                print(f"[spec_pipeline] ops notify (no-diff rollup) failed: {_ops_err}", flush=True)
        else:
            await _safe_wa_send(
                wa_send, phone,
                "No plans approved. Send a fresh intent when ready.",
                channel, chat_id,
            )
            session_manager.update(sid, state="spec_pending_approval")
        return

    session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)
    update_spec(spec["id"], state="executing")
    __import__("v2.owner_minimal", fromlist=["_"]).clear_finished(spec["id"])  # a re-run's steps reach the chat
    _set_session_ctx(sid, {
        "pipeline_stage": "executing",
        "executing_milestone_ids": picked,
        # Carry the no_diff successes forward so the final rollup
        # reports them alongside the executed milestones.
        "no_diff_results": _no_diff_results,
    })

    print(f"[pipeline] ▶ EXECUTION started — {len(picked)} milestone(s) | session={sid[:12]}", flush=True)
    await _safe_wa_send(
        wa_send, phone,
        f"🚀 Executing {len(picked)} milestone(s) in parallel. "
        f"Each will build locally, then push a PR. You'll see a "
        f"summary per milestone as they finish.",
        channel, chat_id,
    )

    # Spawn one background task per milestone. When ALL reach a
    # terminal state, emit the final rollup (including the no_diff
    # successes resolved above).
    asyncio.create_task(_execute_and_rollup(
        session=session, spec=spec, milestone_ids=picked, wa_send=wa_send,
        extra_results=_no_diff_results,
    ))


async def _retry_incomplete_before_finalize(
    *, session: dict, spec: "dict | None" = None, wa_send: Callable,
) -> int:
    """Finalize completeness gate (2026-06-23).

    Before a spec is declared terminal, re-run any todo left incomplete
    MID-DAG. Recovery only re-checks the LAST/current todo, so a todo that
    stalled in 'planning' or went 'failed' while the head advanced past it
    (e.g. spec_c730f137a idx 1 + idx 2) is never re-examined — the feature
    then ships missing that work. This sweep, at the finalize boundary,
    re-dispatches the lowest-idx incomplete todo (ONE per pass; the
    session kickoff_lock serializes the rest) until every todo is terminal
    or each has exhausted SQ_MAX_ATTEMPTS_PER_TODO.

    Returns the count re-dispatched this pass; the caller DEFERS the
    terminal rollup when >0 (the re-dispatched todo's own rollup re-enters
    this gate). , default ON since
    2026-11-09 (owner, flagship2); env > flag-store row > default, so a
    row value 'off' is the no-restart rollback. NOTE: only the legacy rollup
    paths (_execute_and_rollup / _async_check_serial_rollup) call this; the
    per-todo v2 DAG finalize does not.
    """
    import os as _os

    if not session:
        return 0
    sid = session.get("id") or ""
    if not sid:
        return 0
    try:
        _max_attempts = int(_os.getenv("SQ_MAX_ATTEMPTS_PER_TODO", "3") or 3)
    except (TypeError, ValueError):
        _max_attempts = 3

    if spec is None:
        try:
            from v2.spec import get_spec as _get_spec  # noqa: PLC0415
            _spec_id = (session.get("data") or {}).get("spec_id")
            spec = _get_spec(_spec_id) if _spec_id else None
        except Exception:
            spec = None
    if not spec:
        return 0

    # All milestones for this session + their todo order_idx.
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT t.order_idx, m.status
                FROM milestones m JOIN todos t ON t.id = m.todo_id
                WHERE m.session_id = %s
                ORDER BY t.order_idx
                """,
                (sid,),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        print(f"[finalize-sweep] query failed for {sid[:12]}: {e}", flush=True)
        return 0

    _TERMINAL_OK = {"complete", "skipped", "cancelled"}
    incomplete: list[tuple[int, str]] = []
    for r in rows:
        if isinstance(r, dict):
            idx, st = r.get("order_idx"), (r.get("status") or "")
        else:
            idx, st = r[0], (r[1] or "")
        if idx is None:
            continue
        if str(st).lower() not in _TERMINAL_OK:
            incomplete.append((int(idx), str(st).lower()))
    if not incomplete:
        return 0

    # Per-idx retry budget, persisted in session.data (deep-merged update).
    try:
        import db as _db2  # noqa: PLC0415
        _fresh = _db2.get_v2_session_by_id(sid) or session
    except Exception:
        _fresh = session
    _data = _fresh.get("data") or {}
    if isinstance(_data, str):
        try:
            _data = json.loads(_data)
        except Exception:
            _data = {}
    retries = dict((_data.get("finalize_sweep_retries") or {}))

    for idx, status in incomplete:
        key = str(idx)
        if int(retries.get(key, 0) or 0) >= _max_attempts:
            continue
        retries[key] = int(retries.get(key, 0) or 0) + 1
        try:
            session_manager.update(sid, data={"finalize_sweep_retries": retries})
        except Exception:
            pass
        print(
            f"[finalize-sweep] {sid[:12]} re-dispatching incomplete todo "
            f"idx={idx} (status={status!r}, attempt {retries[key]}/{_max_attempts})",
            flush=True,
        )
        try:
            from v2.orchestration.spec_pipeline_v2 import _kickoff_todo_v2  # noqa: PLC0415
            await _kickoff_todo_v2(
                session=_fresh or session, spec=spec, idx=idx,
                feedback=(
                    "finalize completeness sweep — this todo was left "
                    "incomplete while the build advanced past it; re-run it "
                    "so the spec ships whole."
                ),
                wa_send=wa_send,
            )
            return 1
        except Exception as e:
            print(f"[finalize-sweep] kickoff idx={idx} failed for {sid[:12]}: {e}", flush=True)
            return 0

    print(
        f"[finalize-sweep] {sid[:12]} — {len(incomplete)} todo(s) still "
        f"incomplete but all over retry budget; finalizing as partial.",
        flush=True,
    )
    return 0


async def _execute_and_rollup(
    *,
    session: dict, spec: dict, milestone_ids: list[str], wa_send: Callable,
    extra_results: list[dict] | None = None,
) -> None:
    """Parallel-execute every milestone; emit per-milestone completion
    as each one finishes, then a rollup when all are terminal.

    Use return_exceptions=True so one milestone crashing doesn't take
    every sibling down with it. Each _execute_milestone is already
    wrapped in its own try/except/finally, but gather's default
    return_exceptions=False cancels siblings on the first raise —
    which stranded both milestones of session 3bd295bc on 2026-04-21.

    extra_results: already-resolved milestone outcomes that bypassed
    the executor (e.g. no_diff milestones short-circuited in
    on_plans_approved). Merged into the final rollup so the user
    sees a complete picture; they don't re-hit the executor.

    Fan-out (updated 2026-04-22): milestones are grouped by
    `project_id`. Each project group becomes one task:
      - Group size 1 → `_execute_milestone` (legacy single-milestone path)
      - Group size N>1 → `_execute_project_group` (one PR covering N
        coordinated changes on the same repo)
    Groups run in parallel across different projects. Within a group
    everything happens in a single executor call on a single branch
    to avoid the N-clones-and-N-conflicting-PRs failure mode from the
    prior fully-parallel fan-out."""
    # Resolve each milestone's project_id. Missing milestone rows get a
    # placeholder group so they still produce a failure result — we
    # never silently drop an approved milestone.
    milestone_to_project: dict[str, str] = {}
    for mid in milestone_ids:
        try:
            ms = get_milestone(mid)
        except Exception:
            ms = None
        milestone_to_project[mid] = (ms or {}).get("project_id", "") or "__missing__"

    groups: dict[str, list[str]] = {}
    group_order: list[str] = []  # preserve first-seen order
    for mid in milestone_ids:
        pid = milestone_to_project[mid]
        if pid not in groups:
            groups[pid] = []
            group_order.append(pid)
        groups[pid].append(mid)

    print(
        f"[spec_pipeline] grouping {len(milestone_ids)} milestones into "
        f"{len(groups)} project group(s): "
        f"{ {pid[:16]: len(ms_list) for pid, ms_list in groups.items()} }",
        flush=True,
    )

    # `# joint-verify TODO`
    #
    # When `len(groups) > 1`, the task legitimately spans multiple
    # projects (e.g. V1 backend + Studyportal frontend). Today each
    # group gets its own solo Coolify preview + Playwright verify via
    # claude_runner (phase 7.5). A joint preview that deploys BOTH
    # branches as one docker-compose app and runs Playwright against
    # the paired stack would catch bugs that only appear at the cross-
    # repo boundary (e.g. frontend calls endpoint whose shape changed
    # in the backend branch). The scaffolding for it lives in
    # `preview_phases.verify_feature_joint()` + `project_pair_config`.
    # Wiring end-to-end needs:
    #   (a) decoupling push from PR-create in claude_runner
    #   (b) a post-execute "joint verify" stage here that receives the
    #       pushed branch+repo from every group
    #   (c) atomic PR-creation across all groups (all-or-none) once
    #       joint verify passes
    # Deferred: cross-repo solo-verify covers most failure modes, and
    # (a)+(c) require a larger refactor. Track with this grep marker.

    # Coalesce cap — how many milestones may share ONE combined
    # executor task + ONE PR. Original cap was 3 after the 2026-04-22
    # PR #30 starvation (5-milestone coalesce, 16 rounds, 1 file
    # edited, Bedrock rate-limit). Raised to 6 on 2026-05-09 — the
    # mitigations shipped since then (preflight self-heal, builder/
    # CodeBuild parity, preview-repair loop, screenshot-into-loop,
    # Bedrock-503 fallback chain) absorb most of the failure mode that
    # forced the 3-cap. Founder rule (feedback_project_group_execution.md)
    # is "ONE PR per project"; cap=6 covers ~95% of real UI-rebuild
    # workloads (atoms→composites→detail→list→QA = 4-7 milestones).
    # Watch for the 16-rounds-1-file pattern in production — if it
    # returns, drop back to 4 or move to a per-tenant override.
    # Env-tunable as coalesce-max.
    import os as _os
    try:
        _coalesce_max = 6
    except ValueError:
        _coalesce_max = 6
    if _coalesce_max < 1:
        _coalesce_max = 1

    # Spawn one asyncio task per group. Groups of 1 use the legacy
    # single-milestone path. Groups of 2..N use coalesce. Groups
    # larger than _coalesce_max are CHUNKED into sub-groups of
    # _coalesce_max milestones each — each chunk becomes its own PR.
    # E.g. 5 milestones on one project with cap=3 → 2 chunks
    # [3, 2] → 2 PRs.  This loses the "one PR per project" property
    # for very large groups, but guarantees each chunk is small
    # enough to actually finish. A 5-PR-fan-out of 5 single-milestone
    # PRs (the pre-coalesce behavior) is worse: 5 clones, 5 conflicts.
    # A 2-PR fan-out of [3,2] chunks is a livable middle ground
    # until per-milestone commits land (see `# partial-progress TODO`).
    def _chunks(lst: list[str], n: int) -> list[list[str]]:
        return [lst[i:i+n] for i in range(0, len(lst), n)]

    # Concurrency cap (added 2026-04-27): limit how many execution
    # groups run in parallel. The 7-todo Example rebuild on
    # t3.large (8 GB RAM) OOM'd one instance because all 3 chunks
    # ran simultaneously alongside parallel analyses+plans (each
    # holding ~200K-token Sonnet contexts in memory). Cap = 2 by
    # default keeps the host comfortable; oversized runs queue up
    # at the semaphore. Tunable via SQ_MAX_CONCURRENT_GROUPS.
    _max_concurrent_groups = int(_os.getenv("SQ_MAX_CONCURRENT_GROUPS", "2"))
    if _max_concurrent_groups < 1:
        _max_concurrent_groups = 1
    # Bug #64: cap the upper bound. An operator setting 1000 would let
    # 1000 concurrent execution chunks OOM the box. 8 is a reasonable
    # safety ceiling above any legitimate setting.
    if _max_concurrent_groups > 8:
        print(
            f"[spec_pipeline] SQ_MAX_CONCURRENT_GROUPS={_max_concurrent_groups} "
            f"clamped to 8 (safety ceiling)",
            flush=True,
        )
        _max_concurrent_groups = 8
    _exec_sem = asyncio.Semaphore(_max_concurrent_groups)

    # Serial execution per project: todo 1 → push branch (no PR) →
    # todo 2 branches from todo 1's branch (no PR) → ... → last todo
    # creates the single final PR. No merge conflicts because each todo
    # builds on the previous todo's committed work.
    # Cross-project groups still run in parallel (different repos, no conflict).
    async def _run_serial(pid_: str, mids: list[str]) -> list[dict]:
        """Serial per-project path with concurrency gate."""
        async with _exec_sem:
            return await _execute_project_serial(
                session=session, project_id=pid_,
                milestone_ids=mids, wa_send=wa_send,
            )

    tasks: list[asyncio.Future] = []
    task_group_pids: list[str] = []  # parallel to tasks
    task_group_mids: list[list[str]] = []  # which milestone_ids each task owns
    for pid in group_order:
        ms_list = groups[pid]
        if len(ms_list) > 1:
            print(
                f"[spec_pipeline] project {pid[:16]} has {len(ms_list)} milestones "
                f"— executing serially (todo→branch→todo→branch→...→PR)",
                flush=True,
            )
        tasks.append(asyncio.create_task(_run_serial(pid, ms_list)))
        task_group_pids.append(pid)
        task_group_mids.append(ms_list)

    raw = await asyncio.gather(*tasks, return_exceptions=True)

    # Normalize: each task returns list[dict] (one entry per milestone
    # it owned — could be a chunk, not the full project group).
    # Exceptions get mapped to failure dicts for every milestone that
    # task was responsible for, using task_group_mids (which tracks
    # exactly the mids each task owned, including chunks).
    results: list[dict] = list(extra_results or [])
    for pid, owned_mids, r in zip(task_group_pids, task_group_mids, raw):
        if isinstance(r, BaseException):
            err = f"{type(r).__name__}: {str(r)[:300]}"
            print(
                f"[spec_pipeline] project group {pid[:16]} raised: {err}",
                flush=True,
            )
            for mid in owned_mids:
                try:
                    update_milestone_status(mid, status="failed", error=err)
                except Exception as _upd_err:
                    print(
                        f"[spec_pipeline] failed to mark {mid[:16]} failed: "
                        f"{_upd_err}",
                        flush=True,
                    )
                results.append({
                    "ok": False, "milestone_id": mid,
                    "project_name": "?", "error": err,
                })
        elif isinstance(r, list):
            results.extend(r)
        else:
            # Shouldn't happen — defensive.
            print(
                f"[spec_pipeline] project group {pid[:16]} returned "
                f"unexpected shape {type(r).__name__}",
                flush=True,
            )

    # Final rollup.
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    sid = session["id"]

    _exec_ok = sum(1 for r in results if r.get("ok"))
    _exec_fail = len(results) - _exec_ok
    print(f"[pipeline] ✅ EXECUTION done — {_exec_ok} ok / {_exec_fail} failed | session={sid[:12]}", flush=True)
    for r in results:
        _estatus = "✅" if r.get("ok") else "❌"
        _pr = r.get("pr_url", "") or ""
        _einfo = _pr if _pr else (r.get("error") or "")[:80]
        print(f"[pipeline]   {_estatus} milestone={r.get('milestone_id','?')[:12]} project={r.get('project_name','?')} — {_einfo}", flush=True)

    # Serial-chain parking guard. _execute_project_serial returns []
    # immediately after running todo 1 and parking the session in
    # STATE_AWAITING_PREVIEW_APPROVAL. If we emit the final summary
    # now, the customer sees "Task complete — 0 PR(s) opened" right
    # AFTER the "Reply ok to continue to todo 2" prompt — and the
    # spec gets marked terminal so their `ok` reply can't resume the
    # chain. The proper rollup fires from _async_check_serial_rollup
    # when the user approves and the last todo lands. Bail here.
    try:
        from db import get_v2_session_by_id as _get_fresh_park
        _fresh_park = _get_fresh_park(sid) or {}
        _data_park = _fresh_park.get("data") or {}
        if isinstance(_data_park, str):
            try:
                _data_park = json.loads(_data_park)
            except Exception:
                _data_park = {}
        _state_park = _fresh_park.get("state") or ""
        _chain_park = _data_park.get("serial_chain") or {}
        _any_parked = False
        for _pid_park, _chain_entry in _chain_park.items():
            _exec_ids = set(_chain_entry.get("executable_ids") or [])
            _done_ids = {r.get("milestone_id")
                         for r in (_chain_entry.get("completed_results") or [])}
            if _exec_ids - _done_ids:
                _any_parked = True
                break
        if _state_park == STATE_AWAITING_PREVIEW_APPROVAL or _any_parked:
            print(
                f"[pipeline] serial chain parked for {sid[:12]} — "
                f"deferring final rollup to _async_check_serial_rollup",
                flush=True,
            )
            return
    except Exception as _park_err:
        print(
            f"[pipeline] parking-guard read failed for {sid[:12]}: "
            f"{_park_err} — proceeding with eager rollup",
            flush=True,
        )

    # ── Finalize completeness sweep (2026-06-23) — re-run any todo left
    # incomplete MID-DAG before we summarize (recovery only re-checks the
    # LAST todo). Env-gated OFF; on
    # re-dispatch, defer — that todo's own rollup re-enters here.
    try:
        _swept = await _retry_incomplete_before_finalize(
            session=session, spec=spec, wa_send=wa_send,
        )
        if _swept:
            print(
                f"[spec_pipeline] finalize deferred for {sid[:12]} — "
                f"re-dispatched {_swept} incomplete todo(s)",
                flush=True,
            )
            return
    except Exception as _sweep_err:
        print(f"[spec_pipeline] finalize sweep skipped for {sid[:12]}: {_sweep_err}", flush=True)

    try:
        msg = _format_final_summary(results)
        # Z1 (flag `coverage_honesty`, OFF): honest ✅/⚠️ per criterion (spec_cd3272).
        from v2.orchestration.coverage_honesty import append_customer_block as _cov_block
        msg = _cov_block(msg, session, spec)
        # External-followups honesty: tell the customer about required-but-
        # external steps (infra/CDN/env/migration) instead of burying them.
        from v2.orchestration.followups_honesty import append_customer_block as _fu_block
        msg = _fu_block(msg, session, spec)
        await wa_send(phone, msg, channel, chat_id)
    except Exception as e:
        # Bug #66: pre-fix this just printed and the user saw no summary —
        # send a minimal fallback so the user knows execution finished.
        print(f"[spec_pipeline] final summary send failed: {e}", flush=True)
        try:
            _ok = sum(1 for r in results if r.get("ok"))
            _total = len(results)
            await wa_send(
                phone,
                f"Execution finished — {_ok}/{_total} milestone(s) succeeded. "
                f"(summary formatter error: {type(e).__name__})",
                channel, chat_id,
            )
        except Exception:
            pass

    # Founder ops notification — best-effort, never blocks customer flow.
    try:
        from ops_notify import notify_spec_finished
        await notify_spec_finished(spec["id"], results)
    except Exception as _ops_err:
        print(f"[spec_pipeline] ops notify (parallel rollup) failed: {_ops_err}", flush=True)

    # Transition session + spec to terminal. Guard with try/except —
    # we MUST leave state=spec_executing_parallel no matter what.
    #
    # Bug #9: pre-fix, two _execute_and_rollup tasks racing for the same
    # session (recovery-spawned + live worker) would both write terminal
    # state, potentially flipping completed→partial_success after the
    # first summary already went out. Now we guard with an idempotency
    # flag stored in session.data.rollup_done; the deep-merge update
    # in db.py preserves it across other concurrent writes.
    try:
        # no_changes is a valid success outcome (planner decided this
        # milestone's project didn't need edits). Only count true
        # failures for the partial_success flag.
        # Bug #65: pre-fix the contract was "ok=False AND no_changes=False
        # = failure", which is brittle — a future result that returns
        # "ok": False, "no_changes": True would silently count as success.
        # Treat results explicitly: failure = ok is False AND no_changes
        # is not truthy. Document the contract.
        any_failure = any(
            (r.get("ok") is False) and (not r.get("no_changes"))
            for r in results
        )
        # Compare-and-set: read fresh row, bail if already rolled up.
        from db import get_v2_session_by_id as _get_session_fresh
        _fresh = _get_session_fresh(sid) or {}
        _data = _fresh.get("data") or {}
        if isinstance(_data, str):
            try:
                import json as _j_idem
                _data = _j_idem.loads(_data)
            except Exception:
                _data = {}
        if isinstance(_data, dict) and _data.get("rollup_done"):
            print(
                f"[spec_pipeline] rollup already done for {sid[:8]} — "
                f"skipping terminal-state write (idempotent)",
                flush=True,
            )
        else:
            session_manager.update(
                sid,
                state=STATE_COMPLETED if not any_failure else "partial_success",
                data={"rollup_done": True, "rolled_up_at": time.time()},
            )
            update_spec(
                spec["id"],
                state="completed" if not any_failure else "partial_success",
            )
    except Exception as e:
        print(
            f"[spec_pipeline] terminal state write failed for {sid[:8]}: {e}",
            flush=True,
        )


async def _execute_milestone(
    *,
    session: dict, milestone_id: str, wa_send: Callable,
) -> dict:
    """Run build + PR for one milestone. Emits per-milestone summary
    on finish. Returns a result dict for the rollup.

    Contract: this function MUST leave milestone.status != 'executing'
    on every exit path. If run_claude_code hangs or crashes without
    returning, we still need to land the row in a terminal status so
    the user isn't stuck staring at an 'executing' milestone forever
    (2026-04-21 session 3bd295bc). Wraps the whole body in try/finally
    with a `final_status_written` flag; if nothing in the try-block
    updated the status to a terminal value, finally forces 'failed'.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    # ── Pause gate (graph state machine, 2026-05-01) ────────────────
    # If the user paused this session via `pause` command, hold the
    # next milestone here until they resume. We don't actively poll —
    # we return a "paused" sentinel so the caller knows execution
    # didn't run, and the recovery sweep will requeue when paused_at
    # is cleared.
    try:
        from . import graph_ops as _go
        if _go.is_paused(sid):
            print(f"[pipeline] milestone {milestone_id[:12]} held — session paused", flush=True)
            return {"ok": False, "milestone_id": milestone_id,
                    "paused": True, "error": "session paused"}
    except Exception:
        pass

    ms = get_milestone(milestone_id)
    if not ms:
        return {"ok": False, "milestone_id": milestone_id, "error": "milestone vanished"}

    pid = ms.get("project_id", "")
    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(pid) or {}
    pname = project.get("name", pid)

    # ── Skip-gate (graph state machine, 2026-05-01) ─────────────────
    # If user skipped this todo, the milestone for it should also be
    # skipped. Mark it terminal with status='skipped' (we don't have
    # a direct todo→milestone link in skip(), but execution checks
    # the parent todo's status). This keeps existing siblings running.
    try:
        todo_id_for_ms = ms.get("todo_id") or ""
        if todo_id_for_ms:
            todo_row = db.fetch_one(
                "SELECT state FROM todos WHERE id = %s", (todo_id_for_ms,),
            )
            if todo_row and todo_row.get("state") == "skipped":
                update_milestone_status(milestone_id, status="skipped")
                print(f"[pipeline] milestone {milestone_id[:12]} skipped — todo skipped", flush=True)
                return {"ok": True, "milestone_id": milestone_id,
                        "skipped": True, "project_name": pname,
                        "pr_url": "", "branch": ""}
    except Exception:
        pass

    update_milestone_status(milestone_id, status="executing")
    # Pillar A claim (see spec_pipeline.py:3682 for the full comment).
    try:
        from v2.heartbeat import claim_milestone as _claim_ms
        _claim_ms(milestone_id)
    except Exception as _claim_err:
        print(f"[pipeline] heartbeat.claim_milestone({milestone_id[:12]}) failed: {_claim_err}", flush=True)
    terminal_written = False

    try:
        # Task payload for the executor: milestone's original_text (= todo
        # description at milestone-create time) + persisted plan.
        todo_analysis = _read_todo_analysis(ms.get("todo_id", "") or "")
        plan_text = (ms.get("plan") or "").strip()
        ms_data = ms.get("data") or {}
        if isinstance(ms_data, str):
            try:
                ms_data = json.loads(ms_data)
            except Exception:
                ms_data = {}
        no_diff_flag = bool(ms_data.get("no_diff"))
        no_diff_reason = (ms_data.get("no_diff_reason") or "").strip()

        if no_diff_flag:
            # Planner explicitly emitted NO_CHANGES_NEEDED — valid
            # outcome for cross-project todos (e.g. "fix 403" may need
            # backend changes but no frontend changes).
            update_milestone_status(milestone_id, status="complete")
            terminal_written = True
            suffix = f" — {no_diff_reason}" if no_diff_reason else ""
            await _safe_wa_send(
                wa_send, phone,
                f"ℹ️ *{pname}* — no changes needed for this milestone{suffix}.",
                channel, chat_id,
            )
            return {
                "ok": True,
                "milestone_id": milestone_id,
                "project_name": pname,
                "pr_url": "",
                "branch": "",
                "no_changes": True,
                "error": "",
            }

        if not plan_text:
            # Empty plan with no no_diff flag means a failed-plan
            # milestone slipped past on_plans_approved's filter.
            # Fail loud — do NOT mask as "no changes needed".
            err = "plan is empty and no NO_CHANGES_NEEDED marker — planner likely failed earlier"
            _failed_row = update_milestone_status(milestone_id, status="failed", error=err)
            terminal_written = True
            _r = ((_failed_row or {}).get("ref_code") or "")
            _rt = f"  _{_r}_" if _r else ""
            await _safe_wa_send(
                wa_send, phone,
                f"❌ *{pname}*{_rt} — cannot execute: milestone has no plan.",
                channel, chat_id,
            )
            return {
                "ok": False,
                "milestone_id": milestone_id,
                "project_name": pname,
                "pr_url": "",
                "branch": "",
                "no_changes": False,
                "error": err,
            }

        # Read the acceptance check from the parent todo (populated
        # by _write_todo_analysis). Executor uses this as the
        # definition-of-done, not just "build passes".
        acceptance_check = _read_todo_acceptance_check(
            ms.get("todo_id", "") or ""
        )

        # Plan-completion checklist: extract every file path the
        # planner listed in its Changes: block. The runner will
        # refuse to push if any of these has zero diff — see
        # claude_runner._diff_plan_vs_actual. Empty list means the
        # plan used prose-style file mentions; in that case the gate
        # no-ops (back-compat for older plans).
        expected_files = _extract_plan_file_paths(plan_text)

        # 2026-06-09 (audit fix #4) — cut redundant analysis injection.
        # The plan IS derived from the analysis. Injecting both passes
        # ~60K tokens of redundant context per execution call. The plan
        # contains the file paths, the executor_brief contains exact
        # current+new code, and the acceptance check is preserved as
        # its own section. The analyzer's discovery prose adds nothing
        # the executor needs.
        exec_task_parts = [
            ms.get("original_text", "") or ms.get("title", ""),
            "",
            "## Plan",
            plan_text[:40000],
        ]
        # Net-new scaffold directive (2026-10-15, Slice 1) — same as the
        # _run_one_serial_todo path; advisory, no-op for modify-existing.
        try:
            from v2.agents.planning.additive_todo import (  # noqa: PLC0415
                additive_scaffold_block,
            )
            # Detect on the todo TITLE/original_text only — not plan_text (fable R1).
            exec_task_parts += additive_scaffold_block(
                ms.get("original_text", "") or ms.get("title", ""))
        except Exception as _add_err:  # noqa: BLE001
            _log.debug("additive_scaffold_block_skipped", error=str(_add_err)[:120])
        exec_task_parts += _mig.executor_rule_for(ms.get("original_text", "") or ms.get("title", ""), expected_files, plan_text)
        if acceptance_check:
            exec_task_parts += [
                "",
                "## Acceptance check (definition of done)",
                acceptance_check[:20000],
                "",
                "This is what the customer expects to see after your "
                "changes ship. Your code must deliver this end-to-end. "
                "Build locally before opening the PR; if the build "
                "fails, fix and retry — do not open a PR on a failing "
                "build. Copy this acceptance check verbatim into the "
                "PR body under a 'Verification' heading so the "
                "customer can confirm the fix in plain language.",
            ]
        exec_task_parts += [
            "",
            f"Apply the changes for project *{pname}* only. Build locally "
            f"before opening the PR. If build fails, fix and retry.",
        ]

        # Atlas execution capsule — shared with `_run_one_serial_todo`
        # so both executor paths get the same grounding. Pre-2026-06-02
        # this path skipped the capsule entirely → executor on the
        # _execute_milestone code path browsed the workspace via bash
        # grep / dotnet build because it had no Atlas neighbors / facts.
        _append_atlas_capsule(
            exec_task_parts,
            session=session,
            project=project,
            project_id=pid or "",
            expected_files=expected_files,
            acceptance_check=acceptance_check or "",
            mid_short=milestone_id[:12],
        )

        # ── P3 (harness fix) ── Prepend the atlas FRESHNESS warning so the
        # executor treats atlas route/file facts as advisory until verified via
        # read_file. The analyzer (~816) and planner (~2051) already get this;
        # the file-WRITING stage did not (R3). Gated by the P1 exec-vibe flag —
        # no new flag. Empty when the project is fresh (happy-path no-op).
        try:
            from claude_runner import _exec_vibe_store_on  # noqa: PLC0415
            if _exec_vibe_store_on((project or {}).get("tenant_id", "") or ""):
                from v2.atlas_freshness import (  # noqa: PLC0415
                    build_staleness_warning as _bsw,
                )
                _exec_stale = _bsw(session, pid or "")
                if _exec_stale:
                    exec_task_parts.insert(0, _exec_stale)
        except Exception as _p3_err:  # noqa: BLE001
            _log.debug("exec_staleness_warning_skipped", error=str(_p3_err)[:120])

        exec_task = "\n".join(exec_task_parts)

        print(
            f"[spec_pipeline] executing milestone {milestone_id[:16]} "
            f"on {pname} (plan={len(plan_text)} chars)",
            flush=True,
        )

        # Live progress callback gated by the tenant's log_mode
        # (silent/normal/verbose/debug). Without this the user saw
        # "🚀 Executing..." then 10+ minutes of silence while Sonnet
        # wrote files and dotnet/npm built (2026-04-21 session
        # af8784bc). The runner emits clone/tool/commit/pr/build
        # events; we turn them into Slack messages per mode.
        on_event = _make_execution_callback(
            phone=phone, channel=channel, chat_id=chat_id,
            project_name=pname,
            tenant_id=session.get("tenant_id", "") or "",
            wa_send=wa_send,
        )

        # run_claude_code handles: apply code → build → commit → PR.
        #
        # 2026-05-18 fix (Phase A: A7): pass pr_meta with the cost-
        # attribution quad (spec_id, tenant_id, todo_id, project_id).
        # Pre-fix this legacy `_execute_milestone` path omitted pr_meta;
        # `set_context(spec_id=None)` then made every LLM call inside
        # execution land with spec_id=NULL in the costs ledger — invisible
        # to per-spec rollups + the v2_sessions running total UPDATE
        # (which matches on `data->>'spec_id'`) found nothing to bump.
        # The v2 path at line ~3963 already passes a richer pr_meta from
        # `_build_pr_meta_for_milestone`; the legacy path doesn't have
        # idx/total in scope, so we build the minimal cost-attribution
        # subset inline.
        _sess_data = session.get("data") or {}
        _spec_id_for_meta = (
            _sess_data.get("spec_id")
            or (_sess_data.get("todo_pipeline_v2") or {}).get("spec_id")
            or ""
        )
        _exec_pr_meta = {
            "spec_id":    _spec_id_for_meta,
            "tenant_id":  session.get("tenant_id", "") or "",
            "todo_id":    ms.get("todo_id", "") or "",
            "project_id": pid,
        }
        try:
            from claude_runner import run_claude_code
            result = await run_claude_code(
                task=exec_task,
                project_id=pid,
                project=project,
                phone=phone,
                task_id=sid,
                on_event=on_event,
                expected_files=expected_files,
                pr_meta=_exec_pr_meta,
                # Pillar 2 — structured machine_plan for plan-vs-reality
                # verification in the executor.
                # _parse_plan_json returns None for legacy/prose plans, in
                # which case the verifier no-ops.
                plan_machine=(
                    (_parse_plan_json(plan_text) or {}).get("machine_plan")
                ),
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            err = f"{type(e).__name__}: {str(e)[:300]}"
            update_milestone_status(milestone_id, status="failed", error=err)
            terminal_written = True
            await _safe_wa_send(
                wa_send, phone,
                f"❌ *{pname}* — execution crashed: {err}",
                channel, chat_id,
            )
            return {"ok": False, "milestone_id": milestone_id,
                    "project_name": pname, "error": err}

        ok = bool(result.get("ok"))
        pr_url = (result.get("pr_url") or "").strip()
        branch = (result.get("branch") or "").strip()
        commit_sha = (result.get("commit_sha") or "").strip()
        err = (result.get("error") or "").strip()

        _ms_after = update_milestone_status(
            milestone_id,
            status="complete" if ok and pr_url else "failed",
            pr_url=pr_url, pr_branch=branch, commit_sha=commit_sha,
            error=err,
            # Persist the executor's structured outcome (when
            # executor-submit-tool is on) so partial/blocked executions
            # are queryable — empty/None on the legacy terminator path.
            execution_outcome=result.get("execution_outcome") or None,
        )
        terminal_written = True

        # Format milestone ref_code (S-XXX.M3) for the customer-facing
        # message header so they have a stable handle. Empty when ref
        # wasn't generated (legacy milestones).
        _r = ((_ms_after or {}).get("ref_code") or "")
        _rt = f"  _{_r}_" if _r else ""

        if ok and pr_url:
            msg = f"✅ *{pname}*{_rt}\nPR: {pr_url}"
        elif err.startswith("plan_incomplete:"):
            # Specific callout so the user knows WHY there's no PR and
            # that it wasn't a build failure. Missing files are already
            # in err after the colon.
            msg = (
                f"❌ *{pname}*{_rt} — plan incomplete, no PR opened. Files "
                f"the planner promised to edit but didn't: "
                f"{err[len('plan_incomplete:'):].strip()}"
            )
        else:
            msg = f"❌ *{pname}*{_rt} — {err or 'no PR opened'}"
        await _safe_wa_send(wa_send, phone, msg, channel, chat_id)

        # Thread rich executor fields through to the final summary so
        # the user sees what actually changed, not just a PR link.
        # Added 2026-04-22 after user report: "I don't see any summary!?"
        # — prior summary showed only "✅ Backend v1 — <pr>" with zero
        # file/round/diff info.
        _files = result.get("files_changed") or []
        _tokens = result.get("tokens") or {}
        return {
            "ok": ok and bool(pr_url),
            "milestone_id": milestone_id,
            "project_name": pname,
            "pr_url": pr_url,
            "branch": branch,
            "error": err,
            "files_changed": list(_files) if isinstance(_files, list) else [],
            "diff_stat": (result.get("diff_stat") or "").strip(),
            "response_text": (result.get("response") or "").strip(),
            "rounds": int(_tokens.get("rounds", 0) or 0) if isinstance(_tokens, dict) else 0,
            "tokens_in": int(_tokens.get("input", 0) or 0) if isinstance(_tokens, dict) else 0,
            "tokens_out": int(_tokens.get("output", 0) or 0) if isinstance(_tokens, dict) else 0,
        }
    finally:
        # Guaranteed non-executing state. If something in the try block
        # failed between setting 'executing' and the terminal write
        # (task cancelled, process signal, DB blip), we still land the
        # milestone in 'failed' so the user isn't staring at an
        # executing row forever.
        if not terminal_written:
            try:
                update_milestone_status(
                    milestone_id, status="failed",
                    error="milestone execution exited without terminal write",
                )
                print(
                    f"[spec_pipeline] finally-forced failed on "
                    f"{milestone_id[:16]} ({pname})",
                    flush=True,
                )
            except Exception as _fin_err:
                print(
                    f"[spec_pipeline] finally update_milestone_status "
                    f"failed for {milestone_id[:16]}: {_fin_err}",
                    flush=True,
                )


# ─────────────────────────────────────────────────────────────────────
# resume_milestone — public entry for the resumer cron
# ─────────────────────────────────────────────────────────────────────
#
# Customers /retry a failed milestone via the commands subsystem; that
# flips status='pending' and tags data.retry_requested=true. The
# resumer (v2/orchestration/resumer.py) scans for those rows and
# calls THIS function, which is the bridge from "row sitting in DB"
# back into the live execution pipeline.
#
# Why a separate entry rather than reusing on_plans_approved
# ----------------------------------------------------------
# on_plans_approved drives the full batch over a list of milestones,
# emits a customer-visible plans-batch message, and assumes the user
# just clicked Approve. None of that is true for a /retry on a single
# milestone whose plan was already approved before. resume_milestone
# is the surgical equivalent: load context, call _execute_milestone,
# done.

async def resume_milestone(milestone_id: str) -> dict:
    """Re-dispatch a single milestone via the existing executor.

    Called from the resumer cron. Returns the result dict from
    _execute_milestone so the cron can log + audit. Never raises —
    failures land as `{"ok": False, "error": …}` and the resumer
    decides whether to retry or surface to the user.

    Hard requirements baked in:
      * Milestone must exist (else: ok=False)
      * Parent session must exist (else: ok=False) — without a session
        we don't know phone/channel/chat to send progress messages to
      * Milestone must already have a plan (else: ok=False) — execution
        without a plan would land as a no-op PR; /retry's pre-check
        already enforces this but we re-check defensively
    """
    ms = get_milestone(milestone_id)
    if not ms:
        return {"ok": False, "milestone_id": milestone_id,
                "error": "milestone vanished"}
    if not (ms.get("plan") or "").strip():
        return {"ok": False, "milestone_id": milestone_id,
                "error": "milestone has no plan; cannot re-execute"}
    sid = ms.get("session_id") or ""
    if not sid:
        return {"ok": False, "milestone_id": milestone_id,
                "error": "milestone has no session"}
    session = session_manager.get_session_by_id(sid)
    if not session:
        return {"ok": False, "milestone_id": milestone_id,
                "error": f"session {sid[:12]} not found"}

    # Late import to avoid a startup-time circular: shared.wa_send
    # imports config which imports this module's siblings. Inside a
    # function the import lands lazily, well past startup.
    from shared import wa_send

    return await _execute_milestone(
        session=session, milestone_id=milestone_id, wa_send=wa_send,
    )


# ─────────────────────────────────────────────────────────────────────
# Same-project serial execution (2026-04-28)
# ─────────────────────────────────────────────────────────────────────
#
# Problem this solves: the prior coalesced-group approach (N milestones
# → one huge combined prompt → one PR) hit two failure modes:
#   1. Token overload — 5-todo prompts hit MAX_TOOL_ROUNDS (40) before
#      finishing all N changes, leaving partial output.
#   2. "Lazy executor" — with 5 goals in one prompt the model often
#      focused only on 1-2 and left the rest untouched.
#
# Serial model (user directive 2026-04-28):
#   todo 1: branch from main → make changes → push branch (no PR yet)
#   todo 2: branch from todo 1's branch → make changes → push (no PR)
#   ...
#   todo N: branch from todo N-1's branch → make changes → push → open PR
#
# Each run_claude_code call sees exactly ONE milestone's prompt.
# The model focuses on exactly one task. No conflicts because each todo
# builds on the previous one's committed work. ONE final PR covers the
# full chain.


def _serial_executable(
    milestone_ids: list[str],
    pname: str,
) -> tuple[list[tuple[str, dict]], list[dict]]:
    """Load milestones, partition into (executable, already_resolved).

    already_resolved contains no_diff and empty_plan results that don't
    need execution. executable is the ordered list to run serially.
    """
    loaded: list[tuple[str, dict]] = []
    resolved: list[dict] = []

    for mid in milestone_ids:
        ms = get_milestone(mid)
        if not ms:
            resolved.append({
                "ok": False, "milestone_id": mid,
                "project_name": pname, "error": "milestone vanished",
            })
            continue
        loaded.append((mid, ms))

    executable: list[tuple[str, dict]] = []
    for mid, ms in loaded:
        ms_data = ms.get("data") or {}
        if isinstance(ms_data, str):
            try:
                ms_data = json.loads(ms_data)
            except Exception:
                ms_data = {}
        no_diff_flag = bool(ms_data.get("no_diff"))
        no_diff_reason = (ms_data.get("no_diff_reason") or "").strip()
        plan_text = (ms.get("plan") or "").strip()

        if no_diff_flag:
            update_milestone_status(mid, status="complete")
            suffix = f" — {no_diff_reason}" if no_diff_reason else ""
            resolved.append({
                "ok": True, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "no_changes": True, "error": "",
                "_no_diff_suffix": suffix,
            })
            continue

        if not plan_text:
            err = "plan is empty and no NO_CHANGES_NEEDED marker — planner likely failed earlier"
            update_milestone_status(mid, status="failed", error=err)
            resolved.append({
                "ok": False, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "no_changes": False, "error": err,
            })
            continue

        executable.append((mid, ms))

    return executable, resolved


def _build_pr_meta_for_milestone(
    *,
    session: dict,
    project_id: str,
    project: dict,
    ms: dict,
    idx: int,
    total: int,
    feedback: str = "",
) -> dict:
    """Assemble the pr_meta payload for claude_runner.run_claude_code.

    Filled-in fields drive both the structured commit trailer block and
    the auto-generated PR body. Empty/None values are tolerated by the
    pr_lifecycle layer (rendered as "-" in trailers).

    The single-PR lifecycle is gated by `flags.single_pr_lifecycle`; if
    the flag is off, claude_runner ignores this dict.
    """
    sess_data = session.get("data") or {}
    # ── 2026-06-03 spec_title hard fix ──
    # Previous attempts at this fell short. The data on prod for
    # spec_4997e993c1584942 (Acme v1/funnels/templates 400):
    #   session.data['spec_title']: None
    #   session.data['intent']:     None
    #   ms.title:                   <250-char todo description>
    #   ms.original_text:           <same 250-char todo description>
    #   spec.analysis['intent']:    "Fix 400 Bad Request on GET
    #                                v1/funnels/templates by adding
    #                                the missing list endpoint…" ← CLEAN
    #
    # The only clean LLM-set one-line intent lives in the SPEC TABLE's
    # `analysis` JSONB column, not in session.data and not in milestone
    # rows. Previous fix orders started with `ms.title` (which is just
    # the planner-supplied todo description → long + clunky in a PR
    # title) and fell through to session fields that are usually empty.
    #
    # New strategy: explicitly look up the spec via session.data.spec_id,
    # read its `analysis.intent`, and use THAT as the primary source.
    # Falls back to session.spec_title only if the lookup fails or the
    # intent field is empty. The planner-set ms.title becomes a tertiary
    # source (used when there's no spec-level intent), and raw user text
    # is the ABSOLUTE last resort so we never ship a blank PR title.
    _spec_intent_from_db = ""
    _spec_id_for_intent = (
        sess_data.get("spec_id")
        or (sess_data.get("todo_pipeline_v2") or {}).get("spec_id")
        or ""
    )
    # 2026-06-14 garbage-title fix. When the session's `data` is empty
    # (observed on prod spec_08fb63909: session.data == {}), the lookup
    # above yields "" and the whole fallback chain falls through to
    # `ms.original_text` = the customer's RAW pasted message. PR #98's
    # title became "ELT © 2026 | Version. 2.0.0 <uuid> الحقو" — the
    # footer text the customer pasted, truncated mid-word — even though
    # spec.analysis.intent held a clean one-line intent. Recover the
    # spec_id from the milestone itself (ms.todo_id → todos.spec_id) so
    # the clean intent is ALWAYS reachable, independent of session state.
    if not _spec_id_for_intent:
        _ms_todo_id = (ms.get("todo_id") or "").strip()
        if _ms_todo_id:
            try:
                import db as _todo_db  # noqa: PLC0415
                _trow = _todo_db.fetch_one(
                    "SELECT spec_id FROM todos WHERE id = %s",
                    (_ms_todo_id,),
                )
                if _trow and _trow.get("spec_id"):
                    _spec_id_for_intent = _trow["spec_id"]
            except Exception as _sid_err:
                print(
                    f"[_build_pr_meta_for_milestone] spec_id recovery from "
                    f"todo {_ms_todo_id[:14]} failed: "
                    f"{type(_sid_err).__name__}: {str(_sid_err)[:120]}",
                    flush=True,
                )
    if _spec_id_for_intent:
        try:
            import db as _intent_db  # noqa: PLC0415
            with _intent_db.get_cursor() as _ic:
                _ic.execute(
                    "SELECT analysis FROM specs WHERE id = %s",
                    (_spec_id_for_intent,),
                )
                _row = _ic.fetchone()
                if _row:
                    _an = _row.get("analysis") or {}
                    if isinstance(_an, str):
                        import json as _ij  # noqa: PLC0415
                        try:
                            _an = _ij.loads(_an)
                        except Exception:
                            _an = {}
                    if isinstance(_an, dict):
                        _spec_intent_from_db = (
                            (_an.get("intent") or "").strip()
                        )
        except Exception as _intent_err:
            # Never block the PR on this lookup — just fall through
            # to the next source. A DB blip here would leave the PR
            # title using the planner-supplied ms.title which is at
            # least technically correct (just less polished).
            print(
                f"[_build_pr_meta_for_milestone] spec.analysis.intent "
                f"lookup failed (using fallbacks): "
                f"{type(_intent_err).__name__}: {str(_intent_err)[:120]}",
                flush=True,
            )

    spec_title = (
        _spec_intent_from_db
        or sess_data.get("spec_title")
        or sess_data.get("intent")
        or (sess_data.get("parsed") or {}).get("intent")
        or ms.get("title")
        or ms.get("original_text")
        or sess_data.get("original_text", "")[:80]
        or "Squad update"
    )
    # Defense-in-depth: a PR/commit title is a SINGLE line. Customers
    # paste multi-line content (footer dumps, stack traces); if any
    # fallback above resolved to raw pasted text, collapse whitespace
    # so we never ship a multi-line, mid-word-truncated title like
    # "ELT © 2026 | Version. 2.0.0\n<uuid>\n..." (PR #98). The primary
    # fix is the spec_id recovery above; this guards the residual paths.
    spec_title = " ".join((spec_title or "").split()).strip() or "Squad update"
    customer_label = ""
    try:
        import db as _db
        _t = _db.get_tenant(session.get("tenant_id") or "")
        if _t:
            customer_label = (_t.get("name") or "")[:80]
    except Exception:
        pass

    triggered_by = ""
    phone = session.get("phone") or ""
    if phone:
        triggered_by = f"@{phone[-6:]}"  # short suffix; not PII-leaky

    # `all_todos` is only populated when the orchestrator passes it via
    # session.data; otherwise we render a minimal one-row table for this
    # milestone alone. (Phase-1 scope; richer tables come with the
    # state-machine work in week 4.)
    all_todos = sess_data.get("pr_all_todos") or [{
        "index": idx + 1,
        "title": (ms.get("title") or ms.get("original_text") or "")[:80],
        "status": "in_review",
        "files_changed": 0,
        "commits": 0,
    }]

    # spec_id MUST be the real spec_id (e.g. spec_24cb3b8fe36a421d), NOT
    # the session UUID. Downstream consumers (claude_runner cost context,
    # _resolve_spec_id_for_pool, preflight) violate fk_costs_spec when
    # the session UUID leaks here — observed 2026-05-16 on
    # session=267429c3 / spec_24cb3b8fe with hundreds of "violates foreign
    # key constraint fk_costs_spec" log lines and untagged cost rows.
    # Memory `cost.meter: stop polluting costs.spec_id with session UUIDs`
    # (commit 0241a21) fixed three sites; this is the fourth one missed
    # by that commit. Falls back to session.id only when neither layer
    # has a real spec_id (e.g. legacy v1 paths that never set it).
    _real_spec_id = (
        sess_data.get("spec_id")
        or (sess_data.get("todo_pipeline_v2") or {}).get("spec_id")
        or session.get("id")
        or ""
    )
    return {
        "tenant_id":      session.get("tenant_id") or "",
        "spec_id":        _real_spec_id,
        "spec_title":     str(spec_title)[:120],
        "todo_id":        ms.get("todo_id") or ms.get("id") or "",
        "todo_index":     idx + 1,
        "todo_total":     total,
        "revision":       int(ms.get("revision_round") or sess_data.get("revision_round") or 1),
        "approved_by":    sess_data.get("approved_by_email") or sess_data.get("approved_by_phone") or triggered_by,
        "approved_via":   sess_data.get("approved_via") or ("revision" if feedback else "explicit"),
        "preview_url":    sess_data.get("preview_url") or "",
        "customer_label": customer_label,
        "triggered_by":   triggered_by,
        "all_todos":      all_todos,
        "commit_type":    _commit_type_for(ms),   # by intent; '' = the title decides
    }


def _commit_type_for(ms: dict) -> str:
    """The commit type of one milestone's commits by its todo's intent: the milestone row first, then the todo row
    it runs (todo_type / touches_files_glob / description — pytest #14853 run 2: the typing-checks and docs todos
    were todo_type code_change, so their commits came out feat). Never raises."""
    import branding  # noqa: PLC0415
    try:
        ct = branding.todo_commit_type(ms)
        tid = str((ms or {}).get("todo_id") or "")
        if ct or not tid:
            return ct
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT description, data FROM todos WHERE id = %s", (tid,))
            row = cur.fetchone()
        if not row:
            return ""
        data = row["data"] if isinstance(row["data"], dict) else {}
        return branding.todo_commit_type({"description": row["description"] or "", "data": data})
    except Exception as e:  # noqa: BLE001
        __import__("observability.logging", fromlist=["_"]).get_logger("squadcode.pipeline").debug(
            "pipeline.commit_type_lookup_failed", error=type(e).__name__)
        return ""


def _fire_terminal_write_guard(*, mid: str, session: dict, phase: str) -> None:
    """Terminal-write guard for `_run_one_serial_todo` (2026-07-10,
    zero-zombie Phase-0 #4). Called from the wrapper's `finally` ONLY
    when the body exited EXCEPTIONALLY (raise / CancelledError) — the
    v2-hot-path sibling of `_execute_milestone`'s `terminal_written`
    finally. Pre-fix, an exception (or task cancellation) anywhere in
    the ~600 lines of post-executor code (preview probes, smoke gate,
    streaming curation) left the milestone `executing`/`planning`
    forever with a live claim — the D1/D2 zombie shape.

    Behavior (all reads are FRESH — never trust in-memory state here):
      * milestone already terminal (or any non planning/executing
        shape) → no-op; something else wrote the truth.
      * session is terminal (customer cancelled / spec failed/expired)
        → no-op; the cancel cascade owns the milestone write and the
        guard must NOT fight it (update_milestone_status's cancelled
        guard is the second belt).
      * otherwise → force status='failed' + release the claim
        (claimed_at/heartbeat_at/claim_fingerprint NULL — same release
        the admin mark-failed endpoint does) atomically, guarded by
        `WHERE status IN ('planning','executing')` so a racing terminal
        write always wins. Loud structured log either way.

    Never raises — it runs inside a finally, often during exception
    (or cancellation) unwind. No awaits: an `await` here could raise a
    second CancelledError and skip the write.
    """
    import sys as _sys

    # Resolve the `db` module via a CALL-TIME import (2026-07-10): the
    # module-level `import db` binds `spec_pipeline.db` once at load, but
    # a test (or, in prod, any importer) that monkeypatches the `db`
    # module attributes patches the object in `sys.modules["db"]`. Binding
    # here through the same `sys.modules` entry means the guard honors a
    # monkeypatch on the module attr instead of reading a stale reference
    # (test-order/sys.modules pollution — see test_terminal_write_guarantee).
    import db as _db_mod  # noqa: PLC0415

    sid = (session or {}).get("id", "") or ""
    _sess_data = (session or {}).get("data") or {}
    spec_id = (
        _sess_data.get("spec_id")
        or (_sess_data.get("todo_pipeline_v2") or {}).get("spec_id")
        or ""
    )
    # The exception currently unwinding (finally runs "during handling",
    # so exc_info sees it — including BaseExceptions like CancelledError).
    exc = _sys.exc_info()[1]

    try:
        row = _db_mod.fetch_one(
            "SELECT status FROM milestones WHERE id = %s", (mid,),
        )
    except Exception as _rd_err:
        _log.error(
            "spec_pipeline.terminal_write_guard_status_read_failed",
            milestone_id=mid, spec_id=spec_id, phase=phase,
            error=str(_rd_err)[:200],
        )
        row = None
    status = ((row or {}).get("status") or "").lower()
    if status not in ("planning", "executing"):
        # Terminal (complete/failed/cancelled/skipped) or an unknown
        # shape — a real write already landed. Guard is a no-op.
        return

    # Cancel-cascade check: if the SESSION is terminal, the customer
    # (or the reaper) is driving a deliberate teardown and the cascade
    # writes the milestone's 'cancelled'. Leave it alone.
    sess_state = ""
    try:
        from v2.cancellation import get_session_state  # noqa: PLC0415
        sess_state = (get_session_state(sid, force_refresh=True) or "").lower()
    except Exception as _ss_err:
        _log.warning(
            "spec_pipeline.terminal_write_guard_session_read_failed",
            milestone_id=mid, spec_id=spec_id, error=str(_ss_err)[:200],
        )
    try:
        from v2.states import SESSION_TERMINAL  # noqa: PLC0415
    except Exception:  # pragma: no cover — states module is load-bearing
        SESSION_TERMINAL = frozenset()
        _log.warning("spec_pipeline.terminal_write_guard_states_import_failed",
                     milestone_id=mid)
    if sess_state and sess_state in SESSION_TERMINAL:
        _log.warning(
            "spec_pipeline.terminal_write_guard_deferred_to_cancel_cascade",
            milestone_id=mid, spec_id=spec_id, phase=phase,
            session_state=sess_state, prior_status=status,
        )
        return

    if isinstance(exc, asyncio.CancelledError):
        # Cancelled but the session is NOT being deliberately torn down
        # (worker shutdown, task timeout, gather cancellation): honest
        # terminal is 'failed' with the cancellation called out.
        reason = f"{phase}: cancelled mid-execution (guard)"
    else:
        reason = f"{phase}: pipeline exited without terminal write (guard)"

    try:
        with _db_mod.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones SET
                    status = 'failed',
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    claim_fingerprint = NULL,
                    data = COALESCE(data, '{}'::jsonb)
                           || jsonb_build_object(
                                'last_error', %s,
                                'terminal_write_guard_fired_at',
                                to_jsonb(NOW()::text)),
                    updated_at = NOW()
                WHERE id = %s
                  AND status IN ('planning', 'executing')
                """,
                (reason[:500], mid),
            )
        _log.error(
            "spec_pipeline.terminal_write_guard_fired",
            milestone_id=mid, spec_id=spec_id, phase=phase,
            prior_status=status, session_state=sess_state,
            exc_type=type(exc).__name__ if exc is not None else "",
            error=reason,
        )
    except Exception as _wr_err:
        _log.error(
            "spec_pipeline.terminal_write_guard_write_failed",
            milestone_id=mid, spec_id=spec_id, phase=phase,
            error=str(_wr_err)[:200],
        )


async def _run_one_serial_todo(
    *,
    session: dict,
    project_id: str,
    mid: str,
    ms: dict,
    idx: int,
    total: int,
    prev_branch: str,
    is_last: bool,
    feedback: str,
    wa_send: Callable,
) -> dict:
    """Execute one milestone in a serial chain. Returns a result dict.

    Terminal-write guarantee (2026-07-10, zero-zombie Phase-0 #4):
    mirrors `_execute_milestone`'s `terminal_written` finally, adapted
    to this function's contract. Unlike `_execute_milestone` (which
    owns its terminal writes), EVERY normal `return` here is a
    legitimate handoff — the CALLER writes the terminal status from
    the result dict. The enumerated legitimate exits:

      1. normal ok=True return   → `_after_todo_result` (v1) /
         `_after_todo_pipeline_result_v2` (v2) writes 'complete'
      2. normal ok=False return  → caller drives auto-retry, then the
         failure/exhaustion path writes the terminal status
      3. PLAN_MISSING_EXECUTOR_BRIEF / PLAN_PARSE_FAILED returns
         → already wrote 'failed' inside the body
      4. pre-exec cancel-gate return → already wrote 'cancelled'
      5. run_claude_code crash return → already wrote 'failed'
      6. defensive "executor never ran" return → writes 'failed' (D3)

    (ask_user / awaiting_approval parks happen in the v2 caller BEFORE
    this function runs — they never enter here; a park-shaped normal
    return is exit #2 and is never stomped.)

    So `handled` flips True on any normal return; the finally fires the
    guard ONLY on an exceptional exit (raise or CancelledError — which
    the body's `except Exception` at the executor call does NOT catch),
    where pre-fix the row stranded in planning/executing forever.
    """
    _guard_phase = {"phase": "pre_execute"}
    handled = False  # `terminal_written`-style flag; see docstring
    try:
        result = await _run_one_serial_todo_inner(
            session=session, project_id=project_id, mid=mid, ms=ms,
            idx=idx, total=total, prev_branch=prev_branch,
            is_last=is_last, feedback=feedback, wa_send=wa_send,
            _guard_phase=_guard_phase,
        )
        handled = True
        return result
    finally:
        if not handled:
            _fire_terminal_write_guard(
                mid=mid, session=session, phase=_guard_phase["phase"],
            )


async def _run_one_serial_todo_inner(
    *,
    session: dict,
    project_id: str,
    mid: str,
    ms: dict,
    idx: int,
    total: int,
    prev_branch: str,
    is_last: bool,
    feedback: str,
    wa_send: Callable,
    _guard_phase: Optional[dict] = None,
) -> dict:
    """Body of `_run_one_serial_todo` — always call through the wrapper
    (it owns the terminal-write guard). `_guard_phase` is the wrapper's
    mutable phase marker for the guard's error text."""
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(project_id) or {}
    pname = project.get("name", project_id)

    todo_id = ms.get("todo_id", "") or ""
    todo_analysis = _read_todo_analysis(todo_id)
    plan_raw = (ms.get("plan") or "").strip()
    acceptance_check = _read_todo_acceptance_check(todo_id)
    title = ms.get("original_text", "") or ms.get("title", "") or f"Milestone {idx + 1}"
    expected_files = _extract_plan_file_paths(plan_raw)

    # If the plan is the new JSON contract, extract executor_brief
    # (prose) for the executor LLM. Otherwise fall back to the raw
    # plan text (legacy markdown). The pipeline reads paths from
    # _extract_plan_file_paths regardless of source — that function
    # handles both shapes.
    _plan_obj = _parse_plan_json(plan_raw)
    if _plan_obj is not None:
        plan_text = (_plan_obj.get("executor_brief") or "").strip()
        if not plan_text:
            # Defensive — JSON plan with no executor_brief is broken.
            # The executor LLM needs prose context to apply edits.
            err = (
                "PLAN_MISSING_EXECUTOR_BRIEF: plan is JSON-shaped but "
                "executor_brief is empty. Refusing to call executor "
                "with no prose context."
            )
            print(f"[spec_pipeline] {err}", flush=True)
            update_milestone_status(mid, status="failed", error=err)
            await _safe_wa_send(
                wa_send, phone,
                _progress.say(session, "blocked", pname=pname, idx=idx, total=total, err=err[:200]),
                channel, chat_id,
            )
            return {
                "ok": False, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "error": err,
                "error_code": "PLAN_MISSING_EXECUTOR_BRIEF",
            }
    else:
        plan_text = plan_raw

    # ── PRE-EXECUTION CONTRACT (per expert review 2026-05-04) ────
    # If the plan text has structured `Changes:` content but the
    # parser produced zero file paths, that's a parser bug or a
    # malformed plan — NOT a "no files to edit" signal. Refuse to
    # run the executor with an empty allow-list since the post-flight
    # plan-completion gate is bypassed when expected_files is empty
    # (claude_runner.py:2341 — `if expected_files:`), which is the
    # silent-success path that ate spec S-Y7DNWH on 2026-05-04.
    #
    # Today's regex patch (7c47a7a) catches the specific shape that
    # broke S-Y7DNWH but the underlying anti-pattern remains: prose
    # plans + regex extraction is fragile. This pre-check is the
    # safety net until the planner moves to a JSON contract.
    _has_changes_block = bool(plan_text) and (
        "**Changes:**" in plan_text or "## Changes" in plan_text
        or "Changes:" in plan_text
    )

    # ── structured machine_plan wins ────────
    # 2026-06-27 — when a structured machine_plan with files exists, the
    # file paths MUST come from Source 1 (machine_plan buckets), so the
    # legacy prose `Changes:`-zero-paths gate is irrelevant and MUST NOT
    # fire. In practice `_extract_plan_file_paths` already returns those
    # Source-1 paths here, so `expected_files` is non-empty and the gate
    # below wouldn't fire anyway (confirmed). This explicit suppression
    # is belt-and-suspenders: it pins the invariant so the contract path
    # can never be hijacked by a prose-shaped executor_brief, and stays
    # robust if Source-1 extraction ever changes. Default OFF; wrapped in
    # try/except so a malformed plan can never crash the gate.
    if _has_changes_block and not expected_files and _plan_contract_strict_enabled():
        try:
            _strict_obj = _parse_plan_json(plan_raw)
            if _strict_obj is not None:
                _strict_mp = _strict_obj.get("machine_plan") or {}
                _strict_has_files = False
                for _sbk in (
                    "files_to_modify",
                    "files_to_create",
                    "files_to_delete",
                ):
                    _sbv = _strict_mp.get(_sbk) or []
                    if isinstance(_sbv, list) and len(_sbv) > 0:
                        _strict_has_files = True
                        break
                if _strict_has_files:
                    # A structured machine_plan with files is present —
                    # the contract is satisfied. Suppress the prose gate.
                    print(
                        f"[spec_pipeline] PLAN_CONTRACT_STRICT: structured "
                        f"machine_plan present (files in buckets) — "
                        f"suppressing prose PLAN_PARSE_FAILED gate "
                        f"(mid={mid[:12]})",
                        flush=True,
                    )
                    _has_changes_block = False
        except Exception as _strict_err:  # noqa: BLE001
            # Never crash the gate — preserve existing behavior on error.
            print(
                f"[spec_pipeline] PLAN_CONTRACT_STRICT gate check crashed "
                f"(non-fatal, existing gate applies): "
                f"{type(_strict_err).__name__}: {str(_strict_err)[:120]}",
                flush=True,
            )

    if _has_changes_block and not expected_files:
        err = (
            "PLAN_PARSE_FAILED: plan text contains a `Changes:` block "
            "but the file-path parser extracted zero paths. Refusing "
            "to execute with an empty allow-list — this would bypass "
            "the plan-completion gate and produce a silent zero-file "
            "PR. Parser/regex needs an update for this plan shape, "
            "OR the planner output is malformed."
        )
        print(f"[spec_pipeline] {err}", flush=True)
        # 2026-06-05 — persist the offending plan_text (first 4K chars)
        # into milestone.data so future debugging doesn't depend on
        # docker logs that get wiped on container restart. ms_aa9d2e1fe89
        # (Alex Example / acme-org) hit this; by the time I looked
        # the logs were gone and I had to widen the parser blind. With
        # `failed_plan_text` persisted, the next occurrence is
        # diagnosable straight from the admin Spec detail page.
        try:
            _record_failed_plan_text(mid, plan_text)
        except Exception as _persist_err:  # noqa: BLE001
            print(
                f"[spec_pipeline] failed to persist plan_text on "
                f"PLAN_PARSE_FAILED (non-fatal): {_persist_err}",
                flush=True,
            )
        update_milestone_status(mid, status="failed", error=err)
        await _safe_wa_send(
            wa_send, phone,
            _progress.say(session, "blocked", pname=pname, idx=idx, total=total, err=err[:200]),
            channel, chat_id,
        )
        return {
            "ok": False, "milestone_id": mid, "project_name": pname,
            "pr_url": "", "branch": "",
            "error": err,
            "error_code": "PLAN_PARSE_FAILED",
        }

    parts: list[str] = [f"# Milestone {idx + 1} of {total}: {title.strip()}", ""]
    if prev_branch:
        parts += [
            f"This milestone continues work already pushed to branch `{prev_branch}`. "
            f"Your working tree starts from that branch — all prior changes are in place. "
            f"Only implement the changes described below.",
            "",
        ]
    if feedback:
        parts += _credo.feedback_section(feedback)   # a CONTRACT REDO / AUTO-RETRY directive is BINDING, not customer feedback "on top of your previous work" (2026-09-06)
    # 2026-06-09 (audit fix #4) — analyzer prose is redundant for the
    # executor; the plan + executor_brief carry the load-bearing
    # context (file paths + exact current/new code).
    parts += ["## Plan", plan_text[:40000], ""]
    if acceptance_check:
        parts += ["## Acceptance check", acceptance_check[:20000], ""]
    parts += _mw.executor_parts(session)  # Phase 8: the earlier attempts did NOT fix it

    # ── Net-new scaffold directive (2026-10-15, Slice 1): a todo that CREATES something
    # (endpoint / field / migration / page) scaffolds from the nearest sibling instead of
    # looping/asking (#1 failure in the last-20-specs audit). Advisory; additive-scaffold off.
    try:
        from v2.agents.planning.additive_todo import additive_scaffold_block  # noqa: PLC0415
        # Detect on the TODO TITLE only — NOT plan_text (the executor_brief says
        # "add a null check in the method" on pure modify todos → FP). fable R1.
        parts += additive_scaffold_block(title)
    except Exception as _add_err:  # noqa: BLE001
        _log.debug("additive_scaffold_block_skipped", error=str(_add_err)[:120])
    parts += _mig.executor_rule_for(title, expected_files, plan_raw)  # migration: write it by hand

    # Atlas execution capsule (2026-05-24 doctrine). Wired via shared
    # `_append_atlas_capsule` so both executor paths (this one +
    # `_execute_milestone`) get the same grounding. See helper docstring
    # for the why and the 2026-06-02 fix history.
    _append_atlas_capsule(
        parts,
        session=session,
        project=project,
        project_id=project_id or "",
        expected_files=expected_files,
        acceptance_check=acceptance_check or "",
        mid_short=mid[:12],
    )

    if not is_last:
        parts += [
            "---",
            "IMPORTANT: Do NOT open a PR. Push your branch so the next todo builds on it.",
        ]
    task_text = "\n".join(parts)

    update_milestone_status(mid, status="executing")
    if _guard_phase is not None:
        _guard_phase["phase"] = "executing"
    # Container-restart resilience (Pillar A, 2026-05-15): stamp this
    # container's fingerprint + heartbeat NOW. Recovery on a future
    # container looks for milestones with `status='executing'` AND a
    # fingerprint that doesn't match the live container AND a stale
    # heartbeat — those are stranded (previous container is gone) and
    # get reset+resumed automatically. See v2/heartbeat.py for the
    # full claim-stranding contract.
    try:
        from v2.heartbeat import claim_milestone as _claim_ms
        _claim_ms(mid)
    except Exception as _claim_err:
        # Non-fatal: claim failure means recovery may take longer to
        # spot a stranded milestone, but won't break execution.
        print(f"[pipeline] heartbeat.claim_milestone({mid[:12]}) failed: {_claim_err}", flush=True)

    action = _credo.execution_action_label(feedback)   # a CONTRACT REDO is an INTERNAL correction — never "🔄 Revising" at the customer (2026-09-06 audit R-b)
    print(
        f"[pipeline] ▶ EXEC todo {idx + 1}/{total} project={pname} milestone={mid[:12]} "
        f"files_expected={len(expected_files)} | session={sid[:12]}",
        flush=True,
    )
    from v2.message_split import truncate_at_boundary as _cut  # word boundary, never mid-word
    if _progress.start_line_needed(idx, ms.get("todo_id") or ""):   # ONE line per todo start
        await _safe_wa_send(wa_send, phone, _progress.say(session, "running", action=action, pname=pname,
                            idx=idx, total=total, title=_cut(title.strip(), 63)), channel, chat_id)
    # P1 step 3b (streaming, SHADOW behind SQ_STREAM_CURATE): curate this
    # milestone-start into the durable customer-event log. Additive + flag-
    # gated (off ⇒ no-op) + never-raises — does NOT change the message above.
    try:
        from v2.streaming.emit import emit_milestone, spec_ref_of  # noqa: PLC0415
        emit_milestone(
            session.get("tenant_id", "") or "", spec_ref_of(ms),
            i=idx + 1, n=total, customer_label=ms.get("customer_label"),
        )
    except Exception:
        pass

    on_event = _make_execution_callback(
        phone=phone, channel=channel, chat_id=chat_id,
        project_name=pname,
        tenant_id=session.get("tenant_id", "") or "",
        wa_send=wa_send,
    )

    # Build pr_meta for the single-PR lifecycle (week-2). When the
    # `single_pr_lifecycle` flag is off, claude_runner ignores it and
    # the legacy path runs.
    _pr_meta = _build_pr_meta_for_milestone(
        session=session, project_id=project_id, project=project,
        ms=ms, idx=idx, total=total, feedback=feedback,
    )

    # Preview-gate: when the customer-approval-before-PR flag is on,
    # we NEVER open a PR from the executor — branch pushes only.
    # The PR is opened (or flipped from draft → ready-for-review)
    # AFTER the customer ✅'s the final preview message. See
    # _open_pr_after_final_approval below.
    _executor_open_pr = is_last and not preview_gate_before_pr_enabled()

    # 2026-05-09 — preview-reachable repair loop. The agent gets up to
    # SQ_PREVIEW_REPAIR_MAX_ITERATIONS attempts to get the preview URL
    # serving HTTP 2xx. After each build+deploy, we hit the URL; if
    # 5xx/refused, we feed the failure (HTTP status + container logs +
    # diagnostic hint) back into a fresh run_claude_code call as a
    # follow-up task. The agent reads its own container's stderr,
    # finds the bind/port issue, edits, commits, redeploys. Stops as
    # soon as the URL serves OR the iteration cap is hit.
    _max_repair_iters = max(1, int(os.getenv("SQ_PREVIEW_REPAIR_MAX_ITERATIONS", "2")))
    result = None
    _current_task = task_text
    # 2026-11-02 (initiatives/stack.py): the first todo of a project step stacked on an
    # unmerged PR starts from that PR's branch (claude_runner fetches base_branch)
    _current_base_branch = prev_branch or _stacked_pr_base(session, _project_repo_slug(project))
    _repair_iter = 0
    _last_unreachable_reason = ""
    _last_container_logs = ""
    _last_http_status: Optional[int] = None
    _accumulated_files_changed: list[str] = []
    _accumulated_rounds, _prior_ok = 0, None  # _prior_ok: ok result that triggered a repair pass

    # ── L-heavy: persistent workspace + defer push/PR ─────────────────
    # When workspace-pool-enabled, every todo for a (spec, project)
    # reuses the same on-disk checkout, accumulating commits locally.
    # Push + PR open is deferred to spec finalize (one PR per project).
    # Default OFF — falls through to legacy per-todo push + PR behavior.
    #
    # CANONICAL spec_id resolution: must use the same source the v2
    # pipeline's finalize/retry/SHA-record sites use. Falling back to
    # `sid` (session UUID) is a BUG — the workspace ends up at the
    # session-id path while finalize/retry look at the spec-id path.
    # Original L-heavy canary bug 2026-05-10: spec_id resolution
    # mismatch lost every last_good_sha write; first failed retry
    # fell to "no SHA → nuke workspace" and discarded all prior
    # todos' work. Use spec_pipeline_v2._resolve_spec_id_for_pool.
    _persistent_ws_path: Optional[str] = None
    _defer_push_pr = False
    try:
        from v2 import workspace_pool as _ws_pool
        from v2.orchestration.spec_pipeline_v2 import (  # noqa: PLC0415
            _resolve_spec_id_for_pool,
        )
        _spec_id_for_pool = _resolve_spec_id_for_pool(session, _pr_meta)
        if not _spec_id_for_pool:
            # Refuse to engage L-heavy without a real spec_id.
            # Falling through to the legacy push+PR path is safer
            # than creating a workspace at a wrong (session-id) path.
            print(
                f"[serial-todo] L-heavy SKIPPED: spec_id unresolved "
                f"(sid={sid[:14]}, pr_meta_spec={(_pr_meta or {}).get('spec_id')!r}) "
                f"— falling back to legacy per-todo push+PR for safety",
                flush=True,
            )
        else:
            _persistent_ws_path = _ws_pool.get_or_create(_spec_id_for_pool, project_id)
            _defer_push_pr = True
            print(
                f"[serial-todo] L-heavy: persistent_ws={_persistent_ws_path} "
                f"defer_push_and_pr=True spec={_spec_id_for_pool[:14]} "
                f"project={project_id[:14]}",
                flush=True,
            )
    except Exception as _ws_err:
        print(f"[serial-todo] workspace_pool init failed (falling back to legacy): {_ws_err}", flush=True)
        _persistent_ws_path = None
        _defer_push_pr = False

    while _repair_iter < _max_repair_iters:
        _repair_iter += 1
        # ── Pre-execution cancel gate (2026-05-20) ─────────────────
        # Don't start (or restart, between repair iterations) the
        # executor if the customer has already cancelled the spec.
        # The executor burns LLM rounds + edits regardless of the
        # spec state otherwise — and a cancelled spec must never
        # produce a PR.
        try:
            from v2.cancellation import get_session_state
            if (get_session_state(sid) or "").lower() in (
                "cancelled", "failed", "expired",
            ):
                print(
                    f"[serial-todo] session {sid[:12]} is cancelled — "
                    f"skipping execution of milestone {mid[:14]}",
                    flush=True,
                )
                update_milestone_status(
                    mid, status="cancelled",
                    error="spec cancelled before execution",
                )
                return {
                    "ok": False, "milestone_id": mid, "project_name": pname,
                    "pr_url": "", "branch": "", "error": "cancelled",
                    "cancelled": True,
                }
        except Exception as _cancel_chk_err:  # noqa: BLE001
            print(
                f"[serial-todo] pre-exec cancel check failed "
                f"(proceeding): {_cancel_chk_err}",
                flush=True,
            )
        _esc_tok = None
        try:
            from claude_runner import _retry_priority_var as _rpv
            from claude_runner import run_claude_code
            # Escalation ladder (QUALITY v3): a repair iteration (>1) re-runs on
            # the NEXT model in the stage chain — reuse the existing cross-model
            # retry var so the model that just failed/grafted isn't the one that
            # retries. Rung N on attempt N (SQ_CROSS_MODEL_RETRY gates the walk).
            if _repair_iter > 1:
                _esc_tok = _rpv.set(_repair_iter - 1)
            result = await run_claude_code(
                task=_current_task,
                project_id=project_id,
                project=project,
                phone=phone,
                task_id=sid,
                on_event=on_event,
                expected_files=expected_files,
                base_branch=_current_base_branch,
                open_pr=_executor_open_pr,
                pr_meta=_pr_meta,
                persistent_workspace_path=_persistent_ws_path,
                defer_push_and_pr=_defer_push_pr,
                # Pillar 2 — pass the structured machine_plan so the
                # executor can verify cited modify/delete paths exist on
                # disk before running.
                plan_machine=(
                    _plan_obj.get("machine_plan")
                    if isinstance(_plan_obj, dict) else None
                ),
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            err = f"{type(e).__name__}: {str(e)[:300]}"
            update_milestone_status(mid, status="failed", error=err)
            await _safe_wa_send(
                wa_send, phone,
                _progress.say(session, "crashed", pname=pname, idx=idx, total=total, err=err),
                channel, chat_id,
            )
            return {"ok": False, "milestone_id": mid, "project_name": pname,
                    "pr_url": "", "branch": "", "error": err}
        finally:
            if _esc_tok is not None:
                _rpv.reset(_esc_tok)
        result = _repair_fb.keep_prior_ok(_prior_ok, result, _persistent_ws_path)  # I1: failed repair never eats a success
        ok = bool(result.get("ok"))
        branch = (result.get("branch") or "").strip()
        pr_url = (result.get("pr_url") or "").strip()
        commit_sha = (result.get("commit_sha") or "").strip()
        err = (result.get("error") or "").strip()
        files_changed = result.get("files_changed") or []
        if not isinstance(files_changed, list):
            files_changed = []
        for _f in files_changed:
            if _f and _f not in _accumulated_files_changed:
                _accumulated_files_changed.append(_f)
        tokens = result.get("tokens") or {}
        rounds_total = int(tokens.get("rounds", 0) or 0) if isinstance(tokens, dict) else 0
        _accumulated_rounds += rounds_total
        diff_stat = (result.get("diff_stat") or "").strip()
        response_text = (result.get("response") or "").strip()
        preview_url = (result.get("preview_url") or "").strip()
        # Jev: three-way post-executor quality judgement (real_work / scope_drift
        # / false_completion). In shadow it only LOGS; under `jev_enforce` a
        # CONFIDENT false_completion (declared success, gap not delivered) triggers
        # ONE more bounded repair pass below — it never fails the run outright.
        from v2 import jev as _jev_ex  # noqa: PLC0415
        _jev_exec_verdict = None
        if _jev_ex.enforce_enabled() and not result.get(_repair_fb.KEPT_PRIOR_KEY):
            _jev_exec_verdict = _jev_ex.decide_exec_result(task=_current_task, ok=ok, files_changed=files_changed, rounds=rounds_total, diff_stat=diff_stat, response=response_text, error=err, spec_id=sid)
            _jev_ex.persist_exec_verdict((session.get("data") or {}).get("spec_id") or "", f"exec:{todo_id or mid}"[:40], _jev_exec_verdict, tenant_id=session.get("tenant_id") or None)
        else:
            _jev_ex.shadow_exec_result(task=_current_task, ok=ok, files_changed=files_changed, rounds=rounds_total, diff_stat=diff_stat, response=response_text, error=err, spec_id=sid)

        _todo_status = "✅" if ok else "❌"
        _todo_info = pr_url if pr_url else (err[:80] if err else "no pr")
        print(
            f"[pipeline] {_todo_status} EXEC iter={_repair_iter}/"
            f"{_max_repair_iters} todo {idx + 1}/{total} done — "
            f"project={pname} branch={branch or '?'} rounds={rounds_total} "
            f"files={len(files_changed)} — {_todo_info}",
            flush=True,
        )

        # ── Executor-discipline graft repair (direct, bounded) ──────────
        # The commit gate flagged a wrong-method graft (the executor built a
        # same-name sibling instead of the contract's endpoint — prod
        # spec_3eb1b632). Direct activation (no-shadow-during-core): feed the
        # endpoint-anchored directive back into ONE more bounded executor pass
        # (reuses _max_repair_iters — a safety BOUND, not a shadow toggle).
        # Never blocks; on exhaustion the current result ships (I1). Runs before
        # the preview break so backend (preview-less) grafts still repair.
        _grafts = (result.get("grafts") or []) if isinstance(result, dict) else []
        if ok and _grafts and _repair_iter < _max_repair_iters:
            _gd = next((g.get("repair_directive") for g in _grafts
                        if g.get("repair_directive")), "")
            print(
                f"[pipeline] graft detected iter={_repair_iter}/{_max_repair_iters} "
                f"contracts={[g.get('contract_id') for g in _grafts]} "
                f"— re-executing on the contract endpoint",
                flush=True,
            )
            if _gd:
                _current_task = task_text + "\n\n" + _gd
                _prior_ok = result
                continue

        # ── Jev false-completion repair: ONE more bounded pass; if it FAILS the prior work
        # ships but the spec gets a success-gate blocker (never a clean ✅) — success_gate.
        if (ok and _jev_exec_verdict
                and _jev_exec_verdict.get("false_completion") is True
                and _repair_iter < _max_repair_iters):
            # the brief carries the checker's verdict, the step's criteria
            # (missing / unproven), the planned files + a per-item change-or-explain instruction.
            _current_task = _repair_brief.task(
                task_text, verdict=_jev_exec_verdict, result=result, session=session, todo_id=todo_id or mid,
                plan_obj=_plan_obj, expected_files=expected_files, persistent=bool(_persistent_ws_path))
            _prior_ok = result
            continue
        # the step's migration is missing / broken → ONE follow-up pass
        if ok and (_mig_dir := _mig_integrity.followup_task(result, _repair_iter, _max_repair_iters)):
            _current_task, _prior_ok = task_text + _mig_dir, result
            continue

        # If the build/deploy itself failed (no preview URL or executor
        # marked failure), don't try to repair reachability — there's
        # nothing to reach. Break out and let the failure surface.
        if not ok or not preview_url:
            break

        # ── Inline reachability probe (decides whether to retry) ──
        _probe_reachable: Optional[bool] = None
        _probe_status: Optional[int] = None
        _probe_reason = ""
        _probe_logs = ""
        try:
            import httpx as _rprobe_httpx  # noqa: PLC0415
            async with _rprobe_httpx.AsyncClient(timeout=15, follow_redirects=True) as _rprobe_client:
                try:
                    _rprobe_resp = await _rprobe_client.get(preview_url)
                    _probe_status = _rprobe_resp.status_code
                    _probe_reachable = 200 <= _rprobe_resp.status_code < 400
                    if not _probe_reachable:
                        _probe_reason = (
                            f"HTTP {_rprobe_resp.status_code} from preview URL — "
                            "the app inside the container isn't responding on "
                            "the port Coolify proxies to. Common causes: "
                            "app binds to 127.0.0.1 instead of 0.0.0.0, "
                            "wrong EXPOSE port in Dockerfile, healthcheck "
                            "path missing, or app crashed on startup."
                        )
                except _rprobe_httpx.RequestError as _rprobe_err:
                    _probe_reachable = False
                    _probe_reason = (
                        f"network error connecting to preview URL: "
                        f"{type(_rprobe_err).__name__}: {_rprobe_err}"
                    )
        except Exception as _rprobe_outer:
            print(
                f"[pipeline] inline reachability probe crashed "
                f"(treating as reachable): {_rprobe_outer}",
                flush=True,
            )
            _probe_reachable = None  # unknown — don't loop

        # Fetch container logs on unreachable so the agent can see the
        # ACTUAL bind error / startup crash next iteration.
        if _probe_reachable is False:
            try:
                _ms_data = ms.get("data") or {}
                if isinstance(_ms_data, str):
                    try: _ms_data = json.loads(_ms_data)
                    except Exception: _ms_data = {}
                _coolify_app_uuid = (_ms_data.get("preview_result") or {}).get("application_uuid", "")
                if _coolify_app_uuid:
                    from integrations import coolify as _coolify_mod  # noqa: PLC0415
                    _logs = await _coolify_mod.get_application_logs(_coolify_app_uuid, lines=120)
                    if _logs:
                        _probe_logs = _logs[-2000:]
            except Exception as _log_err:
                print(
                    f"[pipeline] inline log fetch failed: "
                    f"{type(_log_err).__name__}: {_log_err}",
                    flush=True,
                )

        _last_unreachable_reason = _probe_reason
        _last_container_logs = _probe_logs
        _last_http_status = _probe_status

        print(
            f"[pipeline] reachability probe iter={_repair_iter}: "
            f"status={_probe_status} reachable={_probe_reachable} "
            f"url={preview_url}",
            flush=True,
        )

        if _probe_reachable is True or _probe_reachable is None:
            # URL serves (or check failed — fail-open, don't loop on
            # ambiguous result). Stop iterating.
            break

        # 2026-05-09 — DO NOT auto-instruct the agent to fix the
        # preview by editing Dockerfile / nginx / docker-compose.
        # Founder rule (memory `feedback_infra_files_forbidden.md`):
        # those files are major; agent only edits them when customer
        # explicitly + directly authorizes. Repair loop must SURFACE
        # the diagnosis to the customer, not auto-fix.
        #
        # Break out of the loop after the first probe — the customer-
        # facing message renderer (already wired) will display the
        # ⚠️ unreachable status + container logs + "reply with feedback
        # to authorize the infra fix" prompt. Customer decides whether
        # to authorize the next iteration.
        print(
            f"[pipeline] preview unreachable iter={_repair_iter} — "
            f"surfacing diagnosis to customer per infra-files-forbidden "
            f"rule (no auto-edit of Dockerfile/nginx)",
            flush=True,
        )
        break

    _sgate.record_exec_blockers((session.get("data") or {}).get("spec_id") or sid, todo_id or mid,
                                result, locals().get("_jev_exec_verdict"))  # failed repair / Jev FC
    if _guard_phase is not None:
        _guard_phase["phase"] = "post_executor"

    if result is None:
        # Should not happen — loop body always sets `result` or returns.
        # Defensive. D3 (2026-07-10): pre-fix this return wrote NO
        # status, leaving the row 'executing' with a live claim (zombie
        # shape). Land it in 'failed' with the same error text.
        update_milestone_status(mid, status="failed",
                                error="executor never ran")
        return {"ok": False, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "error": "executor never ran"}

    # Union of files/rounds across iterations (total work, not last delta).
    files_changed = list(_accumulated_files_changed)
    rounds_total = _accumulated_rounds

    # ── Internal smoke gate (week-3 roadmap) ──────────────────────────
    # If enabled for this tenant + preview is up, visit a small set of
    # routes and verify status/console/network. Logs only for now —
    # doesn't yet close the PR on fail. Customer-facing failure message
    # only fires when the gate actually fails. Pass = silent success.
    smoke_summary: str = ""
    smoke_ok: Optional[bool] = None
    if ok and preview_url:
        try:
            from . import smoke_gate as _sg
            _tenant = (session.get("tenant_id") or "")
            if _sg.enabled(tenant_id=_tenant):
                _sm = await _sg.run_smoke(preview_url=preview_url, routes=["/"])
                smoke_summary = _sm.summary
                smoke_ok = _sm.ok
                print(f"[pipeline] smoke gate todo {idx + 1}/{total}: {_sm.failure_details if not _sm.ok else _sm.summary}",
                      flush=True)
                if not _sm.ok:
                    # Customer-facing — never includes infra details.
                    await _safe_wa_send(
                        wa_send, phone,
                        _sg.customer_fail_message(),
                        channel, chat_id,
                    )
        except Exception as _sg_err:
            print(f"[pipeline] smoke gate crashed (non-fatal): {_sg_err}", flush=True)

    # ── 2026-05-08 Post-deploy reachability check ──
    # Coolify reports `running` as soon as the container is up, but
    # the app inside may still be binding to localhost / wrong port /
    # crashing on startup. Recurring failure mode: customer sees
    # "preview built ✅" then clicks the URL → 502 Bad Gateway (today's
    # Studyportal preview did exactly this). Permanent fix: actually
    # HIT the URL before claiming success. If it doesn't serve,
    # collect container runtime logs from Coolify so the customer
    # message + agent feedback explain WHY.
    preview_reachable: Optional[bool] = None
    preview_http_status: Optional[int] = None
    preview_unreachable_reason: str = ""
    preview_container_logs: str = ""
    if ok and preview_url and os.getenv("SQ_PREVIEW_REACHABILITY_CHECK", "true").lower() in {"1", "true", "yes"}:
        try:
            import httpx as _rc_httpx  # noqa: PLC0415
            async with _rc_httpx.AsyncClient(timeout=15, follow_redirects=True) as _rc_client:
                try:
                    _rc_resp = await _rc_client.get(preview_url)
                    preview_http_status = _rc_resp.status_code
                    preview_reachable = 200 <= _rc_resp.status_code < 400
                    if not preview_reachable:
                        preview_unreachable_reason = (
                            f"HTTP {_rc_resp.status_code} from preview URL — "
                            f"the app inside the container isn't responding "
                            f"on the port Coolify proxies to. Common causes: "
                            f"app binds to 127.0.0.1 instead of 0.0.0.0, "
                            f"wrong EXPOSE port in Dockerfile, healthcheck "
                            f"path missing, or app crashed on startup."
                        )
                except _rc_httpx.RequestError as _rc_err:
                    preview_reachable = False
                    preview_unreachable_reason = (
                        f"network error connecting to preview URL: "
                        f"{type(_rc_err).__name__}: {_rc_err}"
                    )
            print(
                f"[pipeline] preview reachability: status={preview_http_status} "
                f"reachable={preview_reachable} url={preview_url}",
                flush=True,
            )

            # If unreachable, fetch container runtime logs from Coolify
            # so the operator + customer + agent know WHY (instead of
            # just "preview broken").
            if preview_reachable is False:
                try:
                    _ms_data = ms.get("data") or {}
                    if isinstance(_ms_data, str):
                        try: _ms_data = json.loads(_ms_data)
                        except Exception: _ms_data = {}
                    _coolify_app_uuid = (_ms_data.get("preview_result") or {}).get("application_uuid", "")
                    if _coolify_app_uuid:
                        from integrations import coolify as _coolify  # noqa: PLC0415
                        _logs = await _coolify.get_application_logs(_coolify_app_uuid, lines=80)
                        if _logs:
                            preview_container_logs = _logs[-1500:]
                            print(
                                f"[pipeline] preview container logs (tail) for diagnosis:\n"
                                f"{preview_container_logs}",
                                flush=True,
                            )
                except Exception as _log_err:
                    print(
                        f"[pipeline] preview container log fetch failed: "
                        f"{type(_log_err).__name__}: {_log_err}",
                        flush=True,
                    )
        except Exception as _rc_err:
            print(
                f"[pipeline] reachability check crashed (continuing): "
                f"{type(_rc_err).__name__}: {_rc_err}",
                flush=True,
            )

    # ── 2026-05-08 Screenshot-into-the-loop: post-deploy verification ──
    # Founder pivot: the screenshot tool is the actual quality bar, not
    # static gates. After Coolify gives a working preview URL, run a
    # vision-LLM verification against the brand reference (when known).
    # Result is logged + attached to the result dict so the customer
    # message can include "looks like ✓ matches brand / ⚠ N issues".
    #
    # Skip when reachability already showed the URL doesn't serve —
    # the vision LLM would just see a 502 page and the diagnostic
    # info is already in `preview_unreachable_reason` + container logs.
    screenshot_summary: str = ""
    screenshot_visual: str = ""
    if (
        ok and preview_url
        and preview_reachable is not False  # skip on confirmed unreachable
        and os.getenv("SQ_POST_DEPLOY_SCREENSHOT", "true").lower() in {"1", "true", "yes"}
    ):
        try:
            from v2.tools.screenshot_tool import screenshot_url as _shot

            # Build brand_reference from session.data.design_grounding
            # (Phase 5.1 result). Without it the vision LLM still
            # describes what it sees, just without explicit comparison.
            _brand_ref = ""
            _grd = (session.get("data") or {}).get("design_grounding")
            if isinstance(_grd, dict):
                _grd_tokens = _grd.get("tokens") or {}
                _grd_colors = _grd_tokens.get("colors") or {}
                _grd_fonts = _grd_tokens.get("fonts") or []
                _grd_brand = _grd.get("brand_source_name") or "the project's brand"
                _color_line = ", ".join(
                    f"--{name}: {hex_}"
                    for name, hex_ in list(_grd_colors.items())[:8]
                ) or "(no canonical colors)"
                _font_line = ", ".join(_grd_fonts[:4]) or "(no canonical fonts)"
                _brand_ref = (
                    f"{_grd_brand} canonical tokens — "
                    f"colors: {_color_line}; fonts: {_font_line}. "
                    f"Flag any rendered color or font that diverges."
                )
            print(
                f"[pipeline] post-deploy screenshot: url={preview_url} "
                f"brand_ref={'set' if _brand_ref else 'none'}",
                flush=True,
            )
            screenshot_visual = await _shot(
                preview_url,
                route="/",
                brand_reference=_brand_ref or None,
            )
            screenshot_summary = (screenshot_visual or "")[:600]
            print(f"[pipeline] post-deploy screenshot result: {text_tag(screenshot_summary)}", flush=True)
        except Exception as _shot_err:
            print(
                f"[pipeline] post-deploy screenshot crashed (non-fatal): "
                f"{type(_shot_err).__name__}: {_shot_err}",
                flush=True,
            )

    return {
        "ok": ok,
        "milestone_id": mid,
        "project_name": pname,
        "pr_url": pr_url,
        "branch": branch,
        "commit_sha": commit_sha,
        "error": err,
        "files_changed": list(files_changed),
        "diff_stat": diff_stat,
        # Per-file diff for the finalize contract verifier (2026-06-12).
        "diff_per_file": result.get("diff_per_file") or {},
        "response_text": response_text,
        "rounds": rounds_total,
        "preview_url": preview_url,
        "tokens_in": int(tokens.get("input", 0) or 0) if isinstance(tokens, dict) else 0,
        "tokens_out": int(tokens.get("output", 0) or 0) if isinstance(tokens, dict) else 0,
        "serial_idx": idx + 1,
        "serial_total": total,
        "smoke_summary": smoke_summary,
        "smoke_ok": smoke_ok,
        # Vision-LLM analysis of the deployed preview (Phase: post-
        # deploy screenshot verification). Empty string when disabled,
        # no preview URL, or visit failed.
        "screenshot_visual": screenshot_visual,
        "screenshot_summary": screenshot_summary,
        # Post-deploy URL reachability (2026-05-08). When False, the
        # customer message MUST surface "preview not responding"
        # instead of claiming success. None when the check was
        # disabled or skipped.
        "preview_reachable": preview_reachable,
        "preview_http_status": preview_http_status,
        "preview_unreachable_reason": preview_unreachable_reason,
        "preview_container_logs": preview_container_logs,
    }


async def _execute_project_serial(
    *,
    session: dict, project_id: str, milestone_ids: list[str],
    wa_send: Callable,
) -> list[dict]:
    """Kick off the serial chain for a project.

    Runs todo 1, then parks the session in STATE_AWAITING_PREVIEW_APPROVAL
    so the user can review the preview. Subsequent todos are driven by
    on_preview_reply when the user approves or sends feedback.

    Returns an empty list — results are emitted to the session's rollup
    context via _finalize_serial_rollup when the last todo completes.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(project_id) or {}
    pname = project.get("name", project_id)

    executable, resolved = _serial_executable(milestone_ids, pname)

    # Send no_diff notices up front.
    for r in resolved:
        suffix = r.pop("_no_diff_suffix", "")
        if r.get("no_changes"):
            await _safe_wa_send(
                wa_send, phone,
                f"ℹ️ *{pname}* — no changes needed for this milestone{suffix}.",
                channel, chat_id,
            )
        elif not r.get("ok"):
            await _safe_wa_send(
                wa_send, phone,
                f"❌ *{pname}* — {r['error']}",
                channel, chat_id,
            )

    if not executable:
        # Nothing to execute — contribute resolved results to rollup.
        _accumulate_serial_results(sid, project_id, resolved)
        _check_serial_rollup(session, wa_send)
        return []

    total = len(executable)
    print(
        f"[spec_pipeline] serial execution project={project_id[:16]} ({pname}) "
        f"milestones={total} — park-and-resume after each preview",
        flush=True,
    )

    if total > 1:
        await _safe_wa_send(
            wa_send, phone,
            f"🔧 *{pname}* — {total} todos will run in series, "
            f"each with a preview for your approval before the next starts.",
            channel, chat_id,
        )

    # Store the pending chain in session data so on_preview_reply can resume it.
    # executable_ids: ordered list of milestone IDs still to run
    # completed_results: results accumulated so far (from resolved + done todos)
    session_manager.update(sid, data={
        "serial_chain": {
            project_id: {
                "executable_ids": [m for m, _ in executable],
                "todo_idx": 0,
                "prev_branch": "",
                "total": total,
                "completed_results": resolved,
                "parked_at": time.time(),
            }
        }
    })

    # Run todo 0 immediately.
    mid, ms = executable[0]
    is_last = (total == 1)
    result = await _run_one_serial_todo(
        session=session, project_id=project_id,
        mid=mid, ms=ms, idx=0, total=total,
        prev_branch="", is_last=is_last, feedback="",
        wa_send=wa_send,
    )

    await _after_todo_result(
        session=session, project_id=project_id,
        result=result, mid=mid, idx=0,
        executable=executable, is_last=is_last,
        wa_send=wa_send,
    )

    return []


async def _after_todo_result(
    *,
    session: dict,
    project_id: str,
    result: dict,
    mid: str,
    idx: int,
    executable: list[tuple[str, dict]],
    is_last: bool,
    wa_send: Callable,
) -> None:
    """Handle the result of one serial todo — either park for preview
    approval or mark chain failed and trigger rollup."""
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(project_id) or {}
    pname = project.get("name", project_id)
    total = len(executable)

    if not result.get("ok"):
        err = result.get("error", "unknown error")
        # A failed todo is a TODO TO FIX, not a decision point. The
        # system has the error + stderr + the codebase — it must
        # AUTO-RETRY the milestone with that context as additional
        # feedback. The customer is only pulled in AFTER the auto-fix
        # loop exhausts its budget.
        #
        # Loop semantics:
        #   * Up to auto-fix-retries attempts (default 3) per
        #     (project_id, todo_idx). Counter persists on session.data.
        #   * Each retry feeds the prior error tail back to the
        #     executor as `feedback="Previous attempt failed: <err>\n
        #     <stderr>"` so analyzer + planner + executor see the
        #     failure context and can adjust (encode the file,
        #     exclude an asset, fix the path, etc).
        #   * Base branch stays the same across retries — the
        #     last-good-branch the failed todo originally started from.
        #   * After every retry the result re-enters _after_todo_result
        #     so success and failure flow through the same handler.
        #     Below-budget retries keep going; at-budget escalates to
        #     the customer.
        _accumulate_serial_results(sid, project_id, [result])

        _stderr_tail = (result.get("preview_stderr_tail") or "")[:2500]
        title = (executable[idx][1].get("original_text", "")
                 or f"todo {idx + 1}").strip()[:80]

        # Last-good branch — base for retries AND eventual escalation.
        _last_good_branch = ""
        _sd_now: dict = {}
        try:
            _sess_now = session_manager.get_session_by_id(sid) or {}
            _sd_now = _sess_now.get("data") or {}
            _prior = (_sd_now.get("serial_results") or {}).get(project_id, [])
            for r in reversed(_prior):
                if r.get("ok") and r.get("branch"):
                    _last_good_branch = r["branch"]
                    break
        except Exception:
            pass
        _retry_key = f"{project_id}:{idx}"
        try:
            _retries_so_far = int(
                ((_sd_now.get("auto_fix_retries") or {}).get(_retry_key) or 0)
            )
        except Exception:
            _retries_so_far = 0

        if _retries_so_far < 3:
            attempt_n = _retries_so_far + 1
            await _safe_wa_send(wa_send, phone, _progress.say(
                session, "attempt_failed", pname=pname, idx=idx, total=total, attempt=attempt_n,
                of=3 + 1, title=title, err=err, tail=_stderr_tail or ""), channel, chat_id)

            # Persist the bumped counter BEFORE the retry so a
            # mid-flight crash doesn't double-count, and a resumer
            # pickup from DB sees the right number.
            _new_counts = dict((_sd_now.get("auto_fix_retries") or {}))
            _new_counts[_retry_key] = attempt_n
            session_manager.update(sid, data={"auto_fix_retries": _new_counts})

            _auto_feedback = (
                f"This is auto-retry attempt {attempt_n}/{3 + 1} "
                f"after the previous attempt failed.\n\n"
                f"PREVIOUS FAILURE:\n{err}\n\n"
                + (f"BUILDER OUTPUT (tail):\n{_stderr_tail}\n" if _stderr_tail else "")
                + "\nDiagnose and fix the underlying cause. Make the smallest "
                "change that lets the build succeed. If the failure is in a "
                "file you didn't change (e.g. a pre-existing asset), update "
                "the build config (angular.json assets, .dockerignore, "
                "tsconfig exclude, etc.) to handle it cleanly rather than "
                "rewriting the file."
            )

            try:
                is_last_local = (idx == total - 1)
                # `ms` is not a parameter of _after_todo_result. Pull
                # the milestone dict from `executable[idx]` (tuples are
                # (mid, ms_dict) — see _serial_executable).
                _ms_for_retry = executable[idx][1]
                _retry_result = await _run_one_serial_todo(
                    session=session, project_id=project_id,
                    mid=mid, ms=_ms_for_retry, idx=idx, total=total,
                    prev_branch=_last_good_branch,
                    is_last=is_last_local,
                    feedback=_auto_feedback,
                    wa_send=wa_send,
                )
                # Recurse — same handler. On success the success path
                # advances the chain. On failure this branch fires
                # again with the counter incremented, until exhausted.
                await _after_todo_result(
                    session=session, project_id=project_id,
                    result=_retry_result, mid=mid, idx=idx,
                    executable=executable, is_last=is_last_local,
                    wa_send=wa_send,
                )
                return
            except Exception as _retry_err:
                _log.warning(
                    "spec_pipeline.auto_fix_retry_dispatch_failed",
                    sid=sid[:12], idx=idx, error=str(_retry_err)[:200],
                )
                # Fall through to the customer-escalation block below.

        # ── Auto-fix exhausted — escalate to customer ──────────────
        next_title = ""
        if idx + 1 < total:
            next_title = (executable[idx + 1][1].get("original_text", "")
                          or f"todo {idx + 2}").strip()[:50]

        _human = _progress.say(session, "retries_exhausted", pname=pname, idx=idx, total=total,
                               attempts=3 + 1, title=title, err=err, tail=_stderr_tail or "",
                               next_title=next_title, base=_last_good_branch or "main")

        session_manager.update(sid, data={
            "serial_chain": {
                project_id: {
                    "todo_idx":            idx + 1,
                    "prev_branch":         _last_good_branch,
                    "parked_at":           time.time(),
                    "failure_pending":     True,
                    "failure_retry_idx":   idx,
                }
            }
        })
        session_manager.update(sid, state=STATE_AWAITING_PREVIEW_APPROVAL)
        await _safe_wa_send(wa_send, phone, _human, channel, chat_id)
        return

    branch = result.get("branch", "")
    preview_url = result.get("preview_url", "")

    if is_last:
        # ── Preview-gate path: park before opening PR ──────────────
        # When SQ_PREVIEW_GATE_BEFORE_PR is on, the executor pushed
        # the branch but did NOT open a PR. We park here, send the
        # preview URL + diff summary to the customer, and wait for
        # their ✅ before calling _open_pr_after_final_approval.
        # On ❌ feedback we re-run THIS todo on the same branch,
        # rebuild preview, and re-park.
        if preview_gate_before_pr_enabled():
            # Mark milestone "complete" pending PR — branch is pushed
            # and code is ready, but PR opens after customer approval.
            _ms_row = update_milestone_status(
                mid, status="complete",
                pr_url="", pr_branch=branch,
                commit_sha=result.get("commit_sha", ""),
                error="",
            )
            _accumulate_serial_results(sid, project_id, [result])

            # Save chain state with final-approval marker so
            # on_preview_reply knows to call the PR-opener (not the
            # next-todo runner) when the customer says ✅.
            session_manager.update(sid, data={
                "serial_chain": {
                    project_id: {
                        "todo_idx":              idx + 1,
                        "prev_branch":           branch,
                        "parked_at":             time.time(),
                        "final_approval_pending": True,
                        "final_branch":          branch,
                        "final_mid":             mid,
                        "final_result":          {
                            "preview_url":   preview_url,
                            "commit_sha":    result.get("commit_sha", ""),
                            "diff_stat":     result.get("diff_stat", ""),
                            "files_changed": result.get("files_changed") or [],
                        },
                    }
                }
            })
            session_manager.update(sid, state=STATE_AWAITING_FINAL_PREVIEW_APPROVAL)

            _ref = ((_ms_row or {}).get("ref_code") or "").strip()
            _ref_tag = f"  _{_ref}_" if _ref else ""
            _files_n = len(result.get("files_changed") or [])
            _diff_stat = (result.get("diff_stat") or "").strip()
            _diff_line = f"\n📝 _{_diff_stat.splitlines()[-1][:120]}_" if _diff_stat else ""
            # 2026-05-09 — vision-LLM screenshot analysis is now an
            # INTERNAL agent quality tool only. Customer no longer
            # sees it (the agent uses screenshots during execution
            # to self-verify, not as a customer-facing summary).
            _shot_block = ""
            # Did the post-deploy reachability check pass? If we
            # explicitly verified the URL doesn't serve, surface that
            # to the customer instead of pretending the preview works.
            _reachable = result.get("preview_reachable")
            _http_status = result.get("preview_http_status")
            _unreach_reason = (result.get("preview_unreachable_reason") or "").strip()
            _container_logs = (result.get("preview_container_logs") or "").strip()
            if preview_url and _reachable is False:
                # Preview built + deployed but the URL doesn't respond.
                # Most often: app binding to 127.0.0.1 / wrong port /
                # crashing on startup. Customer needs to see this
                # explicitly — clicking a "✅ ready" link to a 502 page
                # is worse than seeing the failure described.
                _logs_block = ""
                if _container_logs:
                    _logs_block = (
                        "\n\n_Container logs (tail):_\n```\n"
                        + _container_logs[-800:]
                        + "\n```"
                    )
                _status_line = f"HTTP {_http_status}" if _http_status else "no response"
                msg = (
                    f"⚠️ *{pname}*{_ref_tag} — code changes shipped, "
                    f"but the preview URL isn't responding ({_status_line}).\n\n"
                    f"🔗 URL (currently broken): {preview_url}{_diff_line}\n\n"
                    f"_{_unreach_reason}_{_logs_block}\n\n"
                    f"_{_files_n} file(s) changed across {total} todo(s) — "
                    f"PR is ready, but the running app needs a fix to be "
                    f"reachable._\n\n"
                    f"Reply *✅* to open the PR anyway (you can fix the "
                    f"server-config issue separately), send feedback to "
                    f"have me debug the bind/port issue, or *❌* to cancel."
                )
            elif preview_url:
                msg = (
                    f"🎨 *{pname}*{_ref_tag} — your changes are ready to review!\n\n"
                    f"🔗 Preview: {preview_url}{_diff_line}{_shot_block}\n\n"
                    f"_{_files_n} file(s) changed across {total} todo(s)._\n\n"
                    f"Reply *✅* to open the PR (you'll be billed only on approval), "
                    f"or send feedback and I'll revise."
                )
            else:
                msg = (
                    f"🎨 *{pname}*{_ref_tag} — changes ready on branch `{branch}`{_diff_line}\n\n"
                    f"_(No preview built — backend-only or preview disabled.)_\n\n"
                    f"_{_files_n} file(s) changed across {total} todo(s)._\n\n"
                    f"Reply *✅* to open the PR, or send feedback to revise."
                )
            await _safe_wa_send(wa_send, phone, msg, channel, chat_id)
            return

        # ── Legacy path: PR was opened by the executor ─────────────
        # Chain complete — mark completed, accumulate, trigger rollup.
        pr_url = result.get("pr_url", "")
        update_milestone_status(
            mid, status="complete",
            pr_url=pr_url, pr_branch=branch,
            commit_sha=result.get("commit_sha", ""),
            error="",
        )
        _accumulate_serial_results(sid, project_id, [result])
        if pr_url:
            await _safe_wa_send(
                wa_send, phone,
                f"✅ *{pname}* — all {total} todo(s) done\nPR: {pr_url}",
                channel, chat_id,
            )
        _check_serial_rollup(session, wa_send)
        return

    # Intermediate todo succeeded — update chain state and park.
    _ms_row = update_milestone_status(
        mid, status="complete",
        pr_url="", pr_branch=branch,
        commit_sha=result.get("commit_sha", ""),
        error="",
    )
    _accumulate_serial_results(sid, project_id, [result])

    # Update chain cursor in session data.
    session_manager.update(sid, data={
        "serial_chain": {
            project_id: {
                "todo_idx": idx + 1,
                "prev_branch": branch,
                "parked_at": time.time(),
            }
        }
    })

    # Park session — next message from user routes to on_preview_reply.
    session_manager.update(sid, state=STATE_AWAITING_PREVIEW_APPROVAL)

    title = executable[idx][1].get("original_text", "") or f"Todo {idx + 1}"
    next_title = executable[idx + 1][1].get("original_text", "") or f"Todo {idx + 2}"

    # Pull the milestone ref_code (S-XXX.M3) into the customer message
    # so they have a stable handle for the next-step commands. Falls
    # back to no tag if ref_code wasn't generated (legacy milestones).
    _ref = ((_ms_row or {}).get("ref_code") or "").strip()
    _ref_tag = f"  _{_ref}_" if _ref else ""
    msg = _progress.say(session, "todo_done_preview", pname=pname, ref_tag=_ref_tag, idx=idx, total=total,
                        title=title, next_title=next_title, preview_url=preview_url, branch=branch)
    await _safe_wa_send(wa_send, phone, msg, channel, chat_id)


# ─────────────────────────────────────────────────────────────────────
# Final-approval PR opener — runs ONLY when SQ_PREVIEW_GATE_BEFORE_PR
# is on and the customer has just ✅'d the final preview message.
# ─────────────────────────────────────────────────────────────────────


def _pr_provenance(
    session: dict, milestone_ids: "list[str] | None" = None,
) -> "tuple[str, str]":
    """(requested_by_name, original_task) for the PR body.

    Name resolves from the spec owner's phone → users.name/email and NEVER
    returns the raw phone (the PR-body renderer also scrubs PII as a second
    line of defense). original_task prefers the spec's `user_message`, then
    the milestone's `original_text`. Both are best-effort — '' on any
    failure. Never raises.
    """
    name, task = "", ""
    phone = (session.get("phone") or session.get("owner_phone") or "").strip()
    sid = (session.get("id") or "").strip()
    try:
        from db import get_user_by_phone
        u = get_user_by_phone(phone, tenant_id=(session.get("tenant_id") or "").strip()) if phone else None
        if u:
            name = (u.get("name") or u.get("email") or "").strip()
    except Exception as e:
        print(f"[spec_pipeline] provenance name lookup failed: {e}", flush=True)
    try:
        from v2.spec import list_specs_for_session
        for sp in (list_specs_for_session(sid) if sid else []) or []:
            t = (sp.get("user_message") or "").strip()
            if t:
                task = t
                break
    except Exception as e:
        print(f"[spec_pipeline] provenance spec lookup failed: {e}", flush=True)
    if not task:
        try:
            from v2.spec import get_milestone
            for _m in milestone_ids or []:
                ms = get_milestone(_m) if _m else None
                t = ((ms or {}).get("original_text") or "").strip()
                if t:
                    task = t
                    break
        except Exception as e:
            print(f"[spec_pipeline] provenance milestone lookup failed: {e}", flush=True)
    return name, task


async def _open_pr_after_final_approval(
    *,
    session: dict,
    project_id: str,
    project: dict,
    mid: str,
    branch: str,
    final_result: dict,
    spec_title: str = "",
    milestone_ids: "list[str] | None" = None,
) -> tuple[str, str]:
    """Open (or flip-to-ready) the PR for a chain whose customer just
    approved the final preview. Tries the pr_lifecycle path first
    (idempotent draft → ready), falls back to the legacy
    `claude_runner._create_pr` POST when lifecycle is unavailable.

    Returns: (pr_url, error). On success error is "".
    """
    repo_full = _project_repo_slug(project)
    if not repo_full:
        return "", f"no github repo configured for project {project_id}"

    # Resolve a fresh installation token for the PR-open API call.
    try:
        from identity.github_token import get_github_token_for_repo
        github_token = get_github_token_for_repo(repo_full) or ""
    except Exception as e:
        github_token = ""
        print(f"[spec_pipeline] token fetch failed for {repo_full}: {e}", flush=True)

    files_changed = final_result.get("files_changed") or []
    preview_url = (final_result.get("preview_url") or "").strip()

    # ── Empty-repo "no base branch" guard ──────────
    # A brand-new/empty repo's ONLY branch is the one we just built on, so the
    # resolved default branch == head → GitHub 422 "No commits between X and X"
    # forever (prod Example-Academy/superagent 2026-10-17). Detect it from a
    # LIVE default-branch read, skip the doomed POST, and let the caller surface
    # honestly + park for auto-open once the customer adds a base branch. When a
    # PR is already open for this branch, reuse it. See v2.orchestration.pr_base_guard.
    _guard_base = None
    try:
        from v2.orchestration.pr_base_guard import (  # noqa: PLC0415
            check_pr_base as _check_pr_base,
        )
        from v2.orchestration.pr_base_guard import (
            no_base_branch_error as _no_base_err,
        )
        if github_token:
            _g = await _check_pr_base(repo_full, branch, github_token)
            if _g.get("existing_pr_url"):
                return _g["existing_pr_url"], ""
            if _g.get("blocked"):
                return "", _no_base_err(repo_full, branch)
            _guard_base = _g.get("base")
    except Exception as _g_err:  # noqa: BLE001
        print(f"[spec_pipeline] no-base guard skipped: {_g_err}", flush=True)

    title = (spec_title or project.get("name") or "Squad update")[:70]

    from v2 import thread_followup as _tfu  # follow-up on the request's OPEN PR → comment, keep its title/body
    if _fu_url := await _tfu.before_pr_open(session, project_id, branch, repo_full, github_token, files_changed):
        return _fu_url, ""
    _req_name, _orig_task = _pr_provenance(session, milestone_ids or [mid])
    try:
        from v2.orchestration.pr_title_clean import title_for as _title_for  # pr-title-clean
        _pr_title = _tfu.linked_title(session, project_id, await _title_for(session, title, project.get("name") or "", milestone_ids or [mid], request=_orig_task))
    except Exception:
        _pr_title = title

    try:
        from pr_lifecycle import mark_ready_for_review as _prl_ready
        from pr_lifecycle import open_or_update_draft_pr as _prl_open
        from pr_lifecycle import render_pr_body as _prl_body
        from pr_lifecycle.pr import resolve_default_branch as _prl_default_branch
        from v2.orchestration import pr_ready_gate as _pr_ready_gate  # noqa: PLC0415 — ready only when the gate passes
        # 2026-05-18 (Apple Pay root cause): was hardcoded "main"; wrong
        # default branch → GitHub 422 → no PR → session parked forever.
        # Resolve the ACTUAL default via GitHub API (cached per-repo). Reuse the
        # fresh base the no-base guard already resolved, when it ran.
        _default_base = _stacked_pr_base(session, repo_full) or _guard_base \
            or await _prl_default_branch(repo_full, github_token)
        # PR body is DEVELOPER-facing: the plan's structured machine_plan (per-file changes + reasons, acceptance criteria, risk, tests).
        # The customer's plain-language `customer_summary` stays in the
        # Slack/WhatsApp channel only (see `_format_final_summary`). No
        # phone / no "triggered by": a PR body must not carry customer PII.
        _brief_ids = [m for m in (milestone_ids or [mid]) if m]
        from v2.orchestration import pr_body_truth as _pbt  # noqa: PLC0415 — howtouse 2026-11-10
        from v2.orchestration import pr_how_to_use as _hwu
        _cmp = await _pbt.compare(repo_full, _default_base, branch, github_token)
        files_changed = _pbt.pr_files(files_changed, _cmp)   # the whole PR, not the last step
        # Pass the executor's REAL changed-file list so the PR body's
        # "Files changed" reflects what was actually committed, not the
        # planner's plan (which under-counts / can be empty — PR #98).
        _change_summary = _milestone_technical_brief(
            _brief_ids, actual_files_changed=files_changed,
        )
        # Z1 (flag `coverage_honesty`, OFF): checkbox per criterion, honest reasons.
        from v2.orchestration.coverage_honesty import append_pr_section as _cov_pr
        _change_summary = _cov_pr(_change_summary, session)
        # External-followups honesty: surface required-but-external steps
        # (infra/CDN/env/migration) so a half-fix never reads as done (SCORM).
        from v2.orchestration.followups_honesty import append_pr_section as _fu_pr
        _change_summary = _fu_pr(_change_summary, session)
        body = _prl_body(
            spec_title=title,
            spec_id=session.get("id", "") or "",
            change_summary=_change_summary,
            preview_url=preview_url,
            requested_by_name=_req_name,
            original_task=_orig_task,
            todos=[{
                "index":         0,
                "title":         title,
                "files_changed": len(files_changed),
                "commits":       1 if files_changed else 0,
                "status":        "approved",
            }],
            final=True,
            build_verified=_sgate.build_green_for_session(session, project_id),
            how_to_use=await _hwu.section_for_pr(session=session, repo_full=repo_full, branch=branch,
                                                 token=github_token, files=_cmp, milestone_ids=_brief_ids),
        )
        # Super-admin-requested sensitive deploy/CI files → loud reviewer warning (intake stamp).
        body = _tfu.linked_body(session, project_id, _sa_deploy.prepend_warning(body, _sa_deploy.pr_warning_for_session(session, files_changed)))  # noqa: E501
        body = __import__("v2.product_register", fromlist=["_"]).append_pr_note(body, _cmp, str(session.get("tenant_id") or ""))  # dialect product strings → reviewer finding (never raises) # noqa: E501
        pr_ref = await _prl_open(
            repo_full=repo_full,
            branch=branch,
            base=_default_base,
            title=_pr_title,
            body=body,
            spec_id=session.get("id", "") or "",
        )
        if pr_ref and (_mig_integrity.keep_draft_for_session(session, project_id) or not _pr_ready_gate.may_flip_at_open(session, project_id, tenant_id=str(session.get("tenant_id") or ""))):
            return pr_ref.url, ""   # migration-integrity-gate / draft until the gate passes
        if pr_ref:
            ok = await _prl_ready(repo_full=repo_full, pr_number=pr_ref.number)
            if not ok:
                print(
                    f"[spec_pipeline] mark_ready PR #{pr_ref.number} failed — "
                    f"PR opened as draft, customer approval recorded",
                    flush=True,
                )
            return pr_ref.url, ""
    except Exception as _prl_err:
        print(
            f"[spec_pipeline] pr_lifecycle path failed (falling back to legacy): "
            f"{_prl_err}",
            flush=True,
        )

    # Legacy fallback — direct POST to GitHub /pulls.
    if not github_token:
        return "", f"no GitHub token for {repo_full} — cannot open PR"
    try:
        from claude_runner import _create_pr
        from pr_lifecycle.pr import resolve_default_branch as _legacy_default_branch
        # Same fix as the pr_lifecycle path above — resolve actual default.
        # Reuse the no-base guard's fresh base when it ran.
        _legacy_base = _stacked_pr_base(session, repo_full) or _guard_base \
            or await _legacy_default_branch(repo_full, github_token)
        meta = {
            "title":       title,
            "description": "Approved by customer via Squad preview gate.",
            "preview_result": {"preview_url": preview_url} if preview_url else {},
            "project_name": project.get("name") or "",
            "requested_by_name": _req_name,
            "original_task": _orig_task,
            "superadmin_deploy_warning": _sa_deploy.pr_warning_for_session(session, files_changed),
        }
        pr_url = await _create_pr(
            repo_full=repo_full,
            branch=branch,
            task=_orig_task or title,
            files=files_changed,
            meta=meta,
            github_token=github_token,
            base_branch=_legacy_base,
        )
        if pr_url:
            return pr_url, ""
        return "", f"GitHub PR creation returned no URL for {repo_full}#{branch}"
    except Exception as e:
        return "", f"legacy PR-create failed: {type(e).__name__}: {e}"


def _stacked_pr_base(session: dict, repo_full: str) -> str:
    """2026-11-02 (initiatives/stack.py): a project step stacked on an unmerged PR
    opens its PR against that PR's branch ('' = the default branch)."""
    try:
        from initiatives import stack as _stack  # noqa: PLC0415
        return _stack.session_base_branch(session, repo_full)
    except Exception as _sb_err:  # noqa: BLE001
        _stack_log().warning("stacked_base_lookup_failed", error=str(_sb_err)[:200])
        return ""


def _stack_log():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.spec_pipeline.stack")


def _emit_billing_event_for_approved_pr(
    *,
    session: dict,
    project_id: str,
    mid: str,
    pr_url: str,
    files_changed: list,
) -> None:
    """Bill the PR that just opened — Option B ledger, idempotent per PR, never
    raises. (Was: import of billing.emit_pr_approved_event, which never existed;
    the swallowed ImportError left every pipeline PR unbilled — P0 2026-10-30.)"""
    from entitlements import settle_pipeline_pr  # noqa: PLC0415
    settle_pipeline_pr(session=session, project_id=project_id, pr_url=pr_url,
                       files_changed=files_changed, milestone_id=mid)


async def _handle_final_approval_reply(
    *,
    session: dict,
    project_id: str,
    chain: dict,
    intent: str,
    feedback: str,
    wa_send: Callable,
    channel: str,
    chat_id: str,
) -> str:
    """Customer reply while chain is parked at STATE_AWAITING_FINAL_PREVIEW_APPROVAL.

    Approved → open PR + bill + rollup.
    Feedback → re-run the last (parked) todo on the same final_branch,
              rebuild preview, re-park.
    Cancel   → mark milestone cancelled, rollup with cancelled status.
    """
    sid = session["id"]
    phone = session["phone"]
    final_branch: str = chain.get("final_branch") or chain.get("prev_branch") or ""
    final_mid: str = chain.get("final_mid") or ""
    final_result: dict = chain.get("final_result") or {}
    executable_ids: list[str] = chain.get("executable_ids") or []
    total: int = int(chain.get("total") or len(executable_ids))

    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(project_id) or {}
    pname = project.get("name", project_id)

    if intent == "cancel":
        # Mark the last milestone failed-cancelled and trigger rollup
        # so the customer sees a final-state message that matches the
        # other rollup paths.
        if final_mid:
            update_milestone_status(
                final_mid, status="failed", error="cancelled by user (final preview)",
            )
        # Clear the parked chain.
        session_manager.update(sid, data={
            "serial_chain": {project_id: {"final_approval_pending": False}}
        })
        session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)
        await _safe_wa_send(
            wa_send, phone,
            f"❌ *{pname}* — cancelled. The branch `{final_branch}` is "
            f"pushed but no PR was opened. Send a new request when ready.",
            channel, chat_id,
        )
        _check_serial_rollup(session, wa_send)
        return ""

    if intent == "feedback":
        # Re-run the LAST todo (the one we just parked on) on the same
        # branch with the customer's feedback. The next _after_todo_result
        # for is_last=True will re-build preview and re-park.
        last_idx = total - 1
        if last_idx < 0 or last_idx >= len(executable_ids):
            await _safe_wa_send(
                wa_send, phone,
                "⚠️ Could not locate the final todo to revise. The chain "
                "may have expired.",
                channel, chat_id,
            )
            session_manager.update(sid, state=STATE_FAILED)
            return ""
        mid = executable_ids[last_idx]
        ms = get_milestone(mid)
        if not ms:
            await _safe_wa_send(
                wa_send, phone,
                f"❌ Milestone {mid[:8]} vanished — cannot revise.",
                channel, chat_id,
            )
            session_manager.update(sid, state=STATE_FAILED)
            return ""

        # Clear the final-approval marker; the upcoming run will re-arm
        # it via _after_todo_result when it succeeds.
        session_manager.update(sid, data={
            "serial_chain": {
                project_id: {"final_approval_pending": False}
            }
        })
        session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)

        # Re-run on the SAME final_branch — this revises on top of the
        # already-pushed branch so the customer keeps the same URL +
        # history rather than a fresh branch per revision.
        executable = [(eid, get_milestone(eid) or {}) for eid in executable_ids]
        asyncio.create_task(_resume_serial_todo(
            session=session, project_id=project_id,
            mid=mid, ms=ms, idx=last_idx, total=total,
            executable_ids=executable_ids,
            prev_branch=final_branch,
            is_last=True,
            feedback=feedback,
            wa_send=wa_send,
        ))
        return f"🔄 Got it — revising {pname} with your feedback on the same preview..."

    # intent == "approved" — open the PR + bill + rollup.
    pr_url, err = await _open_pr_after_final_approval(
        session=session, project_id=project_id, project=project,
        mid=final_mid, branch=final_branch, final_result=final_result,
        spec_title=session.get("data", {}).get("spec_title", "") if isinstance(session.get("data"), dict) else "",
    )
    if not pr_url:
        # Empty-repo "no base branch" case: retrying is useless (the customer
        # must add a base branch in their repo first). Surface the honest,
        # actionable notice instead of "reply ✅ to retry".
        try:
            from v2.orchestration.pr_base_guard import (  # noqa: PLC0415
                customer_no_base_notice as _no_base_notice,
            )
            from v2.orchestration.pr_base_guard import (
                err_is_no_base as _err_is_no_base,
            )
            if _err_is_no_base(err):
                await _safe_wa_send(
                    wa_send, phone,
                    _no_base_notice(_project_repo_slug(project), final_branch),
                    channel, chat_id,
                )
                return ""
        except Exception as _nb_err:  # noqa: BLE001
            print(f"[spec_pipeline] no-base notice skipped: {_nb_err}", flush=True)
        # PR open failed. Tell the customer; leave the gate open so
        # they can retry by replying ✅ again. Do NOT fire billing.
        await _safe_wa_send(
            wa_send, phone,
            f"⚠️ *{pname}* — couldn't open the PR: {err}\n\n"
            f"Branch `{final_branch}` is pushed and ready. Reply *✅* "
            f"to retry, or contact support.",
            channel, chat_id,
        )
        return ""

    # Mark milestone with PR URL + accumulate + clear gate + bill.
    if final_mid:
        update_milestone_status(
            final_mid, status="complete",
            pr_url=pr_url, pr_branch=final_branch,
            commit_sha=final_result.get("commit_sha", ""),
            error="",
        )
    session_manager.update(sid, data={
        "serial_chain": {project_id: {"final_approval_pending": False}}
    })
    session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)

    _emit_billing_event_for_approved_pr(
        session=session, project_id=project_id, mid=final_mid,
        pr_url=pr_url, files_changed=final_result.get("files_changed") or [],
    )

    await _safe_wa_send(
        wa_send, phone,
        f"🎉 *{pname}* — PR opened: {pr_url}\n\n"
        f"_Approved by you. The change is now in review._",
        channel, chat_id,
    )
    _check_serial_rollup(session, wa_send)
    return ""


async def on_preview_reply(
    *,
    session: dict,
    text: str,
    wa_send: Callable,
    channel: str,
    chat_id: str,
) -> str:
    """Handle user reply while session is parked in STATE_AWAITING_PREVIEW_APPROVAL.

    Classifies the reply via LLM (any language):
      - approved → resume serial chain with next todo
      - feedback → re-run current todo on same branch with feedback
      - cancel   → abort chain, trigger rollup with cancelled status

    Routing: if the session is parked under the V2 per-todo pipeline
    (data["todo_pipeline_v2"] is set), dispatch to the v2 handler.
    Otherwise fall through to the legacy serial_chain logic below.
    """
    # V2 routing — must come BEFORE the legacy serial_chain read so a
    # v2-parked session never misroutes through the legacy path.
    _v2_data = (_session_data(session) or {}).get("todo_pipeline_v2") or {}
    if _v2_data.get("version") == "v2":
        from . import spec_pipeline_v2 as _v2  # noqa: PLC0415
        return await _v2.on_preview_reply_v2(
            session=session, text=text, wa_send=wa_send,
            channel=channel, chat_id=chat_id,
        )

    from v2.brain import classify_preview_reply

    sid = session["id"]
    phone = session["phone"]

    # Classify the reply.
    classification = await classify_preview_reply(text)
    intent = classification.get("intent", "feedback")
    feedback = classification.get("feedback", text) if intent == "feedback" else ""

    print(
        f"[spec_pipeline] preview_reply sid={sid[:8]} intent={intent!r} "
        f"feedback_chars={len(feedback)}",
        flush=True,
    )

    # Read current chain state from session data.
    data = _session_data(session)
    serial_chain = (data.get("serial_chain") or {})

    if not serial_chain:
        await _safe_wa_send(
            wa_send, phone,
            "⚠️ Could not find pending preview chain. The session may have expired.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_FAILED)
        return ""

    # Find the project with an active chain (there should only be one parked
    # at a time since projects run serially within this wait state).
    project_id = next(iter(serial_chain))
    chain = serial_chain[project_id]

    # ── Final-approval gate path ───────────────────────────────────
    # The chain has run all its todos; branch is pushed; preview was
    # built; we're parked waiting for the customer to ✅ before the
    # PR opens. Three intents to handle:
    #   approved → open PR, mark complete, fire billing, rollup
    #   feedback → re-run the LAST todo on the SAME branch, re-park
    #   cancel   → mark cancelled, rollup
    if chain.get("final_approval_pending"):
        return await _handle_final_approval_reply(
            session=session, project_id=project_id, chain=chain,
            intent=intent, feedback=feedback,
            wa_send=wa_send, channel=channel, chat_id=chat_id,
        )

    executable_ids: list[str] = chain.get("executable_ids") or []
    todo_idx: int = int(chain.get("todo_idx") or 0)
    prev_branch: str = chain.get("prev_branch") or ""
    total: int = int(chain.get("total") or len(executable_ids))

    # Failure-recovery context. The chain may have been parked here
    # because the previous todo FAILED (failure_pending=True). In
    # that case `todo_idx` already points at the NEXT todo (skip
    # target), and `failure_retry_idx` points at the failed one.
    # On intent=feedback we want the FAILED idx; on
    # approved/skip/cancel we want todo_idx.
    _failure_retry_idx_raw = chain.get("failure_retry_idx")
    _was_failure_recovery = bool(chain.get("failure_pending"))
    _failure_retry_idx: int | None = None
    if _failure_retry_idx_raw is not None:
        try:
            _failure_retry_idx = int(_failure_retry_idx_raw)
        except Exception:
            _failure_retry_idx = None

    # Determine the effective milestone index for THIS reply, based
    # on intent. Compute it BEFORE fetching mid/ms so the "vanished"
    # check + the empty-chain bailout both reason about the right
    # idx (the failure-on-last-todo edge case otherwise sets
    # todo_idx = total and bails out before we get a chance to
    # re-run the failed todo).
    effective_idx = todo_idx
    if intent == "feedback" and _failure_retry_idx is not None:
        effective_idx = _failure_retry_idx

    if effective_idx >= len(executable_ids) or effective_idx < 0:
        # No more todos to act on — chain is exhausted.
        session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)
        _check_serial_rollup(session, wa_send)
        return ""

    mid = executable_ids[effective_idx]
    ms = get_milestone(mid)
    if not ms:
        await _safe_wa_send(
            wa_send, phone,
            f"❌ Milestone {mid[:8]} vanished — cannot continue chain.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_FAILED)
        return ""

    all_projects = _load_projects_json("projects") or {}
    pname = (all_projects.get(project_id) or {}).get("name", project_id)

    if intent == "cancel":
        # Mark all remaining milestones cancelled.
        for _mid in executable_ids[todo_idx:]:
            update_milestone_status(_mid, status="failed", error="cancelled by user")
            _accumulate_serial_results(sid, project_id, [{
                "ok": False, "milestone_id": _mid, "project_name": pname,
                "pr_url": "", "branch": "", "error": "cancelled by user",
            }])
        await _safe_wa_send(
            wa_send, phone,
            f"❌ Cancelled. Remaining {len(executable_ids) - todo_idx} todo(s) skipped.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)
        _check_serial_rollup(session, wa_send)
        return ""

    # approved or feedback — run (or re-run) the appropriate todo.
    # Back to executing state while the run is in progress.
    # `effective_idx`, `mid`, `ms` were resolved upfront above with
    # failure-recovery awareness; we re-use them here.
    session_manager.update(sid, state=STATE_EXECUTING_PARALLEL)

    is_last = (effective_idx == len(executable_ids) - 1)

    # For feedback: re-run on the SAME base branch the failing/current
    # todo started from — `prev_branch` on the chain holds that.
    base_branch_for_run = prev_branch

    # Clear failure markers — once we've routed the customer's reply,
    # the chain is no longer in a "waiting on a failure decision"
    # state. If the re-run also fails, _after_todo_result re-arms
    # the same flags fresh.
    if _was_failure_recovery:
        session_manager.update(sid, data={
            "serial_chain": {
                project_id: {
                    "failure_pending":    False,
                    "failure_retry_idx":  None,
                }
            }
        })

    asyncio.create_task(_resume_serial_todo(
        session=session, project_id=project_id,
        mid=mid, ms=ms, idx=effective_idx, total=total,
        executable_ids=executable_ids,
        prev_branch=base_branch_for_run,
        is_last=is_last,
        feedback=feedback,
        wa_send=wa_send,
    ))

    return _progress.say(session, "preview_reply_ack", intent=intent,
                         failure_recovery=bool(_was_failure_recovery), idx=effective_idx, total=total)


async def _resume_serial_todo(
    *,
    session: dict,
    project_id: str,
    mid: str,
    ms: dict,
    idx: int,
    total: int,
    executable_ids: list[str],
    prev_branch: str,
    is_last: bool,
    feedback: str,
    wa_send: Callable,
) -> None:
    """Background task: run one todo and handle the result."""
    all_projects = _load_projects_json("projects") or {}
    executable = [(eid, get_milestone(eid) or {}) for eid in executable_ids]

    result = await _run_one_serial_todo(
        session=session, project_id=project_id,
        mid=mid, ms=ms, idx=idx, total=total,
        prev_branch=prev_branch, is_last=is_last,
        feedback=feedback, wa_send=wa_send,
    )

    await _after_todo_result(
        session=session, project_id=project_id,
        result=result, mid=mid, idx=idx,
        executable=executable, is_last=is_last,
        wa_send=wa_send,
    )


def _accumulate_serial_results(
    sid: str, project_id: str, new_results: list[dict],
) -> None:
    """Append results to the session's serial_chain completed_results."""
    try:
        from db import get_v2_session_by_id as _get_fresh
        _fresh = _get_fresh(sid) or {}
        _data = _fresh.get("data") or {}
        if isinstance(_data, str):
            try:
                _data = json.loads(_data)
            except Exception:
                _data = {}
        chain = (_data.get("serial_chain") or {}).get(project_id) or {}
        existing = list(chain.get("completed_results") or [])
        existing.extend(new_results)
        session_manager.update(sid, data={
            "serial_chain": {project_id: {"completed_results": existing}}
        })
    except Exception as e:
        print(f"[spec_pipeline] _accumulate_serial_results failed: {e}", flush=True)


def _check_serial_rollup(session: dict, wa_send: Callable) -> None:
    """Check if all project serial chains are done; if so trigger rollup."""
    asyncio.create_task(_async_check_serial_rollup(session, wa_send))


async def _async_check_serial_rollup(session: dict, wa_send: Callable) -> None:
    """Gather all serial chain results and emit final rollup if all done."""
    sid = session["id"]
    try:
        from db import get_v2_session_by_id as _get_fresh
        _fresh = _get_fresh(sid) or {}
        _data = _fresh.get("data") or {}
        if isinstance(_data, str):
            try:
                _data = json.loads(_data)
            except Exception:
                _data = {}

        # ── 2026-05-16 incident fix ─────────────────────────────────
        # Hard gate: refuse to render the rollup unless EVERY milestone
        # in this spec is terminal. The legacy serial_chain dict check
        # below has known holes (chains overwritten mid-flight, races
        # between _execute_project_serial init and _execute_and_rollup's
        # gather, recovery-spawned tasks). DB status is ground truth.
        spec_id_for_gate = _data.get("spec_id") or ""
        if spec_id_for_gate:
            try:
                from db import get_cursor as _gc  # noqa: PLC0415
                with _gc() as _cur:
                    _cur.execute(
                        """
                        SELECT m.id, m.status
                          FROM milestones m
                          JOIN todos t ON t.id = m.todo_id
                         WHERE t.spec_id = %s
                        """,
                        (spec_id_for_gate,),
                    )
                    _rows = _cur.fetchall()
                _MS_TERMINAL = {"complete", "failed", "cancelled", "skipped"}
                _pending = [
                    (r["id"], r["status"])
                    for r in (_rows or [])
                    if (r["status"] or "").lower() not in _MS_TERMINAL
                ]
                if _pending:
                    print(
                        f"[serial_rollup] REFUSED — spec={spec_id_for_gate[:14]} "
                        f"has {len(_pending)} non-terminal milestone(s) "
                        f"({[(mid[:14], st) for mid, st in _pending[:5]]}) — "
                        f"sid={sid[:12]} caller drove the pipeline here prematurely",
                        flush=True,
                    )
                    return
            except Exception as _gate_err:
                print(
                    f"[serial_rollup] DB gate check failed (proceeding "
                    f"unguarded): {_gate_err}",
                    flush=True,
                )

        serial_chain = _data.get("serial_chain") or {}
        if not serial_chain:
            return

        all_results: list[dict] = []
        for pid, chain in serial_chain.items():
            executable_ids = chain.get("executable_ids") or []
            completed = chain.get("completed_results") or []
            # Check if all executables are accounted for in completed.
            completed_mids = {r.get("milestone_id") for r in completed}
            all_done = all(eid in completed_mids for eid in executable_ids)
            if not all_done:
                # Still waiting on this project's chain.
                return
            all_results.extend(completed)

        # All chains done — emit rollup (reuse _execute_and_rollup's rollup logic).
        phone = session["phone"]
        channel = session.get("channel", "web") or "web"
        chat_id = session.get("chat_id", phone) or phone

        # Finalize completeness sweep (2026-06-23) — see _execute_and_rollup.
        # Env-gated OFF; re-runs any todo left incomplete mid-DAG before the
        # serial rollup finalizes. `spec` is loaded from session inside.
        try:
            _swept = await _retry_incomplete_before_finalize(
                session=session, wa_send=wa_send,
            )
            if _swept:
                print(
                    f"[spec_pipeline] serial finalize deferred for {sid[:12]} — "
                    f"re-dispatched {_swept} incomplete todo(s)",
                    flush=True,
                )
                return
        except Exception as _sweep_err:
            print(f"[spec_pipeline] serial finalize sweep skipped: {_sweep_err}", flush=True)

        try:
            msg = _format_final_summary(all_results)
            await _safe_wa_send(wa_send, phone, msg, channel, chat_id)
        except Exception as e:
            print(f"[spec_pipeline] serial rollup summary failed: {e}", flush=True)
            _ok = sum(1 for r in all_results if r.get("ok"))
            await _safe_wa_send(
                wa_send, phone,
                f"Execution finished — {_ok}/{len(all_results)} todo(s) succeeded.",
                channel, chat_id,
            )
        try:
            from ops_notify import notify_spec_finished
            await notify_spec_finished(spec_id_for_gate or "", all_results)
        except Exception as _ops_err:
            print(f"[spec_pipeline] ops notify (serial rollup) failed: {_ops_err}", flush=True)

        any_failure = any(
            (r.get("ok") is False) and (not r.get("no_changes"))
            for r in all_results
        )
        session_manager.update(
            sid,
            state=STATE_COMPLETED if not any_failure else "partial_success",
            data={"rollup_done": True, "rolled_up_at": time.time()},
        )
        # `update_spec` is already imported at module top from v2.spec
        # (line 52). The legacy `from db import update_spec` was wrong —
        # update_spec lives in v2.spec, not db. Use the existing import.
        update_spec(
            session.get("data", {}).get("spec_id") or "",
            state="completed" if not any_failure else "partial_success",
        )
    except Exception as e:
        print(f"[spec_pipeline] _async_check_serial_rollup failed: {e}", flush=True)


# ─────────────────────────────────────────────────────────────────────
# Same-project coalesced execution (LEGACY — kept for reference)
# ─────────────────────────────────────────────────────────────────────
#
# Problem this solves (2026-04-22 user report):
#   When a sprint-scope spec produced 5 todos all targeting Student
#   Portal, `_execute_and_rollup` fanned out 5 parallel
#   `_execute_milestone` tasks. Each cloned the same repo into its own
#   tmpdir, created its own branch, edited, pushed, and opened its own
#   PR. Result: 5 clones of the same repo, 5 PRs against the same
#   codebase that all touched overlapping files — guaranteed merge
#   conflicts when the user tried to ship them.
#
# Permanent fix (coalesce): group milestones by project_id. A group
# of size 1 still routes through `_execute_milestone` (legacy path).
# A group of size >1 routes through `_execute_project_group`, which
# coalesces the milestones' plans into a SINGLE executor task and
# produces ONE PR with ONE commit covering all of them. Every
# milestone row in the group gets updated with the same pr_url +
# status so the final rollup still shows a line per milestone — the
# user-facing granularity is preserved, only the git-side workflow
# collapses.
#
# Failure mode (ALL-OR-NOTHING):
#   - If the combined executor call succeeds, every milestone in the
#     group is marked `completed` with the same pr_url.
#   - If it fails, every milestone is marked `failed` with the same
#     error. There is NO partial-progress path — you do not get "3 of
#     5 landed, 2 failed" from this shape.
#   - no_diff milestones ARE exempt: they are filtered out BEFORE the
#     executor call, marked `completed` individually, and reported as
#     "no changes needed" regardless of whether the sibling group
#     succeeded or failed. no_diff is a terminal success that bypasses
#     execution entirely.
#
# What was considered and deferred (2026-04-22 directive was option
# 1A "partial progress", but a real partial-progress path requires
# per-milestone commits on a shared branch, which requires splitting
# `run_claude_code` into setup / run-on-worktree / finalize-and-push.
# That refactor was estimated at 4-6 hours and was deferred to keep
# this ship small. Track it with `grep "partial-progress TODO"`):
#   - per-milestone commits inside the group's branch
#   - per-milestone acceptance verification between commits
#   - bisect on build failure to surface the offending milestone
#   - true partial-progress PR (commits 1..N-1, N marked failed)
#
# Practical guidance: for 1-2 milestones per project the coalesce
# shape is solid. For 3+ milestones per project, the combined task
# approaches 30-50 KB of prompt — the executor may hit MAX_TOOL_ROUNDS
# (40) before finishing all N changes. If you see group failures where
# the response text looks truncated or only some milestones were
# touched, that is the signal that the deferred refactor is now worth
# the time.
#
# `# partial-progress TODO`


async def _execute_project_group(
    *,
    session: dict, project_id: str, milestone_ids: list[str],
    wa_send: Callable,
) -> list[dict]:
    """Execute N milestones that all target the same project via ONE
    executor call that produces ONE PR. Returns a list of per-milestone
    result dicts (one per input milestone_id, same shape as
    `_execute_milestone` returns) so the caller can flatten into the
    final rollup unchanged.
    """
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    all_projects = _load_projects_json("projects") or {}
    project = all_projects.get(project_id) or {}
    pname = project.get("name", project_id)

    # Load all milestone rows up front. Any that vanish get a standalone
    # failure result; we don't abort the whole group for one missing row.
    loaded: list[tuple[str, dict]] = []
    results: list[dict] = []
    for mid in milestone_ids:
        ms = get_milestone(mid)
        if not ms:
            results.append({
                "ok": False, "milestone_id": mid,
                "project_name": pname, "error": "milestone vanished",
            })
            continue
        loaded.append((mid, ms))

    # Partition into no_diff (already-decided success), empty_plan
    # (already-decided failure — planner didn't produce a plan), and
    # executable. Mirrors the edge-case handling in _execute_milestone
    # so both paths stay consistent.
    executable: list[tuple[str, dict]] = []
    for mid, ms in loaded:
        ms_data = ms.get("data") or {}
        if isinstance(ms_data, str):
            try:
                ms_data = json.loads(ms_data)
            except Exception:
                ms_data = {}
        no_diff_flag = bool(ms_data.get("no_diff"))
        no_diff_reason = (ms_data.get("no_diff_reason") or "").strip()
        plan_text = (ms.get("plan") or "").strip()

        if no_diff_flag:
            update_milestone_status(mid, status="complete")
            suffix = f" — {no_diff_reason}" if no_diff_reason else ""
            await _safe_wa_send(
                wa_send, phone,
                f"ℹ️ *{pname}* — no changes needed for this milestone{suffix}.",
                channel, chat_id,
            )
            results.append({
                "ok": True, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "no_changes": True, "error": "",
            })
            continue

        if not plan_text:
            err = "plan is empty and no NO_CHANGES_NEEDED marker — planner likely failed earlier"
            update_milestone_status(mid, status="failed", error=err)
            await _safe_wa_send(
                wa_send, phone,
                f"❌ *{pname}* — cannot execute: milestone has no plan.",
                channel, chat_id,
            )
            results.append({
                "ok": False, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "no_changes": False, "error": err,
            })
            continue

        executable.append((mid, ms))

    if not executable:
        # Everyone was no_diff or plan-empty. Results already populated.
        return results

    # Mark all executable milestones as executing up front so a crash
    # before the run_claude_code call still has a recorded state (the
    # finally-path further down guarantees terminal state).
    try:
        from v2.heartbeat import claim_milestone as _claim_ms
    except Exception:
        _claim_ms = None  # noqa: N806
    for mid, _ms in executable:
        update_milestone_status(mid, status="executing")
        if _claim_ms is not None:
            try:
                _claim_ms(mid)
            except Exception as _claim_err:
                print(f"[pipeline] claim_milestone({mid[:12]}) failed: {_claim_err}", flush=True)

    # Build the combined task. Each milestone contributes its own
    # analysis block + plan + acceptance check. Section headers are
    # numbered so the executor can reason about them as distinct units
    # inside one repo.
    parts: list[str] = [
        f"# Spec: {len(executable)} coordinated changes to *{pname}*",
        "",
        "The following milestones all target the same project and must "
        "be shipped together as ONE branch / ONE PR. Apply every change "
        "described below. Build the project locally before opening the "
        "PR. If the build fails, fix and retry.",
        "",
    ]
    # Collect expected_files across all milestones so the plan-completion
    # gate in run_claude_code enforces full coverage, not just one
    # milestone's files.
    combined_expected: list[str] = []
    # Pillar 2 — accumulate the structured machine_plan buckets across
    # every milestone in the group so the executor can verify all cited
    # modify/delete paths exist on disk before running.
    # Only the existence-checked buckets matter to the verifier.
    _combined_machine: dict = {"files_to_modify": [], "files_to_delete": []}
    for idx, (mid, ms) in enumerate(executable, 1):
        todo_id = ms.get("todo_id", "") or ""
        todo_analysis = _read_todo_analysis(todo_id)
        plan_text = (ms.get("plan") or "").strip()
        acceptance_check = _read_todo_acceptance_check(todo_id)
        title = ms.get("original_text", "") or ms.get("title", "") or f"Milestone {idx}"
        try:
            _grp_obj = _parse_plan_json(plan_text)
            _grp_mp = (_grp_obj or {}).get("machine_plan") or {}
            for _gk in ("files_to_modify", "files_to_delete"):
                _gv = _grp_mp.get(_gk) or []
                if isinstance(_gv, list):
                    _combined_machine[_gk].extend(_gv)
        except Exception:  # noqa: BLE001
            # Never let plan-parse failure break group assembly — the
            # verifier simply has fewer entries to check.
            pass

        parts += [
            f"## Milestone {idx} of {len(executable)}: {title.strip()}",
            "",
            "### Analysis",
            todo_analysis[:60000] if todo_analysis else "_(no analysis recorded)_",
            "",
            "### Plan",
            plan_text[:40000],
        ]
        if acceptance_check:
            parts += [
                "",
                "### Acceptance check (definition of done for this milestone)",
                acceptance_check[:20000],
            ]
        parts.append("")

        combined_expected.extend(_extract_plan_file_paths(plan_text))

    parts += [
        "---",
        "",
        "All milestones above are part of ONE PR. Make every change, "
        "build locally, and open a single PR with a descriptive title "
        "covering the coordinated work.",
    ]
    combined_task = "\n".join(parts)

    # Dedupe expected_files while preserving order.
    seen: set[str] = set()
    expected_files: list[str] = []
    for f in combined_expected:
        if f and f not in seen:
            seen.add(f)
            expected_files.append(f)

    print(
        f"[spec_pipeline] executing project group project={project_id[:16]} "
        f"({pname}) milestones={len(executable)} "
        f"expected_files={len(expected_files)}",
        flush=True,
    )

    if not _todo_reactions_enabled():
        await _safe_wa_send(
            wa_send, phone,
            f"🔧 Preparing *{pname}* — {len(executable)} coordinated milestones "
            f"will ship in one PR...",
            channel, chat_id,
        )

    on_event = _make_execution_callback(
        phone=phone, channel=channel, chat_id=chat_id,
        project_name=pname,
        tenant_id=session.get("tenant_id", "") or "",
        wa_send=wa_send,
    )

    # ── Single executor call for the whole group ───────────────────
    try:
        from claude_runner import run_claude_code
        result = await run_claude_code(
            task=combined_task,
            project_id=project_id,
            project=project,
            phone=phone,
            task_id=sid,
            on_event=on_event,
            expected_files=expected_files,
            # Pillar 2 — combined machine_plan across the whole group for
            # plan-vs-reality verification.
            plan_machine=_combined_machine,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        err = f"{type(e).__name__}: {str(e)[:300]}"
        for mid, _ms in executable:
            update_milestone_status(mid, status="failed", error=err)
            results.append({
                "ok": False, "milestone_id": mid, "project_name": pname,
                "pr_url": "", "branch": "", "error": err,
            })
        await _safe_wa_send(
            wa_send, phone,
            f"❌ *{pname}* — group execution crashed: {err}",
            channel, chat_id,
        )
        return results

    ok = bool(result.get("ok"))
    pr_url = (result.get("pr_url") or "").strip()
    branch = (result.get("branch") or "").strip()
    commit_sha = (result.get("commit_sha") or "").strip()
    err = (result.get("error") or "").strip()
    files_changed = result.get("files_changed") or []
    if not isinstance(files_changed, list):
        files_changed = []
    tokens = result.get("tokens") or {}
    rounds_total = int(tokens.get("rounds", 0) or 0) if isinstance(tokens, dict) else 0
    diff_stat = (result.get("diff_stat") or "").strip()
    response_text = (result.get("response") or "").strip()

    # ── 2026-05-16 incident fix: per-milestone attribution ──────────
    # Pre-fix: every milestone in the group inherited `ok=ok` and the
    # same `pr_url` — even ones whose plan files weren't touched. On
    # the Example 12-todo SCORM spec, 5 Backend v1 milestones got
    # packed into one executor call, the executor only edited 2 random
    # .csproj files, and all 5 milestones were credited with the PR
    # (and shown to the customer as 5 bare ❌ with no explanation in
    # the renderer that thought they had a PR but ok=False).
    #
    # Fix: cross-reference each milestone's plan files against the
    # executor's actual `files_changed`. A milestone is `ok=True` ONLY
    # IF (a) the executor succeeded overall AND (b) the executor
    # touched at least one file the milestone's plan required. The PR
    # url is still shared, but the OK flag and per-milestone error
    # now reflect actual coverage. Customer sees clearly which
    # milestones the coalesced PR did and didn't deliver.
    files_changed_set: set[str] = {str(f).strip() for f in files_changed if f}

    def _milestone_files(ms_row: dict) -> set[str]:
        """Plan files for ONE milestone (deduped, non-empty)."""
        plan_text = (ms_row.get("plan") or "").strip()
        return {
            str(f).strip()
            for f in _extract_plan_file_paths(plan_text)
            if f
        }

    per_ms_status: list[tuple[str, dict, bool, str]] = []
    for mid, ms_row in executable:
        ms_files = _milestone_files(ms_row)
        ms_covered = bool(ms_files & files_changed_set)
        if not ok:
            # Whole executor failed — every milestone fails with the
            # group-level reason.
            per_ms_status.append((mid, ms_row, False, err or "executor failed"))
        elif not pr_url:
            # Executor "ok" but no PR — same as above.
            per_ms_status.append((mid, ms_row, False, "no PR opened"))
        elif not ms_files:
            # Milestone's plan had no extractable files. We can't verify
            # coverage, so trust the executor's `ok` and inherit the PR.
            # (Research/no-edit milestones should be dropped at spec_gen
            # per fix #1; this branch is the safety net for legacy plans
            # whose file-path extraction returned nothing.)
            per_ms_status.append((mid, ms_row, True, ""))
        elif ms_covered:
            per_ms_status.append((mid, ms_row, True, ""))
        else:
            per_ms_status.append((
                mid, ms_row, False,
                f"coalesced executor did not touch any of this milestone's "
                f"planned files (planned: {', '.join(sorted(ms_files))[:240]}; "
                f"changed: {', '.join(sorted(files_changed_set))[:200] or 'none'})",
            ))

    for mid, _ms, ms_ok, ms_err in per_ms_status:
        update_milestone_status(
            mid,
            status="complete" if ms_ok else "failed",
            pr_url=pr_url if ms_ok else "",
            pr_branch=branch if ms_ok else "",
            commit_sha=commit_sha if ms_ok else "",
            error="" if ms_ok else ms_err,
        )

    # Send ONE group-level status message — but be honest about the
    # coverage split. If some milestones succeeded but some didn't,
    # say so explicitly.
    _n_ok = sum(1 for _, _, _ok, _ in per_ms_status if _ok)
    _n_fail = len(per_ms_status) - _n_ok
    if _n_ok and pr_url and _n_fail == 0:
        await _safe_wa_send(
            wa_send, phone,
            f"✅ *{pname}* — {_n_ok} milestones shipped together\nPR: {pr_url}",
            channel, chat_id,
        )
    elif _n_ok and pr_url and _n_fail:
        await _safe_wa_send(
            wa_send, phone,
            f"⚠️ *{pname}* — PR covers {_n_ok}/{len(per_ms_status)} "
            f"milestones; {_n_fail} need re-runs (their plan files weren't "
            f"touched by the coalesced executor).\nPR: {pr_url}",
            channel, chat_id,
        )
    elif err.startswith("plan_incomplete:"):
        await _safe_wa_send(
            wa_send, phone,
            f"❌ *{pname}* — plan incomplete, no PR opened. Files "
            f"the plan promised to edit but didn't: "
            f"{err[len('plan_incomplete:'):].strip()}",
            channel, chat_id,
        )
    else:
        await _safe_wa_send(
            wa_send, phone,
            f"❌ *{pname}* — {err or 'no PR opened'}",
            channel, chat_id,
        )

    # Emit per-milestone results with the per-milestone ok/err. PR url
    # is shared only when this milestone was actually covered, so
    # `_format_final_summary` can't render an uncovered milestone as
    # success.
    for mid, _ms, ms_ok, ms_err in per_ms_status:
        results.append({
            "ok": ms_ok,
            "milestone_id": mid,
            "project_name": pname,
            "pr_url": pr_url if ms_ok else "",
            "branch": branch if ms_ok else "",
            "error": ms_err,
            "files_changed": list(files_changed),
            "diff_stat": diff_stat,
            "response_text": response_text,
            "rounds": rounds_total,
            "tokens_in": int(tokens.get("input", 0) or 0) if isinstance(tokens, dict) else 0,
            "tokens_out": int(tokens.get("output", 0) or 0) if isinstance(tokens, dict) else 0,
            "group_size": len(executable),
            "group_project_id": project_id,
        })

    return results


# ─────────────────────────────────────────────────────────────────────
# Revise paths — re-run stage for picked points, keep state, repost batch
# ─────────────────────────────────────────────────────────────────────


async def on_analyses_revised(
    *,
    session: dict,
    spec: dict,
    revised_indices: list[int],
    feedback: str,
    wa_send: Callable,
) -> None:
    """User sent 📝 Revise on the analyses batch. Re-run the analyzer
    for the targeted todos with their feedback appended, update the
    persisted analyses, and re-post the batch so the user can approve
    the refreshed version."""
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    tenant_id = session.get("tenant_id", "") or ""

    data = _session_data(session)
    analyzed_ids = list((data.get("ctx") or {}).get("analyzed_todo_ids") or [])
    if not analyzed_ids:
        analyzed_ids = [t["id"] for t in list_todos_for_spec(spec["id"])
                        if (t.get("state") or "pending") not in ("cancelled", "skipped")]

    if revised_indices:
        revised_ids = [analyzed_ids[i - 1] for i in revised_indices
                       if 1 <= i <= len(analyzed_ids)]
    else:
        revised_ids = list(analyzed_ids)

    if not revised_ids:
        await _safe_wa_send(
            wa_send, phone,
            "No analyses selected to revise.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_TODOS_PENDING_APPROVAL)
        return

    session_manager.update(sid, state=STATE_ANALYZING_TODOS)
    await _safe_wa_send(
        wa_send, phone,
        f"🔁 Re-analyzing {len(revised_ids)} todo(s) with your feedback...",
        channel, chat_id,
    )

    all_projects = _load_projects_json("projects") or {}
    todos_by_id = {t["id"]: t for t in list_todos_for_spec(spec["id"])}
    revised_todos = [todos_by_id[tid] for tid in revised_ids if tid in todos_by_id]

    user_message = (spec.get("user_message") or "").strip()
    # The user's revise feedback is additional context on top of the
    # original message — combining both gives the analyzer full picture.
    combined_message = user_message
    if feedback:
        combined_message = (
            f"{user_message}\n\n"
            f"## User revise feedback (correction on the prior analysis)\n"
            f"{feedback.strip()}"
        ).strip()

    # SERIAL re-analyses — one revised todo at a time. Same founder
    # rule and same `_execute_sprint`-style progress + cancel-safe
    # pattern as the fresh-analysis arm above. Do NOT fan out with
    # asyncio.gather. A single crash still must NOT terminate the
    # rest (NO auto-kill of running tasks).
    from v2.orchestration.kill_registry import _is_session_active
    results: list[dict] = []
    _total = len(revised_todos)
    for _idx, _todo in enumerate(revised_todos):
        if not _is_session_active(sid):
            print(
                f"[spec_pipeline] session {sid[:12]} no longer active — "
                f"stopping serial re-analyses at {_idx}/{_total}",
                flush=True,
            )
            break

        _todo_title = (_todo.get("title") or _todo.get("description") or "").strip()
        _todo_title = _todo_title[:80] or f"todo {_idx + 1}"
        try:
            await _safe_wa_send(
                wa_send, phone,
                f"🔁 Re-analyzing {_idx + 1}/{_total}: *{_todo_title}*...",
                channel, chat_id,
            )
        except Exception:
            pass

        try:
            _res = await _reanalyze_todo(
                session=session, todo=_todo, all_projects=all_projects,
                tenant_id=tenant_id, feedback=feedback, wa_send=wa_send,
                user_message=combined_message,
            )
            results.append(_res)
            _ok = bool(_res.get("ok"))
            print(
                f"[spec_pipeline] re-analysis {_idx + 1}/{_total} "
                f"{'✅' if _ok else '❌'} todo={_res.get('todo_id', '?')[:12]}",
                flush=True,
            )
        except BaseException as _exc:
            _tid = _todo.get("id", f"todo_{_idx}")
            print(
                f"[spec_pipeline] _reanalyze_todo crashed {_idx + 1}/{_total} "
                f"todo={_tid}: {_exc!r}",
                flush=True,
            )
            results.append({
                "todo_id": _tid,
                "error": f"reanalysis_failed: {type(_exc).__name__}: {str(_exc)[:200]}",
                "summary": "Re-analysis crashed — other todos completed.",
            })

    for res in results:
        try:
            _write_todo_analysis(res["todo_id"], res)
        except Exception as e:
            print(f"[spec_pipeline] _write_todo_analysis (revise) failed: {e}", flush=True)

    # Re-emit the WHOLE batch so the user sees the updated ones alongside
    # any they didn't touch. Read every analyzed todo fresh from DB.
    # Bug #54: pre-fix a stale or missing analysis silently mixed into
    # the user-visible batch with no warning. Now we log each per-todo
    # read so we can spot any todo whose analysis didn't make it to DB.
    full_batch = []
    for tid in analyzed_ids:
        if tid not in todos_by_id:
            continue
        _td = todos_by_id[tid]
        _res = _read_persisted_todo_analysis(tid, _td)
        if not _res or not (_res.get("analysis") or _res.get("summary")):
            print(
                f"[spec_pipeline] WARN read-back empty analysis for todo "
                f"{tid[:16]} after revise — user may see stale/blank for it",
                flush=True,
            )
        full_batch.append({"todo": _td, "res": _res})
    todos_list = [x["todo"] for x in full_batch]
    results_list = [x["res"] for x in full_batch]

    session_manager.update(sid, state=STATE_TODOS_PENDING_APPROVAL)
    msg = _format_analyses_batch(
        todos_list, results_list,
        spec_ref=(spec.get("ref_code") or ""),
    )
    try:
        await wa_send(phone, msg, channel, chat_id)
        session_manager.mark_delivered(sid)
    except Exception as e:
        print(f"[spec_pipeline] analyses re-batch send failed: {e}", flush=True)


def _reroute_projects_from_feedback(
    *, todo: dict, feedback: str, all_projects: dict,
) -> list[str]:
    """Ask a lightweight LLM whether the user's revise feedback implies
    the todo should be routed to different project(s).

    Returns the updated project_ids list (or the current list if no
    change is warranted). The caller is responsible for persisting.

    Added 2026-04-22 after a user reported a 9-minute re-analysis that
    returned the identical output because the feedback "it's in
    B2bService not V1" only reached the analyzer as prose context —
    the todo's `project_ids` never changed, so the primary project
    stayed the same and the analyzer re-examined the same codebase.
    This step catches project-routing corrections BEFORE the
    expensive re-analysis runs.
    """
    current_ids = [p for p in (todo.get("project_ids") or []) if p]
    fb = (feedback or "").strip()
    if not fb or not all_projects:
        return current_ids

    # Build a compact project catalog for the router.
    catalog: list[str] = []
    for pid, p in (all_projects or {}).items():
        if not pid:
            continue
        name = (p or {}).get("name", pid)
        domains = ",".join(list((p or {}).get("domain_urls") or []))
        catalog.append(f"  {pid} | {name} | domains={domains or '-'}")
    catalog_str = "\n".join(catalog) or "  (no projects)"

    current_names = [
        (all_projects.get(p, {}) or {}).get("name", p) for p in current_ids
    ]

    system = (
        "You re-route a todo's project_ids based on the user's revise "
        "feedback. Output ONE JSON object, no prose:\n"
        "{\"action\": \"keep\" | \"update\", "
        "\"project_ids\": [\"<pid>\", ...], "
        "\"reason\": \"one sentence\"}\n\n"
        "Rules:\n"
        "1. Return action=\"keep\" and the ORIGINAL project_ids if the "
        "feedback does NOT mention a different project. Feedback like "
        "\"add a test\" or \"make the column sortable\" does NOT change "
        "routing.\n"
        "2. Return action=\"update\" only when the feedback explicitly "
        "names a project that differs from the current routing — "
        "examples: \"it's in X not Y\", \"this lives in X\", "
        "\"you should change X instead\", \"the API is on Y\".\n"
        "3. project_ids MUST be project IDs from the catalog below. "
        "Never invent IDs. If the user's named project doesn't appear "
        "in the catalog, return action=\"keep\".\n"
        "4. Preserve projects from the original list that are still "
        "relevant. Example: current=[Backend v1, Student Portal], "
        "feedback=\"the backend is B2bService not V1\" → "
        "new=[B2bService, Student Portal]."
    )
    user_prompt = (
        f"todo_description: {todo.get('description', '')[:400]}\n"
        f"acceptance: {todo.get('acceptance', '')[:200]}\n"
        f"current_project_ids: {current_ids}\n"
        f"current_project_names: {current_names}\n"
        f"user_feedback: {__import__('v2.owner_words', fromlist=['keep']).keep(fb, 800)}\n\n"
        f"workspace_projects:\n{catalog_str}\n\n"
        f"Return the JSON object."
    )
    try:
        from claude_runner import _get_litellm_model, model_out_limit
        from v2.brain import _llm_structured_call
        _rr_model, _ = _get_litellm_model("routing")
        result = _llm_structured_call(
            system_prompt=system, user_prompt=user_prompt,
            task_type="routing", max_tokens=model_out_limit(_rr_model),
        )
    except Exception as e:
        print(f"[spec_pipeline] project re-route LLM call failed: {e}", flush=True)
        return current_ids

    parsed = result.get("parsed") or {}
    action = (parsed.get("action") or "").strip().lower()
    if action != "update":
        return current_ids

    new_ids_raw = parsed.get("project_ids") or []
    if not isinstance(new_ids_raw, list):
        return current_ids
    new_ids = [p for p in new_ids_raw if isinstance(p, str) and p in all_projects]
    if not new_ids:
        return current_ids
    if new_ids == current_ids:
        return current_ids

    print(
        f"[spec_pipeline] todo {todo.get('id','')[:16]} re-routed by "
        f"feedback: {current_ids} → {new_ids} ({parsed.get('reason','')})",
        flush=True,
    )
    return new_ids


async def _reanalyze_todo(
    *,
    session: dict, todo: dict, all_projects: dict,
    tenant_id: str, feedback: str, wa_send: Callable,
    user_message: str = "",
) -> dict:
    """Same as _analyze_todo, but prepends the user's revise feedback
    to the task prompt so the analyzer steers accordingly. Also
    re-evaluates project_ids from the feedback before analysis — a
    feedback like "it's in B2bService not V1" MUST change the primary
    project, otherwise the analysis runs on the wrong codebase (2026-
    04-22 user report: "it's so stupid!" after a 9-minute re-analysis
    returned the identical output)."""
    # Step 0: re-route project_ids from the feedback if the user
    # named a different project. Persisted so downstream (milestone,
    # execution) sees the corrected routing.
    rerouted = _reroute_projects_from_feedback(
        todo=todo, feedback=feedback, all_projects=all_projects,
    )
    if rerouted != (todo.get("project_ids") or []):
        try:
            from v2.spec import update_todo as _update_todo
            _update_todo(todo["id"], project_ids=rerouted)
            todo = dict(todo)
            todo["project_ids"] = rerouted
        except Exception as e:
            print(f"[spec_pipeline] persist re-routed project_ids failed: {e}", flush=True)

    pid_list = [p for p in (todo.get("project_ids") or []) if p]
    primary_pid = pid_list[0] if pid_list else ""
    primary_project = all_projects.get(primary_pid) or {}

    other_project_names = [
        (all_projects.get(p, {}) or {}).get("name", p)
        for p in pid_list[1:]
    ]
    other_projects_full = [
        all_projects.get(p) or {} for p in pid_list[1:]
    ]
    context = _build_analyzer_context(
        user_message=user_message,
        primary_project=primary_project,
        other_project_names=other_project_names,
        other_projects=other_projects_full,
        tenant_id=session.get("tenant_id", "") or "",
        user_language=_get_user_language(session.get("phone", ""), session),
    )

    task_text = (
        f"{todo.get('description', '')}\n\n"
        f"Acceptance: {todo.get('acceptance', '')}\n\n"
        f"## Revise feedback (user wants this adjusted)\n"
        f"{(feedback or '').strip()}"
    ).strip()

    try:
        from v2.agents.unified import run_unified_analysis
        result = await run_unified_analysis(
            task=task_text,
            project_id=primary_pid,
            project=primary_project,
            context=context,
            tenant_id=tenant_id,
            session_id=session["id"],
        )
        return {
            "todo_id": todo["id"],
            "project_id": primary_pid,
            "project_name": primary_project.get("name", primary_pid),
            "all_project_ids": pid_list,
            "ok": result.ok,
            "analysis": result.analysis or "",
            "has_changes": result.has_changes,
            "error": result.error or "",
            "model": result.model or "",
            "rounds": result.rounds,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {
            "todo_id": todo["id"],
            "project_id": primary_pid,
            "project_name": primary_project.get("name", primary_pid),
            "all_project_ids": pid_list,
            "ok": False,
            "analysis": "",
            "has_changes": False,
            "error": f"{type(e).__name__}: {str(e)[:300]}",
            "model": "",
            "rounds": 0,
        }


async def on_plans_revised(
    *,
    session: dict,
    spec: dict,
    revised_indices: list[int],
    feedback: str,
    wa_send: Callable,
) -> None:
    """User sent 📝 Revise on the plans batch. Re-run the planner
    for the targeted milestones with feedback appended, update the
    persisted plans, and re-post the batch."""
    sid = session["id"]
    phone = session["phone"]
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone

    data = _session_data(session)
    planned_ids = list((data.get("ctx") or {}).get("planned_milestone_ids") or [])
    if not planned_ids:
        planned_ids = [m["id"] for m in list_milestones_for_spec(spec["id"])
                       if m.get("status") not in ("cancelled",)]

    if revised_indices:
        revised_ids = [planned_ids[i - 1] for i in revised_indices
                       if 1 <= i <= len(planned_ids)]
    else:
        revised_ids = list(planned_ids)
    # Revising a failed plan means re-running the planner for it —
    # that is the legitimate recovery path, so we do NOT filter out
    # status=failed here. The re-plan will either succeed (new plan
    # written, status→planning) or fail again (status stays failed).

    if not revised_ids:
        await _safe_wa_send(
            wa_send, phone,
            "No plans selected to revise.",
            channel, chat_id,
        )
        session_manager.update(sid, state=STATE_PLANS_PENDING_APPROVAL)
        return

    session_manager.update(sid, state=STATE_PLANNING_MILESTONES)
    await _safe_wa_send(
        wa_send, phone,
        f"🔁 Re-planning {len(revised_ids)} milestone(s) with your feedback...",
        channel, chat_id,
    )

    all_projects = _load_projects_json("projects") or {}
    # Map all planned milestones so we can rebuild the batch view.
    milestones_all = [get_milestone(mid) for mid in planned_ids]
    milestones_all = [m for m in milestones_all if m]
    todos_by_id = {t["id"]: t for t in list_todos_for_spec(spec["id"])}

    # Re-plan the targeted milestones.
    user_message = (spec.get("user_message") or "").strip()
    tasks = []
    revised_milestones: list[dict] = []
    for ms in milestones_all:
        if ms["id"] in revised_ids:
            todo = todos_by_id.get(ms.get("todo_id", "")) or {}
            project = all_projects.get(ms.get("project_id", "")) or {}
            revised_milestones.append(ms)
            tasks.append(_replan_milestone(
                session=session, milestone=ms, todo=todo,
                project=project, feedback=feedback, wa_send=wa_send,
                user_message=user_message,
            ))

    # return_exceptions=True so one crashed re-plan doesn't cancel
    # siblings. Founder rule: NO auto-kill of running tasks.
    raw_plan_results = await asyncio.gather(*tasks, return_exceptions=True)
    plan_results = []
    for idx, res in enumerate(raw_plan_results):
        if isinstance(res, BaseException):
            _ms = revised_milestones[idx] if idx < len(revised_milestones) else {}
            _mid = _ms.get("id", f"milestone_{idx}")
            print(
                f"[spec_pipeline] _replan_milestone crashed for {_mid}: {res!r}",
                flush=True,
            )
            plan_results.append({
                "milestone_id": _mid,
                "plan_text": "",
                "error": f"replan_crashed: {type(res).__name__}: {str(res)[:200]}",
                "blocked": True,
                "blocked_reason": "Re-plan crashed — see error above.",
            })
        else:
            plan_results.append(res)
    for res in plan_results:
        try:
            _write_milestone_plan(
                res["milestone_id"],
                res.get("plan_text", ""),
                res.get("error", ""),
                no_diff=bool(res.get("no_diff")),
                no_diff_reason=res.get("no_diff_reason", "") or "",
                ask_user=bool(res.get("ask_user")),
                ask_user_question=res.get("ask_user_question", "") or "",
                blocked=bool(res.get("blocked")),
                blocked_reason=res.get("blocked_reason", "") or "",
            )
        except Exception as e:
            print(f"[spec_pipeline] _write_milestone_plan (revise) failed: {e}", flush=True)

    # Rebuild the full batch for re-display. A milestone's current
    # shape is reconstructed from its persisted state so revised and
    # untouched entries are rendered consistently.
    refreshed = [get_milestone(mid) for mid in planned_ids]
    refreshed = [m for m in refreshed if m]
    plan_batch = []
    for m in refreshed:
        m_data = m.get("data") or {}
        if isinstance(m_data, str):
            try:
                m_data = json.loads(m_data)
            except Exception:
                m_data = {}
        plan_str = (m.get("plan") or "").strip()
        status = m.get("status") or ""
        no_diff_m = bool(m_data.get("no_diff"))
        ask_user_m = bool(m_data.get("ask_user"))
        blocked_m = bool(m_data.get("planner_blocked"))
        plan_err = m_data.get("plan_error", "") or ""
        # ok = there is a real plan OR an explicit no-diff marker OR
        # an ASK_USER marker (user hasn't answered yet, but the plan
        # stage didn't crash). status=failed trumps everything.
        ok = status != "failed" and (bool(plan_str) or no_diff_m or ask_user_m)
        plan_batch.append({
            "milestone_id": m["id"],
            "todo_id": m.get("todo_id", ""),
            "project_id": m.get("project_id", ""),
            "project_name": (all_projects.get(m.get("project_id", ""), {}) or {})
                .get("name", m.get("project_id", "")),
            "ok": ok,
            "plan_text": m.get("plan") or "",
            "no_diff": no_diff_m,
            "no_diff_reason": m_data.get("no_diff_reason", "") or "",
            "ask_user": ask_user_m,
            "ask_user_question": m_data.get("ask_user_question", "") or "",
            "blocked": blocked_m,
            "blocked_reason": m_data.get("blocked_reason", "") or "",
            "error": plan_err,
        })

    session_manager.update(sid, state=STATE_PLANS_PENDING_APPROVAL)
    msg = _format_plans_batch(
        plan_batch, refreshed, todos_by_id, all_projects,
        spec_ref=(spec.get("ref_code") or ""),
    )
    try:
        await wa_send(phone, msg, channel, chat_id)
        session_manager.mark_delivered(sid)
    except Exception as e:
        print(f"[spec_pipeline] plans re-batch send failed: {e}", flush=True)


async def _replan_milestone(
    *,
    session: dict, milestone: dict, todo: dict, project: dict,
    feedback: str, wa_send: Callable,
    user_message: str = "",
) -> dict:
    """Same as _plan_milestone, but prepends user's revise feedback."""
    todo_data = todo.get("data") or {}
    if isinstance(todo_data, str):
        try:
            todo_data = json.loads(todo_data)
        except Exception:
            todo_data = {}
    prior_analysis = (todo_data.get("analysis") or "")[:40000]
    pname = project.get("name", milestone.get("project_id", ""))

    combined_message = user_message
    if feedback:
        combined_message = (
            f"{user_message}\n\n"
            f"## User revise feedback (correction on the prior plan)\n"
            f"{feedback.strip()}"
        ).strip()
    replan_context = _build_analyzer_context(
        user_message=combined_message,
        primary_project=project,
        other_project_names=None,
        tenant_id=session.get("tenant_id", "") or milestone.get("tenant_id", "") or "",
        extra=(
            "## Prior analysis for this todo\n" + prior_analysis
            if prior_analysis else ""
        ),
        user_language=_get_user_language(session.get("phone", ""), session),
        require_acceptance_check=False,
    )

    task_text = (
        f"{todo.get('description', '')}\n\n"
        f"Project: {pname}\n\n"
        f"## Prior analysis\n"
        f"{prior_analysis}\n\n"
        f"## Revise feedback (user wants this adjusted)\n"
        f"{(feedback or '').strip()}\n\n"
        f"## Your task\n"
        f"Produce a REVISED plan with file-level diffs addressing the "
        f"feedback above. Keep diffs minimal. Respond with:\n"
        f"**Changes:**\n"
        f"File: `path/to/file.ext`\n"
        f"<diff block>\n\n"
        f"## Alternative responses (use ONLY when applicable)\n"
        f"- If this project genuinely needs no code changes, respond "
        f"with EXACTLY one line:\n"
        f"  `NO_CHANGES_NEEDED: <one-sentence reason>`\n"
        f"- If the feedback itself is ambiguous and you cannot pick "
        f"safely, respond with EXACTLY one line:\n"
        f"  `ASK_USER: <one-sentence question>`\n"
        f"- If prior analysis is still insufficient after feedback, "
        f"respond with EXACTLY one line:\n"
        f"  `BLOCKED: <one-sentence reason>`"
    )

    try:
        from v2.agents.unified import run_unified_analysis
        result = await run_unified_analysis(
            task=task_text,
            project_id=milestone.get("project_id", ""),
            project=project,
            context=replan_context,
            tenant_id=milestone.get("tenant_id", "") or "",
            session_id=session["id"],
            task_type="planning",  # match _plan_milestone — re-plan = planning tier
        )
        plan_text = result.analysis or ""
        marker = _detect_planner_marker(plan_text)

        no_diff = marker["no_diff"]
        no_diff_reason = marker["no_diff_reason"]
        ask_user = marker["ask_user"]
        ask_user_question = marker["ask_user_question"]
        blocked = marker["blocked"]
        blocked_reason = marker["blocked_reason"]

        if no_diff or ask_user or blocked:
            changes_text = ""
        else:
            changes_text = _extract_changes_section(plan_text) or plan_text

        ok_flag = result.ok
        err_str = result.error or ""
        if blocked:
            ok_flag = False
            err_str = blocked_reason or "planner emitted BLOCKED"
        elif ok_flag and not (no_diff or ask_user) and not changes_text.strip():
            ok_flag = False
            err_str = (
                "planner returned no actionable changes and no "
                "NO_CHANGES_NEEDED / ASK_USER / BLOCKED marker"
            )

        return {
            "milestone_id": milestone["id"],
            "todo_id": todo.get("id", ""),
            "project_id": milestone.get("project_id", ""),
            "project_name": pname,
            "ok": ok_flag,
            "plan_text": changes_text[:60000],
            "no_diff": no_diff,
            "no_diff_reason": no_diff_reason[:500],
            "ask_user": ask_user,
            "ask_user_question": ask_user_question[:_pp.QUESTION_MAX_CHARS],
            "blocked": blocked,
            "blocked_reason": blocked_reason[:_pp.QUESTION_MAX_CHARS],
            "error": err_str,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {
            "milestone_id": milestone["id"],
            "todo_id": todo.get("id", ""),
            "project_id": milestone.get("project_id", ""),
            "project_name": pname,
            "ok": False,
            "plan_text": "",
            "no_diff": False,
            "no_diff_reason": "",
            "ask_user": False,
            "ask_user_question": "",
            "blocked": False,
            "blocked_reason": "",
            "error": f"{type(e).__name__}: {str(e)[:300]}",
        }


def _read_persisted_todo_analysis(todo_id: str, todo: dict) -> dict:
    """Build a batch-result dict by reading todo.data (analysis stored
    there by _write_todo_analysis). Used when re-emitting the analyses
    batch after a revise so untouched entries keep their text."""
    d = todo.get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except Exception:
            d = {}
    # Best-effort: we don't rehydrate model/rounds from disk; batch
    # formatter only uses ok/analysis/error/project_name.
    return {
        "todo_id": todo_id,
        "project_id": d.get("analysis_primary_project_id", ""),
        "project_name": "",
        "ok": bool(d.get("analysis_ok", True)) if d.get("analysis") else False,
        "analysis": d.get("analysis", "") or "",
        "has_changes": True,
        "error": d.get("analysis_error", "") or "",
        "model": d.get("analysis_model", ""),
        "rounds": int(d.get("analysis_rounds", 0) or 0),
    }


# ─────────────────────────────────────────────────────────────────────
# Formatters for the batched-approval messages
# ─────────────────────────────────────────────────────────────────────


def _format_analyses_batch(
    todos: list[dict], results: list[dict],
    *, spec_ref: str = "",
) -> str:
    # Spec ref_code in the header gives the customer a handle to type
    # back at us — the analyses batch is the first place we ask them
    # to act on the spec, so it's the right place to expose the code.
    header = f"*Analyses ({len(results)})*"
    if spec_ref:
        header += f"  _{spec_ref}_"
    lines = [header, ""]
    for i, res in enumerate(results, 1):
        todo = todos[i - 1] if i - 1 < len(todos) else {}
        desc = _short(todo.get("description", ""), 80)
        pname = res.get("project_name", "")
        head = f"*{i}. {desc}* — {pname}"
        if not res.get("ok"):
            body = f"❌ Analyzer failed: {res.get('error', 'unknown')}"
        else:
            analysis_full = res.get("analysis", "") or ""
            # Show main analysis minus the acceptance-check section
            # (which we render separately below to highlight it).
            acc = _extract_acceptance_check(analysis_full)
            main = analysis_full
            if acc:
                idx = main.find(acc)
                if idx > 0:
                    main = main[:idx].rstrip()
            body = _short(main, 1000)
            if acc:
                body += "\n\n" + _short(acc, 600)
        lines.append(head)
        lines.append(body)
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("_Type `✅ 1,3` or `📝 2 <feedback>` to target specific analyses._")
    lines.append("")
    # Multi-line action block — each button on its own line so the
    # slack_formatter's multi-line detector picks them up as real
    # clickable buttons. Must be 2+ lines, no blank line between them,
    # and must be at the VERY END of the message.
    lines.append("✅ Approve All")
    lines.append("📝 Revise")
    lines.append("❌ Cancel")
    return "\n".join(lines)


def _format_plans_batch(
    plan_results: list[dict], milestones: list[dict],
    todos_by_id: dict, all_projects: dict,
    *, spec_ref: str = "",
) -> str:
    header = f"*Plans ({len(plan_results)})*"
    if spec_ref:
        header += f"  _{spec_ref}_"
    lines = [header, ""]
    for i, res in enumerate(plan_results, 1):
        ms = milestones[i - 1] if i - 1 < len(milestones) else {}
        todo = todos_by_id.get(ms.get("todo_id", "")) or {}
        desc = _short(todo.get("description", ""), 60)
        pname = res.get("project_name", "")
        # Per-row milestone code lets the customer reference a specific
        # plan when something needs to be redone — `/retry S-XXX.M2`.
        _seq = ms.get("spec_seq")
        _seq_tag = f"  _M{_seq}_" if _seq else ""
        head = f"*{i}. {desc}* — {pname}{_seq_tag}"
        if res.get("blocked"):
            # 🚫 Blocked — analysis insufficient, re-analyze or
            # revise with more context. Hard-failed, not approvable.
            reason = res.get("blocked_reason") or res.get("error", "no reason given")
            body = (
                f"🚫 Planner blocked: {reason}\n"
                f"_(skipped on approval — send a revision with the "
                f"missing context to include it)_"
            )
        elif res.get("ask_user"):
            # ❓ Pending user input — approvable after revise/answer.
            q = res.get("ask_user_question") or "planner needs clarification"
            body = (
                f"❓ Planner asks: {q}\n"
                f"_(answer via `📝 Revise {i} <your answer>`)_"
            )
        elif not res.get("ok"):
            body = (
                f"❌ Planner failed: {res.get('error', 'unknown')}\n"
                f"_(will be skipped on approval — it's logged "
                f"for review)_"
            )
        elif res.get("no_diff"):
            reason = res.get("no_diff_reason") or "no code changes needed"
            body = f"ℹ️ No changes needed — {reason}"
        else:
            # Render the customer-facing slice of the plan. With the
            # JSON plan contract (post-2026-05-04), the planner emits
            # three fields: machine_plan / executor_brief /
            # customer_summary. The customer should see customer_summary
            # plus the machine_plan files list — NOT the verbose
            # executor_brief or the raw JSON. Legacy markdown plans
            # (pre-contract or fallback) render as-is via _short.
            _raw_plan = res.get("plan_text", "") or ""
            _plan_obj = _parse_plan_json(_raw_plan)
            if _plan_obj is not None:
                summary = (_plan_obj.get("customer_summary") or "").strip()
                mp = _plan_obj.get("machine_plan") or {}
                file_lines: list[str] = []
                for entry in (mp.get("files_to_modify") or []):
                    if isinstance(entry, dict) and entry.get("path"):
                        line_hint = ""
                        ls, le = entry.get("line_start"), entry.get("line_end")
                        if ls and le and ls != le:
                            line_hint = f" (lines {ls}-{le})"
                        elif ls:
                            line_hint = f" (line {ls})"
                        why = (entry.get("reason") or "").strip()
                        file_lines.append(
                            f"  • `{entry['path']}`{line_hint}"
                            + (f" — {why}" if why else "")
                        )
                for entry in (mp.get("files_to_create") or []):
                    if isinstance(entry, dict) and entry.get("path"):
                        why = (entry.get("reason") or "").strip()
                        file_lines.append(
                            f"  • `{entry['path']}` (new)"
                            + (f" — {why}" if why else "")
                        )
                for entry in (mp.get("files_to_delete") or []):
                    if isinstance(entry, dict) and entry.get("path"):
                        file_lines.append(f"  • `{entry['path']}` (delete)")

                ac = mp.get("acceptance_criteria") or []
                ac_lines = [f"  ✓ {c}" for c in ac if isinstance(c, str)][:3]

                parts: list[str] = []
                if summary:
                    parts.append(summary)
                if file_lines:
                    parts.append("*Files:*")
                    parts.extend(file_lines[:6])
                    if len(file_lines) > 6:
                        parts.append(f"  …and {len(file_lines) - 6} more")
                if ac_lines:
                    parts.append("*Acceptance:*")
                    parts.extend(ac_lines)
                risk = mp.get("risk_level")
                if risk:
                    parts.append(f"_Risk: {risk}_")
                body = "\n".join(parts) if parts else "_(plan has no customer summary)_"
            else:
                # Legacy markdown plan or unparseable — show as-is.
                body = _short(_raw_plan, 1200)
        lines.append(head)
        lines.append(body)
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("_Type `✅ 1,3` or `📝 2 <feedback>` to target specific plans._")
    lines.append("")
    lines.append("✅ Approve All")
    lines.append("📝 Revise")
    lines.append("❌ Cancel")
    return "\n".join(lines)


def _milestone_customer_summary(milestone_id: str) -> str:
    """Return the plan's customer-facing summary for a milestone — the
    cause + the fix, written in the customer's own language by the
    planner (machine_plan `customer_summary` field). "" when there is
    no plan / no summary. Never raises."""
    if not milestone_id:
        return ""
    try:
        from v2.spec import get_milestone
        ms = get_milestone(milestone_id)
        if not ms:
            return ""
        plan_text = ms.get("plan") or ""
        plan_obj = _parse_plan_json(plan_text)
        if plan_obj is not None:
            return (plan_obj.get("customer_summary") or "").strip()
        # Plan stored but unparseable — usually planner output truncated
        # mid-string. Surface so we stop missing these silently (both the
        # customer "What was fixed" line AND the PR "What changed"
        # section drop when this happens). Spec e0688ced / ms_49ffd089,
        # 2026-05-30: DeepSeek v4-pro response cut at ~3700 out_tokens
        # mid-executor_brief, json.loads "Unterminated string".
        if plan_text.strip():
            _tail = plan_text.rstrip()[-60:]
            _ends_clean = plan_text.rstrip().endswith("}")
            print(
                f"[summary] plan unparseable for {milestone_id}: "
                f"len={len(plan_text)} ends_with_brace={_ends_clean} "
                f"tail={_tail!r}",
                flush=True,
            )
    except Exception as _e:  # noqa: BLE001
        print(f"[summary] customer_summary read failed: {_e}", flush=True)
    return ""


def _milestone_technical_brief(
    milestone_ids: list[str],
    actual_files_changed: Optional[list[str]] = None,
) -> str:
    """Render a developer-facing technical brief for a PR body. This is
    the DEVELOPER view (a reviewer reads it), distinct from
    `_milestone_customer_summary` which stays plain-language for the
    customer channel (Slack/WhatsApp).

    "Files changed" uses `actual_files_changed` (the executor's real
    diff) when provided — NOT the planner's `files_to_modify`, which is
    only the *plan* and routinely diverges from what was actually
    committed (2026-06-14: PR #98 showed 1 file when 4 changed because
    the brief rendered the planner plan, and the persisted plan was even
    empty). Reasons/acceptance/risk still come from the planner's
    `machine_plan`. The "How to verify" block was REMOVED — it rendered
    raw internal dev commands (`git diff --check`, `ng build`) verbatim,
    which are noise to a reviewer and meaningless to the customer; the
    PR diff + GitHub CI already show whether it builds.

    Deterministic, no LLM call, no customer PII. "" when no content is
    available (caller then renders no section). Never raises.
    """
    sections: list[str] = []
    # Real committed files (executor result), deduped, order-preserved.
    _actual_files: list[str] = []
    for _f in (actual_files_changed or []):
        _fp = (_f or "").strip() if isinstance(_f, str) else ""
        if _fp and _fp not in _actual_files:
            _actual_files.append(_fp)
    multi = len([m for m in (milestone_ids or []) if m]) > 1
    from v2.orchestration.pr_body_truth import step_heading as _step_heading  # noqa: PLC0415 — pr-step-titles
    for _n, mid in enumerate(milestone_ids or [], 1):
        if not mid:
            continue
        try:
            from v2.spec import get_milestone
            ms = get_milestone(mid)
            if not ms:
                continue
            plan_text = ms.get("plan") or ""
            plan_obj = _parse_plan_json(plan_text)
            if not plan_obj:
                # Same diagnostic the customer-summary path emits — keeps
                # truncated-plan failures visible on both surfaces. See
                # _milestone_customer_summary for the incident reference.
                if plan_text.strip():
                    _tail = plan_text.rstrip()[-60:]
                    _ends_clean = plan_text.rstrip().endswith("}")
                    print(
                        f"[summary] plan unparseable for {mid}: "
                        f"len={len(plan_text)} ends_with_brace={_ends_clean} "
                        f"tail={_tail!r}",
                        flush=True,
                    )
                continue
            mp = plan_obj.get("machine_plan") or {}
            if not isinstance(mp, dict):
                continue

            block: list[str] = []
            # Per-milestone heading only when the PR coalesces several.
            if multi:
                block += [_step_heading({**ms, "id": ms.get("id") or mid}, _n), ""]

            # Per-file CHANGE REASONS (the "why", from the planner) — kept
            # as an optional detail. The authoritative LIST of changed
            # files is rendered ONCE below from the executor's real diff,
            # not from this plan (the plan diverges / can be empty).
            change_lines: list[str] = []
            for f in (mp.get("files_to_modify") or []):
                if not isinstance(f, dict):
                    continue
                _p = (f.get("path") or "").strip()
                _why = (f.get("change_intent") or f.get("reason") or "").strip()
                if _p and _why:
                    change_lines.append(f"- `{_p}` — {_why}")
            for f in (mp.get("files_to_create") or []):
                if not isinstance(f, dict):
                    continue
                _p = (f.get("path") or "").strip()
                _why = (f.get("purpose") or f.get("reason") or "").strip()
                if _p and _why:
                    change_lines.append(f"- `{_p}` (new) — {_why}")
            for f in (mp.get("files_to_delete") or []):
                if not isinstance(f, dict):
                    continue
                _p = (f.get("path") or "").strip()
                _why = (f.get("reason") or "").strip()
                if _p and _why:
                    change_lines.append(f"- `{_p}` (removed) — {_why}")

            if change_lines:
                block.append("**Why these changes**")
                block.append("")
                block.extend(change_lines)
                block.append("")

            _ac = [str(c).strip() for c in (mp.get("acceptance_criteria") or []) if str(c).strip()]
            if _ac:
                block.append("**Acceptance criteria**")
                block.append("")
                block.extend(f"- {c}" for c in _ac)
                block.append("")

            # NOTE: the "How to verify" block (mp.tests_to_run) was removed
            # 2026-06-14 — it rendered raw dev commands (`git diff --check`,
            # `ng build`) verbatim. The PR diff + GitHub CI cover "does it
            # build"; internal commands are noise here.

            _risk = (mp.get("risk_level") or "").strip()
            if _risk:
                block.append(f"**Risk:** {_risk}")
                block.append("")

            # Only keep this milestone's block if it produced real content
            # (a bare heading with nothing under it is noise).
            if any(line.strip() and not line.startswith("###") for line in block):
                sections.append("\n".join(block).rstrip())
        except Exception as _e:  # noqa: BLE001
            print(f"[summary] technical_brief read failed for {mid}: {_e}", flush=True)
            continue

    # ── Authoritative "Files changed" — the executor's REAL diff, the
    # whole PR (across every coalesced milestone), correctly counted.
    # Rendered ONCE at the top so a reviewer sees the true file set even
    # when the planner plan was partial/empty. Falls back to nothing
    # (not the planner plan) when the executor gave us no file list.
    _files_section = ""
    if _actual_files:
        _n = len(_actual_files)
        _lines = [f"**Files changed ({_n})**", ""]
        _lines.extend(f"- `{p}`" for p in _actual_files)
        _files_section = "\n".join(_lines)

    parts = [p for p in ([_files_section] + sections) if p.strip()]
    return "\n\n".join(parts).strip()


def _format_final_summary(results: list[dict], unverified: bool = False, contract_drift: Optional[dict] = None, build_gate: Optional[dict] = None) -> str:  # noqa: E501
    """Render the per-spec "done" message for the customer.

    One block per pull request: project name, the plan's
    `customer_summary` (what was wrong + what got fixed, in the
    customer's own language), the PR link, and the files changed.
    Failures render via `_render_failure_singleton`.

    Omits internal counters and the dollar cost (ops-only, never the customer).
    build_gate (success gate 2026-10-29): non-positive → never "✅ Done".

    `unverified=True` (2026-09-11): the reproduce+verify gate applied but could
    NOT prove the change resolves the reported issue (spec ends
    `completed_unverified`). We must NOT render a plain "✅ Done" header in that
    case — a shipped-but-unproven fix presented as success is exactly how the
    customer (spec_d489ce: a 404 "fixed" by an endpoint returning JSON, never
    verified) gets told a broken thing is done. Header = the truth; PR blocks still render.
    """
    # Dedupe successful milestones by pr_url so one PR = one block
    # (same-project coalesced milestones produce N rows, one PR).
    pr_groups: dict[str, list[dict]] = {}
    pr_order: list[str] = []
    singletons: list[dict] = []
    results = _ct.regroup(results)   # a done step on a PR's branch is in that PR
    for r in results:
        pr_url = (r.get("pr_url") or "").strip()
        if r.get("ok") and pr_url:
            if pr_url not in pr_groups:
                pr_groups[pr_url] = []
                pr_order.append(pr_url)
            pr_groups[pr_url].append(r)
        else:
            singletons.append(r)

    pr_count = len(pr_groups)
    # `no_diff` (executor NO_CHANGES_NEEDED) is a no-change SUCCESS on the v2
    # dict; count it as no-change, never failure (prod spec_840ba80f: a correct
    # backend no-change rendered as the ❌ "didn't land — send again" copy).
    no_change_count = sum(1 for r in singletons if r.get("no_changes") or r.get("no_diff"))
    # Empty-repo "no base branch": the work IS built + pushed
    # but there's no base branch to open a PR against. NOT a failure, NOT "send again"
    # (prod Example-Academy/superagent: 3 milestones each rendered the misleading
    # "❌ didn't land — send the task again" copy). Dedupe by project → one honest line.
    _no_base_projects: list[str] = []
    for r in singletons:
        if r.get("finalize_pr_blocked_no_base"):
            _pn = r.get("project_name", "") or "?"
            if _pn not in _no_base_projects:
                _no_base_projects.append(_pn)
    no_base_count = len(_no_base_projects)
    # Out-of-scope CI/CD/deploy artifacts: every planned file
    # was a deploy/CI/infra artifact SquadCode intentionally strips, so nothing shipped
    # and there's no PR — but this is OUT OF SCOPE, not a failure and not "send again"
    # (prod spec_3f7eeff5: the customer got the misleading "❌ didn't land" copy 3×).
    # Dedupe by project → one honest line. Marker key kept local to avoid an import.
    _deploy_scope_projects: list[str] = []
    for r in singletons:
        if r.get("finalize_pr_blocked_deploy_scope"):
            _pn = r.get("project_name", "") or "?"
            if _pn not in _deploy_scope_projects:
                _deploy_scope_projects.append(_pn)
    deploy_scope_count = len(_deploy_scope_projects)
    fail_count = sum(
        1 for r in singletons
        if not r.get("ok") and not r.get("no_changes") and not r.get("no_diff")
        and not r.get("finalize_pr_blocked_no_base")
        and not r.get("finalize_pr_blocked_deploy_scope") and not r.get("manual_step")
    )
    manual_count = len({r.get("project_name") or "?" for r in singletons if r.get("manual_step")})  # block: finalize

    # ── Header — plain outcome language, no PR(s)/milestone jargon ──
    # count in STEPS + list each failed step once (v2/orchestration/failure_copy.py)
    header = _fcopy.summary_header(_st := _dx.adjust_steps(_fcopy.summary_steps(results), contract_drift), pr_count, fail_count, no_base_count, deploy_scope_count, manual_count)
    if header: pass  # noqa: E701
    elif pr_count == 0:
        if deploy_scope_count and not fail_count and not no_base_count:
            # Every planned file was an out-of-scope CI/CD/deploy artifact — nothing
            # shipped, but this is a BOUNDARY, not a failure. Honest ℹ️ (never ❌
            # "didn't land", never "send again"); the per-project line renders below.
            header = (
                "*ℹ️ Nothing to open a pull request for — this task is CI/CD / "
                "deploy setup, which is out of scope (see below).*"
            )
        elif manual_count and not fail_count and not no_base_count:
            header = "*🛠 No code change needed — what's left is a settings change outside the code (steps below).*"
        elif no_base_count and not fail_count:
            header = (
                "*⚠️ Your work is built — but no pull request yet.* "
                "Your repo has no base branch to open it against (see below)."
            )
        elif fail_count or no_base_count:
            # Any hard failure with no PR (incl. a mixed fail + no-base spec — the
            # no-base projects render their own ⚠️ lines below) is an honest ❌,
            # never a silent "Done." header.
            header = "*❌ Couldn't finish — no pull request was opened.*"
        elif no_change_count:
            header = "*ℹ️ Done — no code changes were needed.*"
        else:
            header = "*Done.*"
    elif fail_count or no_base_count or deploy_scope_count or manual_count:
        _pw = "pull request" if pr_count == 1 else "pull requests"
        _tail = [f"{manual_count} need{'s' if manual_count == 1 else ''} a settings change outside the code"] if manual_count else []
        if fail_count:
            _tail.append(f"{fail_count} couldn't be completed")
        if no_base_count:
            _tail.append(
                f"{no_base_count} pending a base branch in your repo"
            )
        if deploy_scope_count:
            _dss = "is" if deploy_scope_count == 1 else "are"
            _tail.append(
                f"{deploy_scope_count} {_dss} CI/CD / deploy setup (out of scope)"
            )
        header = (
            f"*⚠️ Partly done — {pr_count} {_pw} ready, {', '.join(_tail)}.*"
        )
    elif build_gate is not None and not build_gate.get("positive"):  # success gate: no build/CI evidence
        header = _sgate.summary_header(build_gate, pr_count)
    elif unverified:
        # Shipped, but the automated check could NOT confirm it resolves the
        # reported issue — never say "Done". (spec state = completed_unverified.)
        _pw = "pull request is" if pr_count == 1 else f"{pr_count} pull requests are"
        header = (
            f"*⚠️ Applied — but not yet verified.* Your {_pw} ready for review, "
            "but Squad's automated check couldn't confirm the change actually fixes "
            "the reported issue. Please verify before relying on it."
        )
    elif pr_count == 1:
        header = "*✅ Done — your pull request is ready for review.*"
    else:
        header = f"*✅ Done — {pr_count} pull requests are ready for review.*"

    lines = [_dx.adjust_header(header, _st, pr_count, contract_drift), ""]   # contract drift → never "Done"

    # ── One block per PR ──
    for pr_url in pr_order:
        group = pr_groups[pr_url]
        r = group[0]
        pname = r.get("project_name", "") or "?"
        lines.append(f"*{pname}*")
        if _st or len(group) > 1:
            lines.append(_fcopy.group_line(_st, group) or f"_{len(group)} related changes shipped in this PR._")

        # 2026-06-07 H1 — surface the retry count (max `attempt_no` in the
        # group) as a quiet sub-line when > 1; single-attempt PRs stay clean.
        _max_attempt = max(
            (int(_g.get("attempt_no") or 1) for _g in group),
            default=1,
        )
        if _max_attempt > 1 and not _st:
            lines.append(f"_Built on attempt {_max_attempt}._")

        # The plan's customer_summary (plan-time wording → labelled as the plan, card_sentences).
        from v2.orchestration import card_plan_steps as _cps  # noqa: PLC0415 — every step
        if _summary := _cps.summary(group, _milestone_customer_summary):
            lines += ["", _dx.plan_label(_st, contract_drift), _summary]

        lines.append("")
        lines.append(_dx.review_line(pr_url, group, contract_drift) or f"🔗 Review & merge: {pr_url}")
        if _fl := _ct.files_line(group):   # the whole PR (union of its steps' files)
            lines.append(_fl)
        lines += [*_hwu_card(group, pr_url, _st, contract_drift), ""]   # short version + link

    # ── Failures + no-changes ──
    _no_base_rendered: set[str] = set()
    _deploy_scope_rendered: set[str] = set()
    for r in (x for x in singletons if not x.get("manual_step")):  # manual steps: finalize appends their block
        if _fcopy.render_step_failure(_st, r, singletons, lines): continue  # noqa: E701 — failed step listed once
        pname = r.get("project_name", "") or "?"
        if r.get("finalize_pr_blocked_no_base"):
            # Empty-repo "no base branch" — render ONCE per project, honest +
            # actionable (the full bilingual notice is also sent separately).
            if pname in _no_base_rendered:
                continue
            _no_base_rendered.add(pname)
            _br = (r.get("branch") or "").strip()
            _on = f" on branch `{_br}`" if _br else ""
            lines.append(
                f"⚠️ *{pname}* — your work is built and safe{_on}, but this repo "
                f"is new/empty with no base branch to open a pull request against. "
                f"Create a base branch (e.g. `main`) and set it as the default — "
                f"I'll open the PR automatically."
            )
            lines.append("")
        elif r.get("finalize_pr_blocked_deploy_scope"):
            # Out-of-scope CI/CD/deploy artifacts — render ONCE per project, honest
            # (NOT "didn't land", NOT "send again"). The full bilingual notice is
            # also sent separately; this is the one-line summary surface.
            if pname in _deploy_scope_rendered:
                continue
            _deploy_scope_rendered.add(pname)
            lines.append(
                f"ℹ️ *{pname}* — this was CI/CD, GitHub Actions, or deploy/infra "
                f"setup, which I don't add to your repo for safety (it's out of "
                f"scope). Please add those files yourself (e.g. under "
                f"`.github/workflows/…` or `.ebextensions/…`)."
            )
            lines.append("")
        elif r.get("no_changes") or r.get("no_diff"):
            lines.append(_vs.card_line(r, _st, (  # ✅ checked + files/lines + finding
                f"ℹ️ *{pname}* — no changes were needed; the requested "
                f"behavior is already present in the current code.")))
            lines.append("")
        else:
            # 2026-06-07 H1 — surface retry count on failure too.
            # `attempt_no` is set by spec_pipeline_v2's exhausted-retry
            # path (line 4222: cur_attempts) and the success path
            # (line 2508). For failed singletons it tells the customer
            # whether this was a one-shot fail or sustained.
            _att = int(r.get("attempt_no") or 1)
            lines.append(_ct.singleton_line(r, pname, _att, _st, contract_drift, results))  # never ❌ a done step
            lines.append("")

    _fcopy.finish_step_failures(_st, lines); lines.extend(_dx.card_block(contract_drift))  # drift: what/where/what-to-do
    # External-action surfacing (2026-08-06) — if the delivered fix DEPENDS on
    # an out-of-repo change Squad can't make (CloudFront/IAM/DNS/env), SURFACE it
    # to the customer instead of burying it in a code comment + a false
    # "completed" (the SCORM→CloudFront incident: Squad's own comment said "a
    # CloudFront behavior MUST forward /api/scorm/proxy/*" yet never told the
    # customer). Shadow logs only; 'on' appends the block. Never breaks summary.
    try:
        from v2 import external_action_detector as _ead  # noqa: PLC0415
        _agg_diff: dict = {}
        for r in results:
            _dpf = r.get("diff_per_file") or {}
            if isinstance(_dpf, dict):
                _agg_diff.update(_dpf)
        _ead_res = _ead.surface(_agg_diff)
        if _ead_res and _ead_res.get("block"):
            lines.append(_ead_res["block"])
    except Exception as _ead_err:  # noqa: BLE001
        from observability.logging import get_logger as _eadl  # noqa: PLC0415
        _eadl("squadcode.external_action").debug(
            "external_action surface skipped: %s", _ead_err)

    # Fire-and-forget failure-visibility guard (2026-08-09) — flag delivered
    # background work whose failure path ONLY logs (v1 PR #239 SCORM-upload
    # class: the client is told success while the background extraction can fail
    # silently). ACTIVE: surfaces the warning into the summary so the reviewer/
    # customer sees it; fire-forget-guard off disables it. Never breaks summary.
    try:
        from v2 import fire_and_forget_guard as _ffg  # noqa: PLC0415
        _ffg_hits = _ffg.scan(_agg_diff)
        if _ffg_hits:
            from observability.logging import get_logger as _ffgl  # noqa: PLC0415
            _ffgl("squadcode.fire_forget_guard").warning(
                "fire_forget.silent_failure_risk",
                files=[x.file for x in _ffg_hits][:5], count=len(_ffg_hits))
            _ffg_block = _ffg.customer_block(_ffg_hits)
            if _ffg_block:
                lines.append(_ffg_block)
    except Exception as _ffg_err:  # noqa: BLE001
        from observability.logging import get_logger as _ffgl2  # noqa: PLC0415
        _ffgl2("squadcode.fire_forget_guard").debug(
            "fire_forget guard skipped: %s", _ffg_err)

    # Schema-migration guard (2026-08-11 founder review): flag schema DDL shipped
    # outside a migration file (Odoo/B2B: CREATE TABLE at runtime in a service).
    # Reuses `_agg_diff`; surfaces honestly. Ledger emit at the finalize call-site.
    try:
        from v2 import schema_migration_guard as _smg  # noqa: PLC0415
        _smg_block = _smg.summary_block(_smg.scan(_agg_diff))
        if _smg_block:
            lines.append(_smg_block)
    except Exception as _smg_err:  # noqa: BLE001
        from observability.logging import get_logger as _smgl  # noqa: PLC0415
        _smgl("squadcode.schema_migration_guard").debug(
            "schema_migration guard skipped: %s", _smg_err)

    # Empty-completion guard (2026-08-11 founder review of the Odoo/B2B spec):
    # a project marked done that shipped NO code and gave no reason — surface it
    # honestly instead of a silent "completed" (the SCORM false-success class at
    # project granularity). Emission to the failure ledger happens at the finalize
    # call-site (which has spec_id); here we only surface the truth.
    try:
        from v2 import empty_completion_guard as _ecg  # noqa: PLC0415
        _ecg_block = _ecg.summary_block(_ecg.scan(results))
        if _ecg_block:
            lines.append(_ecg_block)
    except Exception as _ecg_err:  # noqa: BLE001
        from observability.logging import get_logger as _ecgl  # noqa: PLC0415
        _ecgl("squadcode.empty_completion").debug(
            "empty_completion guard skipped: %s", _ecg_err)

    # Trailer — also stops slack_formatter's multi-line action detector
    # from turning trailing ✅/❌ lines into tappable buttons (2026-04-22
    # incident: tapping one started a brand-new spec).
    lines.append("---")
    lines.append("_Send your next task whenever you're ready._")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


_PROJECT_ID_PAREN_RE_SP = __import__("re").compile(r"\s*\(\s*proj_[0-9a-fA-F]{8,}\s*\)")
_PROJECT_ID_BARE_RE_SP = __import__("re").compile(r"\bproj_[0-9a-fA-F]{8,}\b")


def _short(text: str, n: int) -> str:
    """Truncate text for customer rendering. Also strips internal
    project IDs (proj_xxxxxxxx[xx]) — defense-in-depth scrub at every
    customer-bound description path. See spec_pipeline_v2._short for
    the customer-visible leak (2026-06-01) that drove this."""
    s = (text or "").strip()
    if s:
        s = _PROJECT_ID_PAREN_RE_SP.sub("", s)
        s = _PROJECT_ID_BARE_RE_SP.sub(" ", s)
        s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _render_failure_singleton(project_name: str, err: str, attempt_no: int = 1) -> str:
    """Render a failed-milestone singleton for the final spec summary.

    Two modes:
      * `preflight_red_v2:{...json...}` — structured payload from
        spec_pipeline_v2._lheavy_run_preflight. Decode it and render a
        multi-line block with framing + distilled error lines + action.
        Used when build-log-summary is on.
      * anything else — legacy single-line `❌ *name* — <200 chars>`
        for backward compatibility with revise / non-preflight
        failures and the flag-off path.

    Hard rule: never blame the customer for a Squad-infra failure
    (attribution=`squadcode_infra`) — the framing returned by the
    summarizer already encodes that distinction.

    `attempt_no` (default 1, omitted entirely when ≤ 1) appends a quiet
    "after N attempts" trailer so the customer knows the work was
    retried. Added 2026-06-07 H1 — pre-fix retries were completely
    invisible to the customer.
    """
    pn = project_name or "?"
    # The structured payload reaches us prefixed by a finalize-stage
    # label — `_annotate_finalize_failure` wraps the preflight result
    # as "Build failed before push: preflight_red_v2:{...}". So match
    # the marker ANYWHERE, not just at the start. (2026-05-20 fix:
    # `startswith` missed the prefixed form and the raw JSON blob
    # leaked into the customer's channel message.)
    _marker = "preflight_red_v2:"
    if isinstance(err, str) and _marker in err:
        try:
            import json as _json
            payload = _json.loads(err[err.index(_marker) + len(_marker):])
            # Lazy import to avoid pulling integrations.* into modules
            # that don't otherwise need it.
            from integrations.build_log_summary import (
                BuildLogSummary,
                render_failure_block,
            )
            s = BuildLogSummary(
                attribution=payload.get("attribution", "unknown"),
                framing=payload.get("framing", ""),
                action=payload.get("action", ""),
                error_lines=list(payload.get("error_lines") or []),
                raw_excerpt=payload.get("raw_excerpt", "") or "",
                matched_pattern=payload.get("matched_pattern", "") or "",
            )
            _block = render_failure_block(pn, s)
            if attempt_no > 1:
                _block += f"\n_Failed after {attempt_no} attempts._"
            return _block
        except Exception as _e:  # noqa: BLE001
            print(f"[summary] failed to render preflight_red_v2 payload: {_e}", flush=True)
            # Fall through to legacy single-line render.
    # 2026-06-09 — scrub before customer. `_short(err, 200)` used to
    # render raw internal failure codes verbatim ("Analysis produced no
    # output", "customer_summary_engineering_changelog: ..."). Now the
    # customer sees plain prose; the raw `err` stays in `data.last_error`
    # and the admin panel for operator triage.
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer  # noqa: PLC0415
    _icon = "🧩" if "manual_step_required" in (err or "") else "❌"  # settings outside the code
    _line = f"{_icon} *{pn}* — {scrub_error_for_customer(err)}"
    if attempt_no > 1:
        _line += f"\n_Failed after {attempt_no} attempts._"
    return _line


def _clean_executor_narrative(resp: str, files_changed: list[str]) -> str:
    """Pull a clean human-readable closing line out of the LLM's response.

    The executor often emits a structured markdown blob like:

        Some closing sentence.

        ---
        **File changed:** path/to/foo.py
        **What changed:** the actual explanation

    Pasting that verbatim under 💬 dumps `---` and `**File changed:**`
    (already shown in the file list above) into the customer summary,
    which looks like a leaky template. This filter:

      - drops error dumps entirely (rate limits, tracebacks)
      - strips horizontal-rule and pure-header lines
      - drops "**File changed:** <path>" lines (redundant)
      - unwraps "**What changed:** <text>" → just <text>
      - removes surrounding `**bold**` on otherwise-plain lines
      - caps at 3 narrative lines so the summary stays compact
    """
    resp = (resp or "").strip()
    if not resp or resp == "(No text response — check logs)":
        return ""
    rl = resp.lower()
    if (
        resp.startswith("LLM error:")
        or resp.startswith("❌")
        or rl.startswith("traceback")
        or "ratelimiterror" in rl
        or "bedrockexception" in rl
        or "apierror" in rl
        or "litellm." in rl[:200]
    ):
        return ""

    _redundant_prefixes = (
        "**file changed:**",
        "**files changed:**",
        "**file modified:**",
        "**files modified:**",
        "**path:**",
    )
    _strip_prefixes = (
        "**what changed:**",
        "**what changed**:",
        "**summary:**",
        "**fix:**",
        "**change:**",
    )

    out: list[str] = []
    for raw in resp.splitlines():
        s = raw.strip()
        if not s:
            continue
        # Markdown horizontal rules / heading lines — drop.
        if s in ("---", "***", "___") or s.startswith("#"):
            continue
        sl = s.lower()
        # Lines that just restate a file path already in the list above.
        if any(sl.startswith(p) for p in _redundant_prefixes):
            continue
        # Strip "What changed:" / "Summary:" prefixes, keep the rest.
        for pref in _strip_prefixes:
            if sl.startswith(pref):
                s = s[len(pref):].strip()
                break
        # Unwrap a fully-bolded short line ("**done**" → "done").
        if s.startswith("**") and s.endswith("**") and s.count("**") == 2:
            s = s[2:-2].strip()
        if not s:
            continue
        # Final guard: skip a line that's just a bare path already shown.
        if s in files_changed:
            continue
        out.append(s)
        if len(out) >= 3:
            break
    return "\n".join(out)


def _read_todo_analysis(todo_id: str) -> str:
    if not todo_id:
        return ""
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT data FROM todos WHERE id = %s", (todo_id,))
            row = cur.fetchone()
            if not row:
                return ""
            d = row.get("data") or {}
            if isinstance(d, str):
                d = json.loads(d)
            return (d or {}).get("analysis", "") or ""
    except Exception as e:
        print(f"[spec_pipeline] _read_todo_analysis({todo_id}) failed: {e}", flush=True)
        return ""


def _read_todo_acceptance_check(todo_id: str) -> str:
    """Return the persisted acceptance-check block for a todo, or
    fall back to extracting it from the stored analysis. Empty string
    means the analyzer never produced one (pre-migration rows)."""
    if not todo_id:
        return ""
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT data FROM todos WHERE id = %s", (todo_id,))
            row = cur.fetchone()
            if not row:
                return ""
            d = row.get("data") or {}
            if isinstance(d, str):
                d = json.loads(d)
            direct = (d or {}).get("acceptance_check", "") or ""
            if direct:
                return direct
            # Backfill for rows written before the acceptance_check
            # field existed.
            return _extract_acceptance_check((d or {}).get("analysis", "") or "")
    except Exception as e:
        print(f"[spec_pipeline] _read_todo_acceptance_check({todo_id}) failed: {e}", flush=True)
        return ""


def _record_failed_plan_text(milestone_id: str, plan_text: str) -> None:
    """Persist the offending plan text (truncated) into
    milestones.data.failed_plan_text when PLAN_PARSE_FAILED fires.

    Without this the only record of what shape broke us lives in
    docker stdout, which is gone the moment EB does a rolling deploy
    or the container restarts. 2026-06-05: ms_aa9d2e1fe89 (Alex
    Example workspace / acme-org) hit PLAN_PARSE_FAILED at 07:54
    UTC; by the time I dug into it the agent container had restarted
    and the plan text was unrecoverable. This persists up to 4K
    chars (covers the typical changes-block + a few file blocks)
    keyed under `failed_plan_text` so admin Spec detail can render
    it inline.

    Best-effort: never raises. The caller has already classified the
    failure; losing the plan text is annoying but not blocking.
    """
    if not plan_text:
        return
    snippet = plan_text[:4000]
    from psycopg2.extras import Json  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE milestones SET "
            "data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
            "WHERE id = %s",
            (Json({"failed_plan_text": snippet}), milestone_id),
        )


_CHANGES_SECTION_MARKERS = (
    "**Changes:**", "**Changes**", "## Changes", "# Changes",
    "### Changes", "**Changes to apply**", "**Files to change**",
    "**Files to modify**", "## Files to modify", "## Files to change",
)


def _extract_changes_section(text: str) -> str:
    if not text:
        return ""
    for marker in _CHANGES_SECTION_MARKERS:
        idx = text.find(marker)
        if idx > 0:
            return text[idx:]
    # 2026-06-05 fallback: bare `Changes:` at start-of-line (no bold,
    # no heading). spec_27431c50 milestone ms_aa9d2e1fe89 hit this:
    # the planner emitted a plain `Changes:` token followed by file
    # blocks; the gate found "Changes:" via substring scan and fired
    # but _extract_changes_section returned "" because all known
    # markup-wrapped markers were absent. The scope then fell through
    # to the full plan_text, regex still missed the path because the
    # plan shape was different from the patterns _PLAN_FILE_RE knows.
    # Try the bare-line form too so we at least narrow the scope.
    import re as _re_cs
    bare = _re_cs.search(
        r"^[ \t]*(Changes\s*:\s*)$", text, _re_cs.MULTILINE,
    )
    if bare:
        # Anchor on the keyword start (not the line start) so the
        # returned scope begins with "Changes:" itself — same shape
        # the bold/heading branches return.
        return text[bare.start(1):]
    return ""


# Match planner-emitted file references of the forms:
#   File: `src/foo.ts`
#   File: src/foo.ts
#   **File:** `path/to/x.cs`
#   **File**: `path/to/x.cs`
#   **File: src/foo.tsx**       ← whole line wrapped in bold
# — case-insensitive "file:" key, optionally wrapped in any
# combination of `**` and whitespace. Value may be backtick-quoted
# and the line may end with trailing `**` bold markers. The path
# capture class explicitly excludes `*` so the trailing `**` never
# gets sucked into the captured path. Rejects obvious non-paths
# (spaces, placeholder brackets).
#
# Bug fixed 2026-04-22: prior version allowed `*` inside the capture
# class, so a plan line like `**File: src/app/x.html**` produced
# `src/app/x.html**` (with trailing `**`) as the expected path. The
# plan-completion gate then couldn't find a file by that exact name
# and blocked every PR with `plan_incomplete: src/app/x.html**`.
# Observed on all 4 milestones of spec_0a8e94671ff647fd / session
# 96a7d172 — zero PRs opened, spec landed in partial_success.
_PLAN_FILE_RE = re.compile(
    # Match: `File: path` or `**File:** path` etc., optionally followed
    # by parenthesized context like `(line 683–687)` or `(NEW)`. Spec
    # S-Y7DNWH on 2026-05-04 produced
    #     File: `dashboard/.../services.py` (line 683–687)
    # which the previous pattern rejected because `(line ...)` after
    # the closing backtick wasn't `[*\s]*` whitespace. Fix: allow an
    # optional `(...)` group + trailing whitespace before $.
    #
    # 2026-05-20: also tolerate decorative box-drawing rules the
    # planner brackets file markers with, e.g.
    #     ━━━ FILE: MAS.Services/Services/APIService.cs ━━━
    # The lead/trail char classes now allow ━ ─ ═ = so the marker is
    # recognized; the captured path itself still excludes them.
    #
    # 2026-06-05: also accept `Path:` / `**Path:** path` and
    # `New file:` / `Modify file:` variants. ms_aa9d2e1fe89 (Alex
    # Example workspace, acme-org) hit PLAN_PARSE_FAILED because
    # the planner emitted file blocks with a different key word than
    # `file:`. Widen the key to `(?:file|path|new file|modify file|
    # create file|delete file|edit)` so common variants resolve.
    r"^[*\s━─═=]*(?:file|path|new\s+file|modify\s+file|"
    r"create\s+file|delete\s+file|edit)[*\s]*:[*\s]*`?"
    r"([^\s`*<>\"']+?)`?[*\s]*(?:\([^)]*\))?[*\s━─═=]*$",
    re.IGNORECASE | re.MULTILINE,
)

# 2026-06-05 — fallback pattern for plans that use markdown headings
# as file markers (### path/to/file.ext or #### `path/to/file.ext`)
# instead of the `File: path` shape. Anchored to lines beginning with
# 3+ hashes, value must look like a path (contains `/` or `.` with a
# common code extension). Conservative — accepts only known code
# extensions to avoid grabbing prose headings like `## Overview`.
_PLAN_FILE_HEADING_RE = re.compile(
    r"^#{3,}\s+`?([A-Za-z0-9_./\-]+?\."
    r"(?:ts|tsx|js|jsx|html|scss|css|less|cs|csproj|sln|"
    r"py|pyi|go|java|kt|kts|rb|php|phtml|"
    r"json|yaml|yml|toml|md|mjs|cjs|vue|svelte))`?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _balanced_json_object(text: str, start: int) -> Optional[str]:
    """Return the substring from `start` (must point at `{`) through
    its matching `}`, or None if unbalanced.

    String-literal aware: braces inside JSON `"..."` strings (and
    inside embedded code snippets that happen to use braces) do not
    affect the depth count."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _find_embedded_machine_plan(text: str) -> Optional[dict]:
    """Locate an embedded JSON object that carries a `machine_plan`
    key inside a larger text, and return it parsed.

    Hybrid plans — markdown prose (`## Changes`, `━━━ FILE: … ━━━`,
    code blocks) followed by the machine_plan JSON, often inside a
    ```json fence — are common planner output. The fast path in
    `_parse_plan_json` misses them because the text doesn't START
    with `{`. This brace-scans the text and returns the first
    balanced `{…}` that json.loads to a dict containing
    `machine_plan`.
    """
    if not text or '"machine_plan"' not in text:
        return None
    idx = 0
    while True:
        start = text.find("{", idx)
        if start == -1:
            return None
        obj_str = _balanced_json_object(text, start)
        # Only attempt json.loads on a block that actually carries the
        # key — keeps the scan cheap and skips embedded code braces.
        if obj_str and '"machine_plan"' in obj_str:
            try:
                obj = json.loads(obj_str)
            except Exception:
                obj = None
            if isinstance(obj, dict) and "machine_plan" in obj:
                return obj
        idx = start + 1


# ─────────────────────────────────────────────────────────────────────
# customer_summary post-generation enforcement (2026-05-28)
# ─────────────────────────────────────────────────────────────────────
# The Customer summary rules block in the planner system prompt forbids
# file paths, table/column names, migration filenames, SDK CLI commands,
# SQL types, etc. — see the FORBIDDEN list ~line 2180. Strong LLMs still
# violate it (deepseek-v4-pro on 2026-05-27 emitted
#   "إضافة عمود `bridgeConfig` من نوع `nvarchar(max)` إلى جدول
#    `ACA_FUN_Step` … بعد التعديل، شغّل `dotnet ef migrations add`")
# despite all 250+ lines of the rule section.
#
# Layer 1 (prompt) cannot be the only line of defense. This module is
# Layer 2: a pure regex scanner that returns the literal forbidden
# tokens found in a `customer_summary` string. The planner's Layer-2
# validator (next to `_empty_machine_plan` in `_plan_milestone`) calls
# this; when violations exist the chain walker tries the next model in
# `stage_model_config`. Same mechanism as the empty-plan retry.

# A tight set of regex patterns. Each entry is `(label, compiled_re)`:
# the label is what we report up the chain so ops can see what
# specifically tripped the validator. Patterns are intentionally
# conservative — false-positive risk is "we waste one chain hop on a
# clean summary"; false-negative risk is "engineering changelog ships
# to a non-technical customer." The asymmetric cost favors recall.
_CS_FORBIDDEN_PATTERNS: list[tuple[str, "re.Pattern"]] = [
    # File path with code extension. Matches inside backticks or bare.
    # Tolerates `src/`, `services/`, `apps/`, etc. The path-separator
    # OR the dot-before-extension is required so single words like
    # "config" or "summary" don't trip it.
    (
        "file_path",
        re.compile(
            r"(?<![\w-])"
            r"[\w./-]*?[\w-]+"
            r"\.(?:cs|ts|tsx|js|jsx|py|html|scss|sass|css|sql|csproj|sln|"
            r"vue|svelte|razor|cshtml|module\.ts|component\.ts|service\.ts|"
            r"ya?ml|toml|md|cfg|conf|env|sh|ps1|java|kt|go|rs|rb|php|ipynb)"
            r"(?![\w/.])",
            re.IGNORECASE,
        ),
    ),
    # EF migration filename: 12-14 digit timestamp + underscore + name + .cs
    (
        "ef_migration_filename",
        re.compile(r"\b\d{12,14}_[A-Za-z]\w+\.cs\b"),
    ),
    # `.Designer.cs` literal — always EF-internal, never a customer concept.
    ("ef_designer_file", re.compile(r"\.Designer\.cs\b", re.IGNORECASE)),
    # `Migrations/` directory mention. No trailing word-boundary —
    # `/` is not `\w`, so `\b` after it doesn't behave the way you'd
    # expect when the next char is whitespace.
    ("migrations_folder", re.compile(r"\bMigrations/")),
    # `ModelSnapshot.cs` literal.
    ("ef_model_snapshot", re.compile(r"\bModelSnapshot\.cs\b", re.IGNORECASE)),
    # SDK CLI commands. The space-after-verb anchor avoids matching
    # things like "dotnet" appearing inside a longer brand name.
    (
        "sdk_cli_command",
        re.compile(
            r"\b(?:"
            r"dotnet\s+(?:ef|build|run|restore|new|test|publish|watch|tool)\b"
            r"|npm\s+(?:install|i|ci|run|test|build|start)\b"
            r"|pnpm\s+\w+\b"
            r"|yarn\s+(?:install|add|build|test|run)\b"
            r"|ng\s+(?:build|serve|test|generate|new|update)\b"
            r"|nx\s+\w+\b"
            r"|mvn\s+\w+\b"
            r"|gradle\s+\w+\b"
            r"|composer\s+\w+\b"
            r"|php\s+artisan\b"
            r"|django-admin\b"
            r"|manage\.py\b"
            r"|alembic\s+\w+\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    # SQL column-type vocabulary. `\(?` so both `nvarchar(max)` and a
    # bare `nvarchar` are caught.
    (
        "sql_column_type",
        re.compile(
            r"\b(?:nvarchar|varchar|nchar|tinyint|smallint|bigint|"
            r"decimal|numeric|datetime2?|datetimeoffset|"
            r"uniqueidentifier|varbinary|smalldatetime)"
            r"\s*\(?",
            re.IGNORECASE,
        ),
    ),
    # SCREAMING_SNAKE_CASE table/column names with 2+ underscores.
    # First two segments are all-caps prefixes (`ACA_FUN_`,
    # `MAS_QUI_`); the third segment allows mixed case so we catch
    # `ACA_FUN_Step`, `ACA_FUN_Lead`, `ACA_FUN_LeadEvent`,
    # `MAS_QUI_Attendance`, etc. Two-segment-only constants (`JSON_API`,
    # `HTTP_GET`) won't match.
    (
        "db_table_name",
        re.compile(r"\b[A-Z]{2,}_[A-Z]{2,}_[A-Z]\w+\b"),
    ),
    # `__EFMigrationsHistory` and similar EF internals.
    ("ef_internal_table", re.compile(r"\b__EFMigrationsHistory\b")),
    # Backticked dotted namespace path like `ACA.Data.Models.Foo`.
    # Three+ dot-separated PascalCase tokens — internal-only naming.
    (
        "dotted_namespace",
        re.compile(r"\b[A-Z]\w*(?:\.[A-Z]\w*){2,}\b"),
    ),
]


def find_customer_summary_violations(summary: str) -> list[tuple[str, str]]:
    """Return forbidden-token hits in `summary` as `(label, match)`
    tuples. Empty list means the summary is clean.

    Pure function — no I/O. Callers (planner Layer-2 validator,
    finalize-time renderer) gate on `len(...) > 0` to either trigger
    a chain-walk regeneration or strip the violating field.
    """
    if not summary or not isinstance(summary, str):
        return []
    # ── 2026-06-12 false-positive fix ────────────────────────────────
    # The planner's OWN escape-hatch markers (NO_CHANGES_NEEDED / ASK_USER
    # / BLOCKED) are documented signals the model is TOLD to put in
    # customer_summary (see the planner prompt). But they're ALL_CAPS_WITH_
    # UNDERSCORES, so the `db_table_name` regex (`[A-Z]{2,}_[A-Z]{2,}_...`,
    # meant for ACA_FUN_Lead) matched NO_CHANGES_NEEDED as a fake table
    # name → the gate rejected a VALID no-op plan and told the customer
    # "internal naming we don't ship" when there was none (prod
    # spec_fe4057b9). Strip the framework's own sentinels before scanning.
    _scan = summary
    for _sentinel in ("NO_CHANGES_NEEDED", "ASK_USER", "BLOCKED"):
        _scan = _scan.replace(_sentinel, "")
    out: list[tuple[str, str]] = []
    for label, pat in _CS_FORBIDDEN_PATTERNS:
        for m in pat.finditer(_scan):
            out.append((label, m.group(0)))
            if len(out) >= 12:
                # Cap reporting — first dozen is enough for ops; deeper
                # spam doesn't add signal.
                return out
    return out


def _parse_plan_json(plan_text: str) -> Optional[dict]:
    """Return the parsed JSON plan object if `plan_text` carries the
    structured shape (commit 70f08a2 / expert review 2026-05-04),
    else None.

    The contract: planner output is a JSON object with keys
    machine_plan / executor_brief / customer_summary. Legacy plans
    are markdown — those return None and the regex fallback runs.

    Three accepted shapes:
      1. The whole text IS the JSON object.
      2. The whole text is that object wrapped in one code fence.
      3. HYBRID — markdown prose followed by the machine_plan JSON
         (commonly inside a ```json fence). The planner emits this
         despite the `{}`-only prompt rule; spec ms_3de7f5f784834016
         (2026-05-20) was a hybrid plan that got falsely
         PLAN_PARSE_FAILED because shape 3 wasn't handled.
    """
    if not plan_text or not plan_text.strip():
        return None
    s = plan_text.strip()
    # Accept JSON wrapped in a code fence the LLM occasionally emits.
    if s.startswith("```"):
        # Strip the opening fence (```json or ```)
        first_nl = s.find("\n")
        if first_nl != -1:
            s = s[first_nl + 1:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and "machine_plan" in obj:
                return obj
        except Exception:
            pass
    # Shape 3 — hybrid plan: find the embedded machine_plan object.
    return _find_embedded_machine_plan(plan_text)


def _strip_discovery_prefix(path: str) -> str:
    """Normalize a plan-cited path to its REPO-RELATIVE form by removing a
    leading discovery ``proj_<hex>/<repo-label>/`` prefix.

    Discovery/analysis hand the planner evidence paths shaped
    ``proj_<hex>/<repo-label>/<repo-relative>`` (e.g.
    ``proj_27940e9afbc2/v1API/MAS.APII/Controllers/X.cs``) and the planner
    frequently copies that prefixed shape verbatim into
    ``machine_plan.files_to_modify`` (documented in #492 / #514 — the
    ``reuse_existing.py`` "copies proj_<id>/… into files_to_modify" trap).
    EVERY consumer of ``_extract_plan_file_paths`` compares its output against
    git's ``files_changed`` — which is ALWAYS repo-relative because the executor
    clones a SINGLE project into the repo root (no ``proj_<hex>`` id and no
    ``<repo-label>`` segment). The comparisons: the per-milestone coverage
    intersection ``ms_files & files_changed_set`` (RAW set intersection, no fuzzy
    tolerance) and the executor's ``expected_files`` / ``_diff_plan_vs_actual``
    completion gate. A still-prefixed path never matches the repo-relative diff
    on a cross-project spec, so correct work is falsely scored "file not touched"
    — a false ``empty_completion`` / bare ❌ to the customer. #514 fixed the SAME
    prefix leak on the executor's plan-VERIFY (on-disk existence) half; this is
    the planner-side COMPLETION/coverage half.

    Mirrors ``claude_runner._plan_verify_relpath_candidates`` /
    ``planner_preread._candidate_relpaths``: strip the ``proj_<hex>/`` id segment
    (hex-shaped, guarded) AND the following repo-label segment (which is ALWAYS
    the label when the id prefix was present — #492 invariant). A path WITHOUT
    the ``proj_`` prefix is returned BYTE-IDENTICAL — so a legitimate bare
    repo-relative path (``src/app/x.ts``) or a non-hex ``proj_notreal/…`` token
    is never over-stripped (no false negative on same-repo paths). Pure.
    """
    p = (path or "").replace("\\", "/").lstrip("/")
    if not p:
        return path
    first, sep, remainder = p.partition("/")
    had_proj = bool(
        sep and first.startswith("proj_") and len(first) > 5
        and all(c in "0123456789abcdef" for c in first[5:])
    )
    if not had_proj:
        return path
    # proj_<id>/ dropped; drop the leading repo-label segment too so the
    # remainder is repo-root-relative, matching git's files_changed.
    _label, sep2, after_label = remainder.partition("/")
    return after_label if sep2 else remainder


def _extract_plan_file_paths(plan_text: str) -> list[str]:
    """Return the ordered, de-duplicated list of repo-relative file
    paths the plan claims it will edit.

    Two sources, in priority order:
      1. JSON contract — `machine_plan.files_to_modify[*].path` plus
         `files_to_create` and `files_to_delete`. This is the new
         (post-2026-05-04) contract that eliminates the regex bug
         class. Authoritative when present.
      2. Legacy markdown fallback — regex over `File:` rows in the
         plan's `Changes:` block. Kept for in-flight plans generated
         before the JSON contract rolled out, and for any planner
         output that ignores the new prompt.

    Returns empty when neither source produces paths. The
    PRE-EXECUTION gate in spec_pipeline (the `Changes:` block check)
    catches the case where the plan clearly intends edits but the
    parser found nothing — that's a plan-shape regression, not a
    "no files to edit" signal.
    """
    if not plan_text:
        return []

    # Source 1 — JSON contract (preferred).
    plan_obj = _parse_plan_json(plan_text)
    if plan_obj is not None:
        out: list[str] = []
        seen: set[str] = set()
        mp = plan_obj.get("machine_plan") or {}
        for bucket_key in ("files_to_modify", "files_to_create", "files_to_delete"):
            entries = mp.get(bucket_key) or []
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    path = (entry.get("path") or "").strip()
                elif isinstance(entry, str):
                    path = entry.strip()
                else:
                    continue
                if not path or "<" in path or ">" in path or path.startswith("/"):
                    continue
                # Discovery hands the planner evidence paths shaped
                # proj_<hex>/<repo-label>/<rel> and the planner copies that
                # verbatim into machine_plan (the #492/#514 trap). Every
                # consumer compares this list against git's repo-relative
                # files_changed (single-project clone) — strip the prefix so a
                # cross-project file the executor really touched isn't scored
                # "not covered" (a false empty_completion / bare ❌). No-op on
                # bare repo-relative paths.
                path = _strip_discovery_prefix(path)
                if not path:
                    continue
                key = path.lower()
                if key in seen:
                    continue
                seen.add(key)
                out.append(path)
        if out:
            return out
        # Source 1b — JSON plan WITH machine_plan but empty buckets.
        # Fall through to executor_brief regex parsing below.
        eb = (plan_obj.get("executor_brief") or "").strip()
        if eb:
            plan_text = eb

    # ── 2026-05-24 hot fix (spec_0983ce59b31b4771 incident) ──────
    # _parse_plan_json above requires a `machine_plan` key — but the
    # planner sometimes emits a JSON object with ONLY `executor_brief`
    # populated (the prose with `━━━ FILE: path ━━━` blocks). In that
    # case _parse_plan_json returns None and we land here with the raw
    # JSON string containing LITERAL `\n` escape sequences (not real
    # newlines), so the MULTILINE regex below cannot anchor to line
    # starts. Try parsing as JSON one more time without the strict
    # machine_plan requirement — when successful, use executor_brief
    # (real newlines after parse) instead of the raw JSON string.
    # Without this the milestone fails PLAN_PARSE_FAILED even though
    # the plan is perfectly actionable.
    try:
        _raw = (plan_text or "").lstrip()
        if _raw.startswith("```"):
            _nl = _raw.find("\n")
            if _nl != -1:
                _raw = _raw[_nl + 1:]
            if _raw.rstrip().endswith("```"):
                _raw = _raw.rstrip()[:-3]
            _raw = _raw.strip()
        if _raw.startswith("{"):
            _obj = json.loads(_raw)
            if isinstance(_obj, dict):
                _eb = (_obj.get("executor_brief") or "").strip()
                if _eb:
                    plan_text = _eb
    except Exception:
        pass

    # Source 2 — legacy markdown regex fallback.
    #
    # ── 2026-06-08 hot fix (ms_227c1f8a4db845cf incident) ────────────
    # Some planner outputs reach us with `\n` as a 2-char ESCAPE
    # SEQUENCE (literal backslash + literal n) instead of actual
    # newlines — the JSON-around-the-plan wasn't fully unescaped at
    # persist time. `re.MULTILINE`'s `^` only matches start-of-LINE,
    # so on a single-line text the file markers (which are mid-text)
    # never anchor. Detection is cheap: if the text has zero real
    # newlines but many `\n` escape sequences, unescape and retry.
    # Don't unescape unconditionally — a real plan with literal `\n`
    # inside a code-block string would be corrupted.
    #
    # The 2026-05-24 hot fix above tries `json.loads(_raw)` for the
    # same shape, but only when the text PARSES as JSON. The Acme
    # incident plan_text was prose-shaped (starts with `## Changes`),
    # not JSON, so json.loads raised and the fall-through brought the
    # literal `\n` text here.
    # ── 2026-06-26 fix: MIXED real + literal newlines ────────────────
    # The 2026-06-08 guard below only unescaped when there were ZERO
    # real newlines. But planners emit MIXED text — some real `\n`, some
    # literal `\n` — and the literal ones sit exactly on the FILE-marker
    # lines. Real incident (spec_dbe7d519eb364395, Website todo 2/3,
    # "Fix SSR config"): plan was `## Changes\n\n━━━ FILE: server.ts ━━━
    # \n\nWHY:...` where the markers are joined by LITERAL `\n`, but a
    # real newline elsewhere made `"\n" not in plan_text` False → the
    # unescape never ran → zero paths → PLAN_PARSE_FAILED on a perfectly
    # actionable plan. Verified: `_PLAN_FILE_RE.findall(raw)` → []; after
    # `.replace("\\n","\n")` → ['server.ts'].
    #
    # Strategy: parse the as-is text FIRST (so a plan with intentional
    # literal `\n` inside a code-block string isn't corrupted on the
    # happy path), and ONLY when that yields nothing AND literal `\n`
    # escape sequences are present do we retry on the unescaped text.
    # This handles all-literal, mixed, and all-real shapes safely.
    def _scan(_text: str) -> list[str]:
        _scope = _extract_changes_section(_text) or _text
        _out: list[str] = []
        _seen: set[str] = set()
        for _m in _PLAN_FILE_RE.finditer(_scope):
            # Belt-and-braces: strip backticks + markdown emphasis, then the
            # discovery proj_<hex>/<label>/ prefix (#516 parity — Source-2 half).
            _p = _strip_discovery_prefix(_m.group(1).strip().strip("`*"))
            if not _p or "<" in _p or ">" in _p or "..." in _p:
                continue
            _k = _p.lower()
            if _k in _seen:
                continue
            _seen.add(_k)
            _out.append(_p)
        return _out

    out = _scan(plan_text)
    if not out and plan_text and "\\n" in plan_text:
        # Literal `\n` escape sequences present and the as-is pass found
        # nothing — unescape and retry. Covers both the all-literal case
        # (old guard) and the mixed real+literal case (this fix).
        out = _scan(plan_text.replace("\\n", "\n"))

    # scope for the heading-fallback below: prefer the form we actually
    # matched against, falling back to unescaped text when literal `\n`
    # was the culprit so heading markers anchor too.
    _norm_text = plan_text
    if "\\n" in plan_text and ("\n" not in plan_text or not out):
        _norm_text = plan_text.replace("\\n", "\n")
    scope = _extract_changes_section(_norm_text) or _norm_text
    seen = {p.lower() for p in out}
    # 2026-06-05 — heading-shaped file markers as a last-resort signal.
    # Only runs when the primary _PLAN_FILE_RE pass produced nothing —
    # avoids false positives on prose headings inside otherwise-valid
    # plans that already parsed cleanly.
    if not out:
        for m in _PLAN_FILE_HEADING_RE.finditer(scope):
            path = _strip_discovery_prefix(m.group(1).strip().strip("`*"))
            # Need at least one path separator OR a slash in the head —
            # bare `foo.ts` headings are ambiguous and we don't trust
            # them as targets unless the file exists at the workspace
            # root, which the executor's allow-list normalization can
            # handle.
            if not path or "<" in path or ">" in path:
                continue
            key = path.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(path)
    return out


def _extract_acceptance_check(text: str) -> str:
    """Return the '## Acceptance check' section (including header) or
    empty string. Matches to end-of-text or the next top-level header
    at the same depth."""
    if not text:
        return ""
    for marker in ("## Acceptance check", "**Acceptance check:**",
                   "**Acceptance check**", "## Acceptance Check"):
        idx = text.find(marker)
        if idx < 0:
            continue
        # Stop at the next top-level header after this one.
        rest = text[idx + len(marker):]
        stop = len(rest)
        for nxt in ("\n## ", "\n**Changes:**", "\n# "):
            j = rest.find(nxt)
            if 0 <= j < stop:
                stop = j
        return (marker + rest[:stop]).strip()
    return ""


def _make_planner_gate_capture_ok(
    *, capture_ref: dict,
) -> Callable:
    """Factory for the 2026-06-09 capture-ok gate.

    Returns None (PASS — short-circuits the rest of the gate chain)
    the moment `_submit_plan_capture` is non-empty. This is the
    "model called submit_plan correctly" happy path.

    Why this gate is FIRST in the composed chain
    --------------------------------------------
    Pre-2026-06-09 the composed gate ran in this order:

        gate_provider_error → gate_empty → gate_too_short → ...

    A reasoning-mode model (DeepSeek v4-pro, GLM-5, Sonnet in
    structured-output mode) that called `submit_plan` correctly
    returns `content=""` + `tool_calls=[submit_plan(args)]` +
    `reasoning_content="..."`. The captured args ARE the plan, but
    `gate_empty` fires on the empty `content` and walks the chain to
    the next model — discarding the captured plan. Every chain model
    behaves the same way → walker exhausts → error bubbles as
    "Analysis produced no output" even though every model produced a
    valid plan.

    This gate runs BEFORE `gate_empty` so a successful capture is
    never mistaken for an empty response. Behavior:

      - capture_ref non-empty  → return None (pass; downstream gates
                                 don't run).
      - capture_ref empty      → return None (let downstream gates
                                 decide; this gate is a happy-path
                                 short-circuit, not a failure path).

    Same closure-over-capture pattern as
    `_make_planner_gate_submit_plan_used`. Tests live in
    test_planner_capture_priority.py.
    """
    from v2.chain_walker import GateVerdict  # noqa: PLC0415

    def _gate(_attempt):  # noqa: ARG001  — attempt is unused; signature is the gate contract
        if capture_ref:
            # Explicit PASS short-circuits the rest of compose_gates
            # (first non-None verdict wins per chain_walker.compose_gates
            # line 285). Without this, gate_empty would fire on the
            # empty content from a reasoning-mode submit_plan call.
            return GateVerdict(passed=True)
        return None  # capture empty — let downstream gates decide

    return _gate


def _make_planner_gate_submit_plan_used(
    *, tool_offered: bool, capture_ref: dict,
) -> Callable:
    """Factory for the H4 chain-walk gate that catches "submit_plan
    was offered but the model emitted prose instead."

    Returns a callable that closes over the OFFERED flag + the
    capture dict. The chain walker calls it after each attempt; a
    non-None GateVerdict with `recoverable_with_chain=True` advances
    to the next model.

    Used by `_plan_milestone`. Extracted to module scope so it's
    testable in isolation (the call site's closure makes inline
    testing hard).

    Behavior:
      - tool_offered=False     → always returns None (legacy path).
                                 Caller has no submit_plan tool wired.
      - capture_ref non-empty  → returns None (tool was called this
                                 attempt — happy path).
      - content looks JSON-ish → returns None (the model emitted
                                 prose+JSON; the parser will recover).
      - otherwise              → recoverable failure, walks the chain.
    """
    # GateVerdict + the actual return shape live in chain_walker;
    # import lazily so this helper has no eager dependency on it
    # (and the module stays cheap to import).
    from v2.chain_walker import GateVerdict

    def _gate(_attempt):
        if not tool_offered:
            return None
        if capture_ref:
            return None
        _txt = (getattr(_attempt, "content", "") or "").strip()
        if _txt.startswith("{") or _txt.startswith("```"):
            return None
        return GateVerdict(
            passed=False,
            reason=(
                "submit_plan tool was offered but not called; "
                "content has no parseable JSON shape — likely "
                "prose-then-truncated-JSON. Walking chain."
            ),
            recoverable_with_chain=True,
        )

    return _gate


def _detect_planner_marker(plan_text: str) -> dict:
    """Detect exclusive planner-output markers.

    Contract: a response MAY start with exactly one of three markers
    on its first non-empty line:
      - NO_CHANGES_NEEDED: <reason>  → no-diff, valid outcome
      - ASK_USER: <question>         → ambiguity, user must revise
      - BLOCKED: <reason>            → planner cannot proceed
    Matching is anchored at the start of the first non-empty line —
    a mid-document mention (e.g., quoted in prose) must not trigger.
    """
    out = {
        "no_diff": False, "no_diff_reason": "",
        "ask_user": False, "ask_user_question": "",
        "blocked": False, "blocked_reason": "",
    }
    if not plan_text:
        return out
    # Find first non-empty line.
    first_line = ""
    for ln in plan_text.splitlines():
        if ln.strip():
            first_line = ln.strip()
            break
    if not first_line:
        return out
    upper = first_line.upper()
    for prefix, ok_key, reason_key in (
        ("NO_CHANGES_NEEDED:", "no_diff", "no_diff_reason"),
        ("ASK_USER:", "ask_user", "ask_user_question"),
        ("BLOCKED:", "blocked", "blocked_reason"),
    ):
        if upper.startswith(prefix):
            out[ok_key] = True
            out[reason_key] = first_line.split(":", 1)[1].strip() if ":" in first_line else ""
            break
    return _vs.augment_marker(out, plan_text)  # anchored + evidenced in customer_summary


def _session_data(session: dict) -> dict:
    d = session.get("data") or {}
    if isinstance(d, str):
        try:
            return json.loads(d)
        except Exception:
            return {}
    return d


def _set_session_ctx(session_id: str, ctx: dict) -> None:
    """Store pipeline-stage context on session.data.ctx via JSONB merge."""
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET "
            "data = COALESCE(data, '{}'::jsonb) || %s::jsonb, "
            "updated_at = NOW() "
            "WHERE id = %s",
            (json.dumps({"ctx": ctx}), session_id),
        )


async def _safe_wa_send(wa_send: Callable, phone: str, text: str, channel: str, chat_id: str):
    """Send via wa_send swallowing any exception. Returns the channel
    handle of the FIRST chunk (Slack ts / WA wamid / Telegram message_id)
    so callers that want to react to the sent message can do so. Returns
    None when wa_send returns nothing (legacy callers) or on failure."""
    try:
        return await wa_send(phone, text, channel, chat_id)
    except Exception as e:
        print(f"[spec_pipeline] wa_send failed: {e}", flush=True)
        return None


def _todo_reactions_enabled() -> bool:
    """Mirror of spec_pipeline_v2._todo_reactions_enabled — kept inline
    here to avoid a cross-module import cycle. When True, the per-stage
    chatter messages are suppressed; the per-todo announcement message
    accumulates 🔍→🗺️→🔧→✅ reactions instead."""
    return True


def _append_atlas_capsule(
    parts: list[str],
    *,
    session: dict,
    project: Optional[dict],
    project_id: str,
    expected_files: list[str],
    acceptance_check: str,
    mid_short: str,
) -> None:
    """Append the Atlas execution capsule to an executor prompt's `parts`
    list. Shared by `_run_one_serial_todo` and `_execute_milestone` so
    both executor entry points get the same Atlas grounding instead of
    one path having it and the other browsing the workspace blind via
    bash + grep.

    ── 2026-06-02 fix ──
    Pre-fix only `_run_one_serial_todo` injected the capsule;
    `_execute_milestone` (the older single-milestone executor path,
    still used by the project-group rollup at `_execute_project_group`)
    built `exec_task` without it. Result: executor on that path had
    only the plan + acceptance check to go on and fell back to bash
    grep / dotnet build / find to learn the codebase — exactly the
    failure mode the Atlas capsule was designed to prevent.

    Telemetry: when the capsule lands with non-empty `allowed` but
    `read_first=0 + facts=0`, emit a WARN-level line so empty Atlas
    graphs (the symptom of the 2026-06-02 `upsert_link` intra-project
    rejection bug, fixed in atlas/db.py) stay visible going forward
    instead of silently degrading executor quality. Flag-gated by
    `SQ_EXECUTOR_CAPSULE` (default ON — kill switch for ops).
    """
    if os.getenv("SQ_EXECUTOR_CAPSULE", "true").strip().lower() not in {"1", "true", "yes"}:
        return
    try:
        from atlas.execution_capsule import (  # noqa: PLC0415
            build_execution_capsule,
            render_execution_capsule,
        )
        _ws = (
            (project or {}).get("workspace_id")
            or session.get("workspace_id")
            or ""
        )
        _t = (
            session.get("tenant_id")
            or (project or {}).get("tenant_id")
            or ""
        )
        _capsule = build_execution_capsule(
            tenant_id=str(_t or ""),
            workspace_id=str(_ws or ""),
            project_id=str(project_id or ""),
            allowed_edit_files=expected_files,
            acceptance_check=acceptance_check or "",
        )
        _capsule_text = render_execution_capsule(_capsule)
        if not _capsule_text:
            return
        parts += [_capsule_text, ""]
        _allowed_n = len(_capsule.allowed_edit_files)
        _read_n    = len(_capsule.read_first)
        _facts_n   = len(_capsule.atlas_facts)
        _forb_n    = len(_capsule.do_not_touch_without_scope_expansion)
        _verif_n   = len(_capsule.verification_targets)
        print(
            f"[executor-capsule] milestone={mid_short} capsule injected: "
            f"allowed={_allowed_n} read_first={_read_n} forbidden={_forb_n} "
            f"facts={_facts_n} verifications={_verif_n}",
            flush=True,
        )
        if _allowed_n > 0 and _read_n == 0 and _facts_n == 0:
            # Atlas graph is empty for the touched files → executor has
            # only the file list to go on and will likely bash-grep its
            # way through the codebase. Surface so we can re-index or
            # fix the extractor instead of silently degrading.
            print(
                f"[executor-capsule] WARN milestone={mid_short} EMPTY ATLAS GRAPH "
                f"for project={project_id[:16]} (allowed={_allowed_n} files, "
                f"0 neighbors, 0 typed facts) — executor will fall back "
                f"to bash-grep / build-loop. Re-run atlas link_workspace "
                f"or check the language-specific extractor (intra-project "
                f"links require the 2026-06-02 atlas/db.py:upsert_link fix).",
                flush=True,
            )
    except Exception as _capsule_err:
        # Non-fatal: log and continue without the capsule.
        print(
            f"[executor-capsule] milestone={mid_short} skipped: "
            f"{type(_capsule_err).__name__}: {str(_capsule_err)[:160]}",
            flush=True,
        )


def _make_execution_callback(
    *,
    phone: str, channel: str, chat_id: str,
    project_name: str, tenant_id: str, wa_send: Callable,
) -> Callable:
    """Return an on_event callback for run_claude_code that turns
    pipeline events into user-facing progress messages, gated by the
    tenant's log_mode.

    Mapping:
      clone_start / clone_done / build_failed / build_blocked / commit
      / pr / done / error        → normal
      tool_start(write_file)     → normal (edits are the headline work)
      tool_start(bash/read_file) → verbose
      tool_done                  → verbose
      pipeline / preflight_status → normal (pass-through msg)

    Heartbeat: if no event fires for 15s, send '⚙️ Working... (N tool
    calls, M edits)' so the user isn't staring at silence during long
    LLM rounds or builds. Gated by normal+ so silent tenants don't
    see it.

    Modes (from v2.log_mode.MODE_LEVELS):
      silent=0  normal=1  verbose=2  debug=3
    A message at level L is shown iff tenant_mode_level >= L.
    """
    import time as _time

    try:
        from v2.log_mode import MODE_LEVELS, get_log_mode
        mode = get_log_mode(tenant_id)
    except Exception:
        mode = "normal"
    mode_level = MODE_LEVELS.get(mode, 1) if "MODE_LEVELS" in dir() else 1
    # Fallback if import failed entirely.
    if "MODE_LEVELS" not in dir():
        mode_level = 1

    # Level thresholds per kind of message.
    L_NORMAL = 1
    L_VERBOSE = 2
    L_DEBUG = 3

    state = {
        "edits": 0,
        "tools": 0,
        "last_msg": "",
        "last_sent_ts": _time.time(),
    }

    async def _on_event(event: dict) -> None:
        etype = event.get("type", "")
        data = event.get("data", {}) or {}
        msg = None
        level = L_NORMAL  # default

        if etype in ("tool_start", "tool_done"):
            state["tools"] += 1

        if etype in ("pipeline", "preflight_status"):
            msg = data.get("msg", "")
            if data.get("pr_detail"):   # a no-change reason → the request's PR (never raises)
                await __import__("v2.owner_internals", fromlist=["x"]).to_pr(phone, channel, chat_id, data["pr_detail"])
        elif etype == "clone_start":
            if not _todo_reactions_enabled():
                src = data.get("source", "")
                msg = (
                    f"🔧 Preparing *{project_name}*..."
                    if src == "local"
                    else f"📥 Cloning *{project_name}*..."
                )
        elif etype == "clone_done":
            if not _todo_reactions_enabled():
                src = data.get("source", "")
                msg = (
                    "✅ Ready. Applying changes..."
                    if src == "local"
                    else "✅ Cloned. Starting pipeline..."
                )
        elif etype == "tool_start":
            tool = data.get("tool", "")
            # Customer-visible bug 2026-05-07: hard `[:60]` truncation
            # ate the file extension on long shared-component paths
            # (e.g. `src/app/shared/components/ui-cards/course-card/
            # course-card.component.ts` truncates to `...course-card.c`
            # — identical-looking for .ts/.html/.scss). User saw 4
            # "Editing course-card.c" in a row and thought the agent
            # was looping.  Use middle-ellipsis so basename + extension
            # are always visible.
            f = _truncate_path_smart(data.get("file", "") or "", max_len=72)
            if tool == "write_file":
                state["edits"] += 1
                # Per-file editing stream is the loudest noise in the
                # channel (5-15 lines per todo). Replaced by the 🔧
                # reaction on the todo announcement — kept counter for
                # internal stats but the message itself is suppressed.
                if not _todo_reactions_enabled():
                    msg = f"✏️ [{state['edits']}] Editing `{f}`"
            elif tool == "bash":
                level = L_VERBOSE
                cmd = (data.get("input", {}) or {}).get("command", "")[:80]
                msg = f"🔧 `{cmd}`"
            elif tool == "read_file":
                level = L_VERBOSE
                msg = f"📖 Reading `{f}`"
        elif etype == "tool_done":
            level = L_VERBOSE
            t = data.get("tool", "")
            out = (data.get("output", "") or "")[:80]
            msg = f"↩️ {t}: {out}"
        elif etype == "build_failed":
            attempt = data.get("attempt", "?")
            stack = data.get("stack", "")
            err_first = (data.get("errors", "") or "").splitlines()
            err_first = err_first[0][:200] if err_first else ""
            msg = (
                f"🧱 Build failed ({stack}, attempt {attempt}) — fixing: "
                f"{err_first}"
            )
        elif etype == "build_blocked":
            stack = data.get("stack", "")
            msg = f"⛔ Build blocked on {stack} after max fix attempts — no PR opened."
        elif etype == "commit":
            n = len(data.get("files", []) or [])
            msg = f"📦 Committing {n} file(s)..."
        elif etype == "pr":
            msg = f"🔗 PR: {data.get('pr_url', '')}"
        elif etype == "error":
            level = L_VERBOSE
            msg = f"⚠️ {(data.get('msg', '') or '')[:200]}"
        elif etype == "done":
            # No customer message here. The per-todo preview
            # ("✅ Step N of M done — <project>") is the customer-facing
            # completion signal; emitting "✅ Done (N rounds, M edits)"
            # too just stacks a redundant internal-jargon line next to
            # it (2026-05-20 "WTF is this" report).
            return
        else:
            # Unknown event — debug tenants only.
            level = L_DEBUG
            if mode_level >= L_DEBUG:
                msg = f"• [{etype}] {str(data)[:120]}"

        # Heartbeat every 15s if no message came through. Plain
        # "still working" signal — no internal call/edit counters
        # (2026-05-20: "(N calls, M edits)" jargon removed).
        # When reactions are on, the 🔧 emoji on the announcement is the
        # "still working" signal — heartbeat is redundant chatter.
        now = _time.time()
        if (
            not msg
            and now - state["last_sent_ts"] > 15
            and mode_level >= L_NORMAL
            and not _todo_reactions_enabled()
        ):
            msg = f"⚙️ Working on *{project_name}*…"
            level = L_NORMAL

        if not msg:
            return
        if mode_level < level:
            return
        # Deduplicate exact repeats (but not heartbeats).
        if msg == state["last_msg"] and not msg.startswith("⚙️"):
            return
        state["last_msg"] = msg
        state["last_sent_ts"] = now
        try:
            await wa_send(phone, msg, channel, chat_id)
        except Exception as e:
            print(f"[spec_pipeline.on_event] wa_send failed: {e}", flush=True)

    return _on_event


__all__ = [
    "STATE_ANALYZING_TODOS",
    "STATE_TODOS_PENDING_APPROVAL",
    "STATE_TODOS_PENDING_CONFIRMATION",
    "STATE_PLANNING_MILESTONES",
    "STATE_PLANS_PENDING_APPROVAL",
    "STATE_PLANS_PENDING_CONFIRMATION",
    "STATE_EXECUTING_PARALLEL",
    "APPROVAL_STATES",
    "on_spec_approved",
    "on_analyses_approved",
    "on_plans_approved",
]
