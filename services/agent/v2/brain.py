"""
v2/brain.py — The single LLM decision layer.

Every inbound message — new task, feedback, approval, rejection,
revise, follow-up, chat — routes through `decide()`. It makes one
structured LLM call with full session context and returns a typed
decision that the orchestrator dispatches on.

Philosophy (from the user, direct quote):
    "everything! -> llm ! first message -> llm, feedback -> llm,
     revise -> llm, any fucking thing"

What this replaces:
  - Message intent regex in session_orchestrator_v2.py
  - Project routing heuristics (repo-name substring scoring)
  - Follow-up detection (recently-closed-session lookups + keyword match)
  - The inline "mismatch resolver" that auto-switched projects by file
    extension (killed 2026-04-15 after b2bService → Backend v1 incident)

What it does NOT replace (yet — later PRs):
  - Analysis phase (claude_runner + unified agent loop — still flagship)
  - Plan generation (flagship reasoning)
  - Execution (claude_runner writes the code)
  - GATE 1/2/3 validation (migrated in PR-3..5)

Wiring: the orchestrator calls `decide()` at message entry, then
dispatches based on `decision["next_action"]`. A feature flag
`BRAIN_ROUTING` gates rollout — off by default, can be scoped to a
single phone for safe testing.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

from v2 import brain_config as _cfg

# ── Hung-call stall guard for the brain/planner path (2026-06-13) ────────
# Root cause of the #1 spec-failure class (217+ "no heartbeat in
# planning/executing >20-30min" sweeps, pct=0): a threaded
# litellm.completion with NO request_timeout (founder rule, brain.py:484)
# can hang on a wedged socket FOREVER. `await asyncio.to_thread(...)` then
# waits indefinitely — the milestone freezes at pct=0 in `planning`, the
# work neither advances nor errors, and the stuck-sweep marks it failed
# ~20min later. The executor path already wraps its threaded completions
# in `run_with_stall_guard`; the brain/planner path did NOT — which is why
# planning-stalls are a clean, common signature.
#
# We reuse the SAME mechanism the executor uses (agent/stall_guard.py),
# NOT a hard asyncio.wait_for deadline — that would violate
# feedback_no_pipeline_timeouts (no customer-facing "Execution timed
# out"). The guard is progress-based and ON by default since
# 2026-07-10 (SQ_STALL_GUARD_ENABLED=false is the kill switch — see
# agent/stall_guard.py for the flag-schism history). A single brain
# call emits no intermediate
# ticks, so "no progress for STALL_SECONDS" correctly means "stuck".
# On stall it raises StalledError; inside walk_chain that's caught as a
# recoverable provider error → the walker tries the next model.


async def _run_brain_attempt_guarded(coro, *, label: str = "brain_call",
                                     stall_seconds: Optional[float] = None):
    """Run a threaded brain attempt under the progress-based stall guard.
    Guard is ON by default (2026-07-10; SQ_STALL_GUARD_ENABLED=false is
    the kill switch, restoring log-only watching = pre-flip behavior).
    On stall (guard enabled), StalledError propagates; the chain-walker's
    call_fn wrapper converts it to a recoverable CallAttempt(exception).

    `stall_seconds` overrides the window for a specific caller — spec_gen's
    repair funnel passes a tighter one (its calls are short JSON verdicts /
    one regen, so a 10-min window there just prolongs a hang; 2026-10-15)."""
    try:
        from agent.stall_guard import StallMonitor, run_with_stall_guard  # noqa: PLC0415
    except Exception:
        # Stall guard unavailable → run unguarded (today's behavior).
        return await coro
    # A single brain call emits no intermediate ticks, so the window must
    # be long enough that a legitimately-slow reasoning model isn't killed.
    # Default 600s (10min) — well under the 20min planning sweep, so a true
    # hang converts to a fast recoverable StalledError instead of a slow
    # swept failure. Env-tunable; the guard is a no-op unless enabled.
    _stall_s = float(
        stall_seconds if stall_seconds is not None
        else (os.getenv("SQ_BRAIN_STALL_SECONDS") or "600")
    )
    _mon = StallMonitor(stall_seconds=_stall_s, label=label)
    return await run_with_stall_guard(coro, _mon, check_interval_seconds=15.0)

# Decision schema contract ─────────────────────────────────────────────
# The LLM is REQUIRED to return valid JSON matching this shape. The
# post-parser rejects any response missing required keys and falls
# through to the old orchestrator path. Schema changes MUST be
# accompanied by a prompt update AND test coverage.
DECISION_SCHEMA_VERSION = "1"

_INTENTS = (
    "new_task",       # fresh bug report or feature request
    "feedback",       # user commenting on an in-flight task
    "revise",         # user wants the plan/analysis changed
    "approve",        # ✅ — proceed
    "cancel",         # ❌ — abort
    "followup",       # continuation of a prior task (inherit its project)
    "chat",           # conversational, no action needed
    "unclear",        # ambiguous — ask the user to clarify
)

_NEXT_ACTIONS = (
    "analyze",             # start a fresh analysis
    "replan",              # regenerate the plan with the feedback incorporated
    "execute",             # approval granted — run execution
    "cancel_session",      # user rejected — close the session
    "ask_clarification",   # send a follow-up question
    "reply",               # send the reply_text directly, no state change
    "continue_previous",   # inherit prior session's project_id, analyze
)

# ── Unified categorisation schema (2026-04-18) ────────────────────────
# BEFORE this change, "intent" was overloaded: brain used it for
# routing (new_task / feedback / approve / …), while the message
# classifier used the same field name for scope (bug_fix / feature /
# refactor / …). The DB column `project_detection.intent` received
# whichever wrote last, so the same user text would come back with
# `intent=feature` on one send and `intent=new_task` on the next.
#
# The split is now explicit:
#   * routing_class  — what to do with this MESSAGE (state-machine
#                      dispatch). Formerly called "intent" on brain.
#   * scope_class    — what entity this TASK should be tracked as
#                      (bug / task / feature). Formerly "intent" on
#                      the message classifier.
#
# Both fields live on the same BrainDecision return object. Any code
# reading the old `intent` attribute now gets `routing_class` (back-
# compat shim on the property). `scope_class` is NEW and readers must
# opt in — no accidental crossed wires.
_SCOPE_CLASSES = (
    "bug",      # single-project defect, 1–3 files
    "task",     # single or small multi-file change (feature-enabler work)
    "feature",  # multi-project / multi-story work — auto-routes to sprint
    "question", # user wants an explanation; no code change
    "chat",     # small talk, no work
    "unknown",  # classifier declines to guess
)


class BrainDecision(dict):
    """Typed wrapper with attribute access for convenience.

    See `_INTENTS` / `_SCOPE_CLASSES` for the full contract. Two
    categorisation axes are now exposed separately:

      * `routing_class` — dispatch signal (new_task / feedback / …).
      * `scope_class`   — entity scope (bug / task / feature / …).

    `intent` is kept as a deprecated alias for `routing_class` so
    existing call-sites don't break during rollout. New code must use
    `routing_class`. Anything reading `intent` expecting scope data
    (bug_fix / feature etc.) was broken already — the property below
    gives them back the correct axis.
    """

    __slots__ = ()

    @property
    def routing_class(self) -> str:
        """Dispatch signal: what the orchestrator should do with this message."""
        return self.get("routing_class") or self.get("intent") or "unclear"

    @property
    def scope_class(self) -> str:
        """Entity scope: what kind of work this message represents."""
        return self.get("scope_class") or "unknown"

    @property
    def intent(self) -> str:
        """DEPRECATED alias for routing_class. Kept for back-compat only."""
        return self.routing_class

    @property
    def project_ids(self) -> list[str]:
        return list(self.get("project_ids", []) or [])

    @property
    def continues_session(self) -> str:
        return self.get("continues_session", "") or ""

    @property
    def next_action(self) -> str:
        return self.get("next_action", "reply")

    @property
    def reply_text(self) -> str:
        return self.get("reply_text", "") or ""

    @property
    def confidence(self) -> float:
        try:
            return float(self.get("confidence", 0.0))
        except Exception:
            return 0.0

    @property
    def reasoning(self) -> str:
        return self.get("reasoning", "") or ""


# ── Prompt template ─────────────────────────────────────────────────
# Kept inline so the contract is visible in one file. If we ever want
# to A/B prompt variants, move to a prompts/ directory with a loader.
_SYSTEM_PROMPT = """You are the brain of Squad, a multi-tenant AI coding assistant.

On every inbound user message you receive:
  - the user's full conversation history (messages + prior decisions)
  - their active session state (if any)
  - the list of projects in their workspace
  - the user's role

Your job: decide (a) what the orchestrator should do with this MESSAGE
and (b) what kind of work this TASK represents. Return ONE JSON object
matching EXACTLY this schema — no prose, no markdown, no code fences.

DO NOT put any introductions describing the task or restating the
problem. DO NOT explain your reasoning before the JSON. DO NOT write
"We need to classify the user's intent…", "Let me analyze…", "The user
is asking…", "I need to look at…", or any similar preamble — none of
that. Your first character is `{` and your last character is `}`. The
`reasoning` field inside the JSON is the only place reasoning belongs.

Schema:

{
  "routing_class": "new_task | feedback | revise | approve | cancel | followup | chat | unclear",
  "scope_class":   "bug | task | feature | question | chat | unknown",
  "project_ids":   ["proj_xxx", ...],
  "continues_session": "session_id or empty string",
  "next_action":   "analyze | replan | execute | cancel_session | ask_clarification | reply | continue_previous",
  "reply_text":    "text to send to the user (empty if no reply)",
  "confidence":    0.0-1.0,
  "reasoning":     "one sentence explaining your choice"
}

## routing_class — dispatch axis
Answers: what should the orchestrator DO with this message right now?
  - new_task   — fresh problem, open a new session
  - feedback   — comment on in-flight work (not approval/revision)
  - revise     — user wants the analysis/plan changed
  - approve    — ✅ equivalent; proceed to next stage
  - cancel     — ❌ equivalent; abort
  - followup   — continuation of a recently-closed session (inherit its project)
  - chat       — small talk, no code work
  - unclear    — ambiguous, ask the user to clarify

## scope_class — entity axis
Answers: what kind of work is this TASK?
  - bug      — single defect in existing behaviour, small fix (1–3 files, 1 project)
  - task     — feature-enabler change, single project, typically <10 files, no sprint
  - feature  — multi-project OR multi-story work requiring sprint planning with
               user stories. Signals: several distinct workflows, DB schema
               changes, multiple UI areas, "unified X", "new page/section",
               "redesign", 10+ files. When in doubt between task and feature,
               pick feature — small tasks survive a sprint with one story.
  - question — user wants an explanation; no code change needed
  - chat     — small talk
  - unknown  — cannot determine from the message

routing_class and scope_class are INDEPENDENT axes. A message can be
{routing_class=new_task, scope_class=feature} (open a new sprint) or
{routing_class=approve, scope_class=feature} (user ✅'d a feature sprint).
Do not confuse the two axes.

## Rules
  1. ACTIVE session + follow-up message (refers to "it", "also fix X",
     "and", "what about", ✅/❌, or continues the same topic) →
     routing_class=feedback|approve|cancel|revise, continues_session=<id>,
     project_ids=<pinned project from that session>. NEVER re-classify
     the project on a follow-up.
  2. Fresh unrelated topic → routing_class=new_task. Decide scope_class
     from the message content.
  3. Short continuation ("I also want to fix X") after prior session
     closed → routing_class=followup, continues_session="",
     next_action=continue_previous, project_ids=<prior session's project>.
  4. If unsure about project, list multiple in project_ids and set
     confidence<0.7 so escalation fires.
  5. URL or repo path in message → ground project choice on host/path.
  6. ✅ alone on active session → routing_class=approve, next_action=execute.
  7. ❌ alone on active session → routing_class=cancel, next_action=cancel_session.
  8. Small talk → routing_class=chat, scope_class=chat, next_action=reply,
     reply_text=<short reply>.
  9. On approvals / revisions / cancellations against an active session
     whose scope_class is already known, RESTATE the active session's
     scope_class — don't re-derive. The scope axis for a single piece
     of work must not flip between messages.

reply_text MUST be empty "" unless next_action is "reply" or
"ask_clarification". When present, keep reply_text under 20 words —
this is a status acknowledgement, not an essay.

Keep reasoning to ONE sentence max.

## Examples

User message: "اريد اصلاح ماجيك بلوك للفانلز"  (no active session)
Output:
{"routing_class":"new_task","scope_class":"feature","project_ids":["proj_7bfc5c76d72f","proj_9bc6d575eefd"],"continues_session":"","next_action":"analyze","reply_text":"","confidence":0.87,"reasoning":"Multi-project rebuild of the Magic Block generator touching the AI project and the funnel app."}

User message: "✅" (active session id=abc-123, scope_class=feature)
Output:
{"routing_class":"approve","scope_class":"feature","project_ids":["proj_7bfc5c76d72f"],"continues_session":"abc-123","next_action":"execute","reply_text":"","confidence":0.99,"reasoning":"Plain approval on active feature session — restated scope_class without re-deriving."}

User message: "thanks!" (no active session)
Output:
{"routing_class":"chat","scope_class":"chat","project_ids":[],"continues_session":"","next_action":"reply","reply_text":"Anytime — let me know when the next one's up.","confidence":0.95,"reasoning":"Small-talk acknowledgement."}

Output ONLY the JSON object. No markdown, no code fences, no prose
before or after. Start with { and end with }."""


def _build_user_prompt(
    message: str,
    history: list[dict],
    active_session: dict | None,
    projects: list[dict],
    user_role: str,
) -> str:
    """Assemble the per-call user-side prompt.

    All trim limits are config-driven via v2.brain_config:
      BRAIN_HISTORY_MAX_MESSAGES / BRAIN_HISTORY_ENTRY_CHARS
      BRAIN_PROJECTS_LIST_MAX
      BRAIN_MESSAGE_MAX_CHARS

    Token budget matters — FlashX slows down past ~2k input tokens
    even though it claims 203k context. Routing decisions don't
    need the novel.
    """
    history_lines = []
    for entry in (history or [])[-_cfg.BRAIN_HISTORY_MAX_MESSAGES:]:
        role = entry.get("role", "?")
        text = (entry.get("text") or "")[:_cfg.BRAIN_HISTORY_ENTRY_CHARS]
        history_lines.append(f"  [{role}] {text}")
    history_block = "\n".join(history_lines) or "  (none)"

    proj_lines = []
    for p in (projects or [])[:_cfg.BRAIN_PROJECTS_LIST_MAX]:
        pid = p.get("id", "")
        name = p.get("name", pid)
        repos = list((p.get("repos") or {}).keys())
        # Compact one-line form: pid | name | repos
        proj_lines.append(f"  {pid} | {name} | {','.join(repos) or '-'}")
    proj_block = "\n".join(proj_lines) or "  (none)"

    if active_session:
        sess_block = (
            f"id={active_session.get('id', '')[:8]} "
            f"state={active_session.get('state', '')} "
            f"project={active_session.get('project_id', '')} "
            f"age={active_session.get('age_seconds', '?')}s"
        )
    else:
        sess_block = "none"

    return (
        f"role: {user_role or 'unknown'}\n"
        f"projects:\n{proj_block}\n"
        f"active_session: {sess_block}\n"
        f"history:\n{history_block}\n"
        f"message: {message[:_cfg.BRAIN_MESSAGE_MAX_CHARS]}"
    )


# ── JSON extraction — tolerant of code fences ────────────────────────
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _parse_decision(raw: str) -> dict:
    """Extract a JSON object from an LLM response, tolerating code fences.

    FlashX and GLM-5-Turbo wrap JSON in ```json fences sometimes — we
    strip them. Returns {} on parse failure; the caller is responsible
    for fall-through behavior.
    """
    if not raw:
        return {}
    txt = raw.strip()

    # Try code-fenced JSON first
    m = _JSON_FENCE_RE.search(txt)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass

    # Try the first balanced JSON object in the raw text
    m = _JSON_OBJECT_RE.search(txt)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass

    # Last-ditch: try the whole string
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        return {}


def _validate_decision(d: dict) -> tuple[bool, str]:
    """Check that a decision dict matches the schema contract.

    Enforces both categorisation axes:
      - routing_class in _INTENTS  (accepts `intent` as legacy alias,
                                     and normalizes it in-place so
                                     downstream code never sees both)
      - scope_class   in _SCOPE_CLASSES (defaults to "unknown" if the
                                          model omitted it — NOT a hard
                                          failure; we'd rather run with
                                          a conservative scope than
                                          reject a valid routing choice)
      - next_action   in _NEXT_ACTIONS
      - project_ids is a list
      - confidence is a number 0..1

    Returns (ok, reason). Mutates `d` in place to harden the schema
    (adds missing scope_class as "unknown", aliases legacy intent key).
    """
    if not isinstance(d, dict):
        return False, "decision is not a dict"

    # Back-compat: the old schema used "intent" for what we now call
    # routing_class. If the model returned the old key, migrate it and
    # delete the alias so there's only one field going forward.
    if "routing_class" not in d and "intent" in d:
        d["routing_class"] = d["intent"]
    # Keep "intent" populated for any legacy reader that hasn't been
    # updated yet — but it always mirrors routing_class, never diverges.
    if "routing_class" in d:
        d["intent"] = d["routing_class"]

    routing = d.get("routing_class")
    if routing not in _INTENTS:
        return False, f"unknown routing_class: {routing!r}"

    scope = d.get("scope_class")
    if scope is None:
        d["scope_class"] = "unknown"
    elif scope not in _SCOPE_CLASSES:
        return False, f"unknown scope_class: {scope!r}"

    action = d.get("next_action")
    if action not in _NEXT_ACTIONS:
        return False, f"unknown next_action: {action!r}"

    pids = d.get("project_ids")
    if not isinstance(pids, list):
        return False, "project_ids must be a list"
    conf = d.get("confidence", 0)
    try:
        conf = float(conf)
    except (TypeError, ValueError):
        return False, "confidence must be numeric"
    if conf < 0 or conf > 1:
        return False, f"confidence out of range: {conf}"
    return True, "ok"


# ── Cost estimator (for llm_decisions audit log) ─────────────────────
# Mirrors scripts/probe_models.py. Keep the two in sync; the numbers
# come from https://docs.z.ai/guides/overview/pricing.
_PRICING: dict[str, tuple[float, float]] = {
    "openai/glm-5.1":        (1.40, 4.40),
    "openai/glm-5-turbo":    (1.20, 4.00),
    "openai/glm-4.7":        (0.60, 2.20),
    "openai/glm-4.7-flashx": (0.07, 0.40),
    "openai/glm-4.7-flash":  (0.00, 0.00),
    "openai/glm-4.6":        (0.60, 2.20),
}


def _estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = _PRICING.get(model, (0.0, 0.0))
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price


# ═══════════════════════════════════════════════════════════════════
# Shared LLM-call infrastructure
# ═══════════════════════════════════════════════════════════════════
# decide() and classify() both make a single structured JSON call
# against a task-type-routed GLM model, parse the response, validate
# it, and write one row to llm_decisions for audit. The call mechanics
# (timeout, num_retries=0, thinking-disabled, token extraction, cost
# computation) live in _llm_structured_call so the two entry points
# stay thin.


def _hop_max_tokens(effective: int, model: str) -> int:
    """Clamp a chain-walk hop's max_tokens to the CURRENT model's hard cap.

    Bug it fixes (2026-06-21): the walker captured attempt-1's max_tokens once
    (e.g. deepseek-v4-pro → 384000) and reused it for every later hop, so when
    the chain walked to glm-5 (cap 131072) the provider 400'd
    ("max_tokens参数非法") and that whole rung was wasted. Re-resolve the cap
    per hop. Only ever LOWERS the value, so a caller's intentional smaller cap
    (e.g. routing's min(..., 2000)) is preserved; on any lookup error leave the
    caller's value untouched (fail-open — never raise in the hot path)."""
    try:
        from contracts.model_limits import model_out_limit  # noqa: PLC0415
        cap = model_out_limit(model)
    except Exception:  # noqa: BLE001
        return effective
    return min(effective, cap) if cap else effective


def _llm_structured_call(
    system_prompt: str,
    user_prompt: str,
    task_type: str,
    max_tokens: int | None = None,
    *,
    kind: str = "",
    # 2026-05-25 — optional tool surfacing (Phase 2 of spec_gen migration).
    # When `tools` is provided, they're passed through to litellm.
    # When `tool_call_capture` is also provided AND the model called any
    # of those tools, the FIRST call's args are written into the dict
    # (in-place). Caller checks `tool_call_capture` after this returns:
    # non-empty → model used structured tool output; empty → legacy
    # prose/JSON path applies.
    # Both default None so every existing caller (routing, classification,
    # validation, metadata, escalation) is unaffected.
    tools: Optional[list] = None,
    tool_call_capture: Optional[dict] = None,
    # Phase 3 (2026-06-22): optional () -> bool polled BETWEEN chain-walk
    # attempts. True aborts the walk immediately so a user who cancels
    # mid-spec-gen isn't made to wait out the remaining models. Defaults
    # None so every existing caller is unaffected. spec_generator builds
    # one from cancellation.check_cancelled(session_id).
    cancel_check=None,
) -> dict:
    """One structured LLM call. Returns a dict with outcome metadata.

    Keys in the returned dict:
      ok             bool  — did a JSON object come back and parse cleanly?
      parsed         dict  — the extracted JSON object (empty on failure)
      raw            str   — raw response text for audit
      error          str   — non-empty if the call failed or parse failed
      model          str   — resolved model name
      provider       str   — 'glm' | 'bedrock' | ...
      task_type      str   — echoed back for logging
      in_tokens      int
      out_tokens     int
      latency_ms     int

    All mechanics are config-driven via v2/brain_config.py:
      - request_timeout: NOT SET. Founder rule — users must never see
        "Execution timed out". Heartbeats keep the customer informed
        while a slow model thinks. Do not reintroduce this kwarg.
      - num_retries: brain-num-retries (default 0 — we handle retry
        via the escalation tier, not litellm's backoff loop)
      - max_tokens: brain-max-tokens (default 400)

    Thinking is disabled for routing/validation/escalation task types
    via _glm_kwargs so JSON lands in message.content.

    ── 2026-06-03 chain_walker migration ────────────────────────────────
    Pre-migration brain owned an inline `while _attempts < ...:` loop
    with 8 nested branches (fatal-error detect, transient-error walk,
    parse-failure capture, tool-extract, low-confidence gate, etc.) —
    ~640 lines duplicating what `v2.chain_walker.walk_chain` already
    does generically. The customer-visible bug (spec_f1288ce0fb274ea2
    on 2026-06-03) was a missing walk on low confidence; fixing it
    inline added more nesting to an already-long function.

    Post-migration brain is a thin adapter:
      - `v2.brain_attempt.brain_one_attempt(...)` runs ONE attempt
        (call + parse + tool extract + parse-failure capture +
        cost charge). All side-effects bit-for-bit preserved.
      - `v2.chain_walker.walk_chain(...)` walks the priority chain.
      - Brain-local gates compose the chain_walker primitives with
        brain's parsed-or-tool-captured semantics + the founder
        low-confidence rule (< 0.72 by default).

    The walker returns a `WalkResult`. `_unwrap_brain_walk()` translates
    it back to the legacy 10-field dict so every caller (brain.classify,
    brain.decide, spec_gen, routing, validation, escalation, etc.) sees
    no API change.
    """
    import litellm  # noqa: F401 — re-export anchor for explicit_charge migration test

    # Bug #71: brain imports private helpers (_extract_response,
    # _safe_temperature, etc.) from claude_runner. A rename in
    # claude_runner breaks brain at runtime, only when this function
    # is invoked. TODO: extract into a public llm.utils module.
    from claude_runner import (
        _extract_response,
        _get_litellm_model,
    )

    model, provider = _get_litellm_model(task_type)
    if not model:
        return {
            "ok": False, "parsed": {}, "raw": "",
            "error": f"no model available for {task_type}",
            "model": "", "provider": "", "task_type": task_type,
            "in_tokens": 0, "out_tokens": 0, "latency_ms": 0,
        }

    _verbose = (os.getenv("SQ_VERBOSE_LLM", "") or "").strip().lower() == "true"
    if _verbose:
        from v2.pipeline_log import llm_call as _bl
        from v2.pipeline_log import stage_start as _bs
        _bs(f"BRAIN_CALL ({task_type})", model=model)
        _bl(
            task_type=task_type,
            model=model,
            system_chars=len(system_prompt),
            user_chars=len(user_prompt),
            system_preview=system_prompt[:150],
            user_preview=user_prompt[:150],
        )

    # ── 2026-06-03 chain_walker migration ────────────────────────────
    # Per-attempt machinery in v2.brain_attempt; chain walking in
    # v2.chain_walker. Brain becomes ~80 lines of adapter:
    #   - call_fn(model, provider) → run one attempt via
    #     brain_attempt.brain_one_attempt, package result into a
    #     CallAttempt for the walker.
    #   - gate_fn(attempt) → compose chain_walker primitives
    #     (provider_error, low_confidence) with the brain-local rule
    #     "parsed dict OR tool_call captured = success".
    #   - max_attempts comes from brain_attempt.get_brain_max_attempts()
    #     (legacy BRAIN_FALLBACK_MAX_ATTEMPTS env var preserved).
    #
    # ROLLBACK: revert the migration commit; brain falls back to its
    # pre-2026-06-03 inline loop. Side-effects (cost rows, llm_decisions,
    # tool_call_capture) are bit-for-bit identical between paths.
    import asyncio as _asyncio  # noqa: PLC0415

    from v2.brain_attempt import (  # noqa: PLC0415
        brain_one_attempt,
        build_brain_kwargs,
        err_is_clear_programmer_bug,
        err_is_fatal_model_error,
        get_brain_max_attempts,
    )
    from v2.chain_walker import (  # noqa: PLC0415
        CallAttempt,
        GateVerdict,
        compose_gates,
        get_confidence_floor,
        walk_chain,
    )

    _max_tokens_effective = (
        max_tokens if max_tokens is not None else _cfg.BRAIN_MAX_TOKENS
    )
    # Cross-attempt accumulator — captures the FIRST non-empty raw so
    # callers' tolerant parsers (e.g. spec_generator._parse_spec_json)
    # still have something to work with after the chain exhausts. The
    # closure mutates this; the unwrap reads it at the end. Preserves
    # the pre-migration `best_raw` / `best_parsed` semantics.
    _accumulator: dict = {
        "best_raw": "",
        "best_parsed": {},
        "best_model": "",
        "best_provider": "",
    }

    async def _brain_call_fn(_model: str, _provider: str) -> CallAttempt:
        # Re-build kwargs per attempt so cross-provider state
        # (api_base, api_key, response_format) never leaks across
        # the chain — incident 2026-05-31.
        _kwargs = build_brain_kwargs(
            model=_model, provider=_provider,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_type=task_type,
            # Clamp per hop to the CURRENT model's cap (P6 fix). Without this,
            # attempt-1's cap (e.g. deepseek 384000) rode along to glm-5
            # (cap 131072) and 400'd, wasting the rung.
            max_tokens=_hop_max_tokens(_max_tokens_effective, _model),
            num_retries=_cfg.BRAIN_NUM_RETRIES,
            tools=tools,
        )
        # The walker runs us in an event-loop context. brain_one_attempt
        # is sync (litellm.completion is sync), so we offload to a
        # thread to avoid blocking the loop. Same pattern as the
        # pre-migration call site. Wrapped in the progress-based stall
        # guard (NOT a hard timeout — honors feedback_no_pipeline_timeouts)
        # so a wedged socket is cancelled as a recoverable StalledError
        # instead of hanging until the stuck-sweep. The guard is ON by
        # default (2026-07-10); SQ_STALL_GUARD_ENABLED=false is the kill
        # switch, same as the executor path.
        _attempt_result = await _run_brain_attempt_guarded(
            _asyncio.to_thread(
                brain_one_attempt,
                kwargs=_kwargs,
                task_type=task_type,
                kind=kind,
                model=_model,
                provider=_provider,
                tools=tools,
                tool_call_capture=tool_call_capture,
                parse_decision=_parse_decision,
                extract_response=_extract_response,
                verbose=_verbose,
            ),
            label=f"brain:{task_type}:{_model}",
        )

        # Carry forward the FIRST non-empty raw — preserves brain's
        # cross-attempt accumulator from the pre-migration loop.
        if _attempt_result.raw and not _accumulator["best_raw"]:
            _accumulator["best_raw"] = _attempt_result.raw
            _accumulator["best_parsed"] = _attempt_result.parsed
            _accumulator["best_model"] = _attempt_result.model
            _accumulator["best_provider"] = _attempt_result.provider

        # Extract confidence (used by the low_confidence gate).
        _conf_val = None
        _conf_raw = None
        if isinstance(_attempt_result.parsed, dict):
            _conf_raw = _attempt_result.parsed.get("confidence")
        if _conf_raw is None and isinstance(tool_call_capture, dict):
            _conf_raw = tool_call_capture.get("confidence")
        if isinstance(_conf_raw, (int, float)):
            try:
                _conf_val = float(_conf_raw)
            except (TypeError, ValueError):
                _conf_val = None

        return CallAttempt(
            model=_model,
            provider=_provider,
            content=_attempt_result.raw,
            confidence=_conf_val,
            exception=_attempt_result.exception,
            latency_ms=_attempt_result.latency_ms,
            payload=_attempt_result,
        )

    def _brain_gate_parsed_or_tool(
        attempt: "CallAttempt",
    ) -> "Optional[GateVerdict]":
        """Brain success: parsed dict OR tool_call captured. Without
        either, the walker walks (or halts if the err is a clear
        programmer bug — siblings would fail identically)."""
        _r = attempt.payload
        if _r is None:
            # payload=None means call_fn RAISED (walk_chain's defensive
            # BaseException wrap) — in practice only StalledError from
            # the stall guard, since brain_one_attempt captures its own
            # exceptions into .err. Pre-2026-07-10 we abstained here,
            # and with every other gate also abstaining (no confidence,
            # no payload) compose_gates declared the stalled attempt
            # PASSED — the walk ended on the dead model instead of
            # trying siblings, contradicting the documented intent
            # ("caught as a recoverable provider error → next model").
            # Now: recoverable failure, so a hung socket walks the chain.
            if attempt.exception is not None:
                return GateVerdict(
                    passed=False,
                    reason=(
                        f"call raised ({type(attempt.exception).__name__}): "
                        f"{str(attempt.exception)[:160]}"
                    ),
                    recoverable_with_chain=True,
                )
            return None
        _success = bool(getattr(_r, "parsed", None)) or bool(
            getattr(_r, "tool_captured", False),
        )
        if _success:
            return None
        _err = getattr(_r, "err", "") or ""
        if _err and err_is_clear_programmer_bug(_err):
            return GateVerdict(
                passed=False,
                reason=f"clear programmer bug: {_err[:160]}",
                recoverable_with_chain=False,
            )
        _reason = (
            "model rejected" if _err and err_is_fatal_model_error(_err)
            else "transient error" if _err
            else "empty or unparseable response"
        )
        return GateVerdict(
            passed=False,
            reason=f"{_reason}: {_err[:160]}" if _err else _reason,
            recoverable_with_chain=True,
        )

    def _brain_gate_input_ambiguous(
        attempt: "CallAttempt",
    ) -> "Optional[GateVerdict]":
        """spec_generation ONLY: a parsed spec whose confidence is
        catastrophically low isn't a weak model — it's an unspeccable
        request (2026-06-22 'canceled': 0.10-0.15 across glm-5.2 /
        kimi-k2.7-code / deepseek-v4-pro). HALT and flag needs_clarification
        instead of walking 4 slow reasoning models to a guaranteed empty
        spec. Other stages keep walking (a sibling genuinely may classify
        better). Env-gated: spec-ambiguity-floor, default 0.0 = OFF, so
        this is fully INERT until an operator enables + watches it in prod.
        Composed BEFORE _brain_gate_low_confidence so the catastrophic case
        halts rather than walks."""
        if task_type != "spec_generation" or attempt.confidence is None:
            return None
        # routefix point 5: raised to the confidence floor while the request's
        # target question is open — ask instead of walking to the next model.
        from v2.route_target import spec_ambiguity_floor  # noqa: PLC0415
        _afloor = spec_ambiguity_floor()
        if _afloor <= 0.0 or attempt.confidence >= _afloor:
            return None
        return GateVerdict(
            passed=False,
            reason=(
                f"input ambiguous (spec_generation): confidence "
                f"{attempt.confidence:.2f} < {_afloor:.2f} — asking the user"
            ),
            recoverable_with_chain=False,
            needs_clarification=True,
        )

    def _brain_gate_low_confidence(
        attempt: "CallAttempt",
    ) -> "Optional[GateVerdict]":
        """Founder rule (2026-06-03): parsed dict with confidence below
        the floor → walk to next model. Abstains when no confidence
        field is present (metadata, planner submit_plan, etc.)."""
        if attempt.confidence is None:
            return None
        _floor = get_confidence_floor()
        if attempt.confidence >= _floor:
            return None
        return GateVerdict(
            passed=False,
            reason=(
                f"low confidence ({attempt.confidence:.2f} < {_floor:.2f})"
            ),
            recoverable_with_chain=True,
        )

    # NOTE: NO `gate_provider_error` — `brain_one_attempt` captures
    # exceptions and writes them into `BrainAttemptResult.err`, which
    # `_brain_gate_parsed_or_tool` reads to distinguish clear
    # programmer bugs (non-recoverable) from transient errors
    # (recoverable). Adding gate_provider_error here would short-circuit
    # the programmer-bug check and walk on `missing api key`, wasting
    # LLM budget on siblings that would fail identically.
    _brain_gate = compose_gates(
        _brain_gate_parsed_or_tool,
        _brain_gate_input_ambiguous,
        _brain_gate_low_confidence,
    )

    _t0 = time.perf_counter()
    # The walker is async. _llm_structured_call is sync. Detect whether
    # we're already inside a running loop (rare — only the legacy V1
    # discovery path) and route accordingly.
    try:
        _loop = _asyncio.get_running_loop()
    except RuntimeError:
        _loop = None
    if _loop is not None and _loop.is_running():
        # Running inside an event loop — execute the walker in a worker
        # thread with its own loop so we don't deadlock.
        import concurrent.futures as _futures  # noqa: PLC0415

        def _run_walk_in_thread() -> "WalkResult":  # noqa: F821
            return _asyncio.run(
                walk_chain(
                    stage=task_type,
                    call_fn=_brain_call_fn,
                    gate_fn=_brain_gate,
                    max_attempts=get_brain_max_attempts(),
                    cancel_check=cancel_check,
                ),
            )
        with _futures.ThreadPoolExecutor(max_workers=1) as _ex:
            _walk = _ex.submit(_run_walk_in_thread).result()
    else:
        _walk = _asyncio.run(
            walk_chain(
                stage=task_type,
                call_fn=_brain_call_fn,
                gate_fn=_brain_gate,
                max_attempts=get_brain_max_attempts(),
            ),
        )

    # ── Unwrap WalkResult → legacy dict shape ────────────────────────
    # Public API unchanged: every caller still reads the 10 keys
    # below. The unwrap picks the winning attempt's payload, OR falls
    # back to the cross-attempt accumulator (preserves pre-migration
    # `best_raw` semantics for tolerant downstream parsers).
    latency_ms = int((time.perf_counter() - _t0) * 1000)

    if _walk.ok and _walk.last_attempt.payload is not None:
        _winner = _walk.last_attempt.payload
        ok_out = bool(_winner.parsed) or bool(
            tool_call_capture and tool_call_capture,
        )
        raw_out = _winner.raw
        parsed_out = _winner.parsed
        err_out = ""
        model_out = _winner.model
        provider_out = _winner.provider
        in_out = _winner.in_tokens
        out_out = _winner.out_tokens
    else:
        # Failure path. Prefer the accumulator (first non-empty raw)
        # so callers' tolerant parsers have material. Empty parsed
        # because the strict parser already rejected it.
        _last_payload = _walk.last_attempt.payload if _walk.last_attempt else None
        if _accumulator["best_raw"]:
            raw_out = _accumulator["best_raw"]
            parsed_out = _accumulator["best_parsed"]
            model_out = _accumulator["best_model"]
            provider_out = _accumulator["best_provider"]
        elif _last_payload is not None:
            raw_out = _last_payload.raw
            parsed_out = _last_payload.parsed
            model_out = _last_payload.model
            provider_out = _last_payload.provider
        else:
            raw_out = ""
            parsed_out = {}
            model_out = _walk.last_attempt.model if _walk.last_attempt else ""
            provider_out = _walk.last_attempt.provider if _walk.last_attempt else ""
        ok_out = bool(parsed_out)
        err_out = _walk.error or ("" if ok_out else "empty or unparseable response")
        # Token counts come from the LAST attempt (closest to truth).
        if _last_payload is not None:
            in_out = _last_payload.in_tokens
            out_out = _last_payload.out_tokens
        else:
            in_out = 0
            out_out = 0

    return {
        "ok": ok_out,
        "parsed": parsed_out,
        "raw": raw_out,
        "error": err_out,
        "model": model_out,
        "provider": provider_out,
        "task_type": task_type,
        "in_tokens": in_out,
        "out_tokens": out_out,
        "latency_ms": latency_ms,
        # Phase 2b: surface the walker's ambiguity escalation so the
        # caller can ASK the user instead of treating an unspeccable
        # input as a generic failure. Only ever True when an ambiguity
        # gate halted the walk.
        "needs_clarification": bool(getattr(_walk, "needs_clarification", False)),
        # Phase 3b: every model in the chain was tried and all failed —
        # lets the caller escalate honestly ("tried N models") instead of
        # a flat "try again". `attempts` = how many models were tried.
        "exhausted": bool(getattr(_walk, "exhausted", False)),
        "attempts": len(getattr(_walk, "tried", []) or []),
        # every model@provider this walk tried, in order (spec_gen outcome telemetry)
        "tried": [f"{m}@{p}" for m, p in zip(getattr(_walk, "tried", []) or [], getattr(_walk, "providers", []) or [])],
    }


def _log_llm_result(
    result: dict,
    *,
    kind: str,
    prompt_preview: str,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    escalated: bool = False,
    confidence_key: str = "confidence",
) -> None:
    """Write one row to llm_decisions. Never raises.

    Truncation limits come from v2.brain_config so operators can
    tune row size without a code change.
    """
    try:
        import db as _db
    except Exception:
        return
    cost = _estimate_cost(result["model"], result["in_tokens"], result["out_tokens"])
    confidence = 0.0
    if result.get("ok"):
        try:
            confidence = float((result["parsed"] or {}).get(confidence_key, 0) or 0)
        except Exception:
            confidence = 0.0
    try:
        _db.log_llm_decision(
            kind=kind,
            task_type=result["task_type"],
            model=result["model"],
            provider=result.get("provider", ""),
            decision=result.get("parsed") or {},
            confidence=confidence,
            prompt_preview=prompt_preview[:_cfg.BRAIN_LOG_PROMPT_MAX],
            response_raw=(result.get("raw", "") or "")[:_cfg.BRAIN_LOG_RESPONSE_MAX],
            input_tokens=result.get("in_tokens", 0),
            output_tokens=result.get("out_tokens", 0),
            cost_usd=cost,
            latency_ms=result.get("latency_ms", 0),
            session_id=session_id,
            phone=phone,
            tenant_id=tenant_id,
            escalated=escalated,
            error=result.get("error", ""),
        )
    except Exception:
        pass


# ── Generic classify() helper ───────────────────────────────────────
# Used by every gate validator (GATE 1/2/3) and any future yes/no or
# pick-one classifier. Takes a purpose-specific system prompt + user
# prompt, returns a parsed dict matching the caller's schema.
#
# Why not build a schema system? The validators each need different
# fields (is_valid, is_refusal, matches_project, etc.). A generic
# schema validator would need to be per-call-site anyway. Instead:
# each call site defines its own schema in the prompt, and the
# response is a free-form dict the caller interprets. Keeps the
# helper simple and the contracts close to their call sites.


# ─────────────────────────────────────────────────────────────────────
# Public chain-walk wrapper — single entry point for ALL pipeline
# stages that pick a model via stage_model_config.
# ─────────────────────────────────────────────────────────────────────
#
# Pre-2026-06-04 the codebase had TWO patterns for "walk the chain":
#
#   (a) brain._llm_structured_call (used by classify, decide, spec_gen,
#       clarification, routing, validation, escalation, metadata, …).
#       Walks internally via brain_attempt + chain_walker.walk_chain.
#
#   (b) v2.chain_walker.walk_chain (used directly by the planner wrap
#       in spec_pipeline._plan_milestone).
#
# Both do the same thing — pick a model, run a call, gate the output,
# walk on failure. Two implementations of one policy => future
# requirements (rate-limit chain attempts, log every walk, add a
# per-tenant circuit breaker) would land in two places. Engineers
# reading the codebase would ask "should I use brain or chain_walker
# for my new stage?" and the answer would be "either, they do the
# same thing." That's exactly the cognitive load the founder rule
# was supposed to remove.
#
# `run_with_chain` is the single public entry point for the (b)-shaped
# callers (stages that need a CUSTOM call_fn — e.g. the planner runs
# `run_unified_analysis`, not a simple JSON LLM call). It's a thin
# delegate to v2.chain_walker.walk_chain so the implementation stays
# in one place; the public API moves to brain so the rule is one
# rename away from being enforced by import: "any stage that picks a
# model from stage_model_config calls brain."
#
# `chain_walker` becomes brain's private dependency. New external
# callers must go through brain.


async def run_with_chain(
    *,
    stage: str,
    call_fn,
    gate_fn,
    max_attempts=None,
    cancel_check=None,
    start_model=None,
):
    """Walk the priority chain for `stage` until `gate_fn` passes.

    Thin async delegate to `v2.chain_walker.walk_chain` — brain owns
    the public surface so every pipeline stage has ONE place to do
    chain-walked LLM calls. Same arguments, same return shape
    (`v2.chain_walker.WalkResult`) — no behavior change vs. calling
    `walk_chain` directly. The point is the import, not the
    semantics: ANY new stage that picks a model from
    `stage_model_config` calls THIS, not chain_walker.

    For simple JSON LLM calls use `brain._llm_structured_call`
    (already routes through chain_walker internally). Use
    `run_with_chain` when you need a CUSTOM `call_fn` — e.g. the
    planner runs `run_unified_analysis` instead of `litellm.completion`,
    spec_generator may want different post-processing, etc.

    Parameters mirror `chain_walker.walk_chain`:
      stage         → stage_model_config key (e.g. "planning")
      call_fn       → async (model, provider) → CallAttempt
      gate_fn       → CallAttempt → GateVerdict (compose_gates(...) helps)
      max_attempts  → cap walk depth (default from env / chain_walker)
      cancel_check  → optional () → bool. Halts walk between attempts
                      on True (used for user-cancel so we don't burn
                      the chain on a customer who pressed ❌).

    Returns the same `WalkResult` chain_walker.walk_chain returns —
    callers unwrap `.last_attempt.payload` to their stage-native shape.
    """
    from v2.chain_walker import walk_chain as _walk  # noqa: PLC0415
    return await _walk(
        stage=stage,
        call_fn=call_fn,
        gate_fn=gate_fn,
        max_attempts=max_attempts,
        cancel_check=cancel_check,
        start_model=start_model,
    )


def classify(
    system_prompt: str,
    user_prompt: str,
    *,
    kind: str,
    task_type: str = "validation",
    escalate_on_fail: bool = True,
    max_tokens: int | None = None,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
) -> dict:
    """Run a single structured LLM classification call.

    `system_prompt` should describe the task, the JSON schema the LLM
    must return, and any rules. `user_prompt` should contain the
    actual inputs (analysis text, file paths, etc.).

    Returns the parsed JSON dict on success, or {} on total failure.
    Every call is logged to llm_decisions regardless of outcome.

    On LLM/network failure OR parse failure:
      - If escalate_on_fail=True (default), retries on task_type=
        'escalation' (GLM-5-Turbo → GLM-5.1 → GLM-4.6).
      - If both primary and escalation fail, returns {} and the
        caller MUST decide how to handle it (fall back to a safe
        default, or block the pipeline with a clear error).

    Typical call site:

        result = classify(
            system_prompt=ANALYSIS_GATE_PROMPT,
            user_prompt=f"Analysis to validate:\\n{analysis_text}",
            kind="gate1_analysis",
            task_type="validation",
            session_id=sid,
            phone=phone,
        )
        if not result:
            return False, "gate1 classify failed"
        return bool(result.get("valid")), result.get("reason", "")
    """
    # ── 2026-05-16 P2 #8: ensure cost.context carries tenant_id ──────
    # `_llm_structured_call` invokes litellm.completion; the cost.hook
    # wrapper snapshots cost.context into kwargs.metadata at call time.
    # Many callers of `classify` (gates, intent_router, classify_cache,
    # clarification, emoji_normalize, …) never set cost.context, so
    # those LLM rows land with tenant_id=NULL — 277 rows / $5.81 of
    # 92% untagged spend across the May 16 prod sample.
    # Fix: `classify` and `decide` accept tenant_id already; push it
    # into the cost.context here so every downstream litellm call is
    # tagged. `update` preserves any existing context the caller did
    # set (e.g. spec_id from spec_pipeline) — only fills in what's
    # missing. `stage` defaults to the kind for fine-grained billing.
    from cost import context as _cost_ctx_brain_call  # noqa: PLC0415
    _cost_token_brain = _cost_ctx_brain_call.update(
        tenant_id=tenant_id or None,
        stage=kind or task_type or None,
    )
    try:
        primary = _llm_structured_call(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_type=task_type,
            max_tokens=max_tokens,
        )
        _log_llm_result(
            primary, kind=kind, prompt_preview=user_prompt,
            session_id=session_id, phone=phone, tenant_id=tenant_id,
            escalated=False,
        )

        if primary["ok"]:
            return primary["parsed"]

        if not escalate_on_fail:
            return {}

        escalated = _llm_structured_call(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_type="escalation",
            max_tokens=max_tokens,
        )
        _log_llm_result(
            escalated, kind=kind, prompt_preview=user_prompt,
            session_id=session_id, phone=phone, tenant_id=tenant_id,
            escalated=True,
        )

        return escalated["parsed"] if escalated["ok"] else {}
    finally:
        _cost_ctx_brain_call.reset(_cost_token_brain)


# ── Core entry point ────────────────────────────────────────────────
# Escalation threshold comes from v2.brain_config.BRAIN_ESCALATION_THRESHOLD
#. The previous
# hardcoded 0.7/0.6 number was a magic constant.


def decide(
    message: str,
    history: list[dict] | None = None,
    active_session: dict | None = None,
    projects: list[dict] | None = None,
    user_role: str = "",
    *,
    session_id: str = "",
    phone: str = "",
    tenant_id: str = "",
    escalation_threshold: float | None = None,
    kind: str = "brain",
) -> BrainDecision:
    """
    Run the brain on one inbound message. Returns a BrainDecision.

    Contract:
      - On LLM/network failure: returns BrainDecision with intent='unclear',
        next_action='reply', confidence=0.0, reasoning='<error>'.
        The caller MUST fall through to the legacy orchestrator path
        when confidence is 0 AND next_action is 'reply' — or when the
        feature flag is off.
      - On low-confidence (< escalation_threshold) primary responses,
        the call is retried on task_type='escalation'. Both attempts
        are logged to llm_decisions.
      - Every call — success, failure, escalated — writes one row to
        llm_decisions so cost and correctness are auditable.
    """
    history = history or []
    projects = projects or []

    if escalation_threshold is None:
        escalation_threshold = _cfg.BRAIN_ESCALATION_THRESHOLD

    # Idempotency cache. Same message + same phone + same active
    # session, within a 5-min bucket, returns the previous decision
    # verbatim. Fixes the "same Arabic text gets 4 different labels
    # across 5 sends" incident (2026-04-18). A redial from the user
    # is a routing primitive, not a signal to re-classify.
    _cached = None
    try:
        from v2 import classify_cache as _cc
        _active_sid = (active_session or {}).get("id", "") if active_session else ""
        _cached = _cc.get(phone, message, session_id=_active_sid, tenant_id=tenant_id or "", ctx=_cc.context(projects, user_role))
    except Exception as _cc_err:
        # Cache failures must never block a classification — this is
        # a best-effort optimisation, not a correctness gate.
        print(f"[brain] classify_cache lookup failed: {_cc_err}", flush=True)
        _cached = None
    if _cached:
        return BrainDecision(_cached)

    user_prompt = _build_user_prompt(
        message=message,
        history=history,
        active_session=active_session,
        projects=projects,
        user_role=user_role,
    )

    # ── 2026-05-16 P2 #8: ensure cost.context carries tenant_id ──────
    # See classify()'s matching block — same rationale. `decide()` is
    # called by session_orchestrator / clarification / intent_router
    # before a spec exists, so the only id we have is tenant_id from
    # the message-handler chain. Push it into cost.context so the
    # cost.hook wrapper tags every routing-tier LLM row.
    from cost import context as _cost_ctx_decide  # noqa: PLC0415
    _cost_token_decide = _cost_ctx_decide.update(
        tenant_id=tenant_id or None,
        stage=kind or "routing",
    )
    # NOTE: the `finally:` for this token is at the bottom of decide()
    # (after the cache write) — see `_cache_and_return` wrapping.

    try:
        # Primary: routing tier. decide() needs extra validation (checks
        # the decision matches _INTENTS/_NEXT_ACTIONS enums) that the
        # generic classify() helper doesn't do, so we call _llm_structured_call
        # directly and run _validate_decision post-hoc.
        primary = _llm_structured_call(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            task_type="routing",
        )
        if primary["ok"]:
            ok, _ = _validate_decision(primary["parsed"])
            if not ok:
                primary["ok"] = False
        _log_llm_result(
            primary, kind=kind, prompt_preview=user_prompt,
            session_id=session_id, phone=phone, tenant_id=tenant_id,
            escalated=False,
        )

        should_escalate = (
            (not primary["ok"])
            or float((primary.get("parsed") or {}).get("confidence", 0)) < escalation_threshold
        )

        def _cache_and_return(decision_dict: dict) -> BrainDecision:
            """Final hop — stash the decision in the idempotency cache so
            immediate re-sends of the same message reuse this result, and
            return the typed wrapper. Centralising this avoids 4 cache
            writes scattered across the function body."""
            try:
                from v2 import classify_cache as _cc
                _active_sid = (active_session or {}).get("id", "") if active_session else ""
                _cc.put(phone, message, decision_dict, session_id=_active_sid, tenant_id=tenant_id or "", ctx=_cc.context(projects, user_role))
            except Exception as _cc_err:
                print(f"[brain] classify_cache write failed: {_cc_err}", flush=True)
            return BrainDecision(decision_dict)

        if should_escalate:
            escalated = _llm_structured_call(
                system_prompt=_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                task_type="escalation",
            )
            if escalated["ok"]:
                ok2, _ = _validate_decision(escalated["parsed"])
                if not ok2:
                    escalated["ok"] = False
            _log_llm_result(
                escalated, kind=kind, prompt_preview=user_prompt,
                session_id=session_id, phone=phone, tenant_id=tenant_id,
                escalated=True,
            )
            if escalated["ok"]:
                return _cache_and_return(escalated["parsed"])
            if primary["ok"]:
                return _cache_and_return(primary["parsed"])
            # Total failure — do NOT cache the fallback. A transient LLM
            # outage shouldn't poison future calls with `unclear`; fresh
            # retries should hit the LLM again once it's healthy.
            return BrainDecision({
                "routing_class": "unclear",
                "scope_class": "unknown",
                "intent": "unclear",  # legacy alias
                "project_ids": [],
                "continues_session": "",
                "next_action": "reply",
                "reply_text": "",
                "confidence": 0.0,
                "reasoning": f"brain failed: primary={primary.get('error','')[:100]} escalation={escalated.get('error','')[:100]}",
            })

        return _cache_and_return(primary["parsed"])
    finally:
        _cost_ctx_decide.reset(_cost_token_decide)


# ── Feature flag helpers ────────────────────────────────────────────
# Brain routing is controlled by the BRAIN_ROUTING env var.
# Default when unset: OFF — explicit opt-in only. Production deploys
# set BRAIN_ROUTING=true in /var/app/current/.env.
#
# The allowlist mechanisms (env + file) are for staged rollout ONLY.
# When BRAIN_ROUTING is unset and an allowlist is present, brain
# routing is enabled ONLY for the listed phones — everyone else off.
# This matches the original PR-2 semantics and is what the user
# explicitly asked for.
# Bug #63: env-tunable so the brain-routing phone list works on local
# dev (no /app dir) and non-Docker deploys.
_BRAIN_FLAG_FILE = os.getenv("BRAIN_FLAG_FILE_PATH", "/app/.brain_routing_phones")


def _read_flag_file_phones() -> set[str]:
    """Read an optional phone allowlist from /app/.brain_routing_phones.

    One phone per line, or comma-separated. Used for staged rollout
    without container recreation. Delete the file to disable.
    """
    try:
        with open(_BRAIN_FLAG_FILE) as _f:
            raw = _f.read()
    except FileNotFoundError:
        return set()
    except Exception:
        return set()
    phones: set[str] = set()
    for line in raw.splitlines():
        for part in line.split(","):
            p = part.strip()
            if p and not p.startswith("#"):
                phones.add(p)
    return phones


def brain_routing_enabled_for(phone: str) -> bool:
    """Check whether BRAIN_ROUTING should apply to this phone.

    Precedence (matches the original PR-2 semantics — NO semantic
    tricks, NO hidden defaults):
      1. BRAIN_ROUTING=true  → ON for every phone
      2. BRAIN_ROUTING=false → OFF for every phone
      3. BRAIN_ROUTING unset + BRAIN_ROUTING_PHONES env set → ON only
         for the listed phones, OFF for everyone else
      4. BRAIN_ROUTING unset + /app/.brain_routing_phones file present
         → ON only for listed phones, OFF for everyone else
      5. default (nothing set) → OFF

    To enable brain routing globally in production, set
    BRAIN_ROUTING=true in the container's .env file. Nothing else.
    """
    flag = (os.getenv("BRAIN_ROUTING", "") or "").strip().lower()
    if flag in ("true", "1", "on", "yes"):
        return True
    if flag in ("false", "0", "off", "no"):
        return False

    # Env var allowlist (staged rollout)
    allowlist_env = (os.getenv("BRAIN_ROUTING_PHONES", "") or "").strip()
    if allowlist_env:
        phones = {p.strip() for p in allowlist_env.split(",") if p.strip()}
        return bool(phone) and phone in phones

    # File-based allowlist (hot-patch rollout)
    file_phones = _read_flag_file_phones()
    if file_phones:
        return bool(phone) and phone in file_phones

    # Default: OFF. Explicit opt-in via env var only.
    return False


async def classify_preview_reply(text: str, model: str = "") -> dict:
    """Classify a user reply to a preview URL message.

    Returns:
        {"intent": "approved"}  — user is happy, proceed to next todo
        {"intent": "feedback", "feedback": "<extracted feedback text>"}
        {"intent": "cancel"}    — user wants to stop

    Works for any language — no regex, pure LLM judgment.
    """
    import asyncio as _asyncio

    # NB: the `model` parameter is intentionally ignored — model
    # selection happens inside _llm_structured_call via task_type
    # ("preview_classify") which routes through stage_model_config.
    # The previous inline `_model = model or os.getenv("SQ_MODEL_ANALYSIS") or ...`
    # was dead code (never passed downstream) and has been removed
    # along with the rest of the SQ_MODEL_* fallback path.

    system = (
        "You are a preview approval classifier. "
        "The user was sent a preview URL of a software change and replied with a message. "
        "Classify their reply into exactly one of:\n"
        "  approved  — they are satisfied (e.g. 'looks good', 'done', 'ok', 'perfect', "
        "'شكراً تمام', 'super', 'oui', any positive/acceptance signal)\n"
        "  feedback  — they have corrections, questions about the change, or requests to fix something\n"
        "  cancel    — they explicitly want to stop or cancel the whole task\n\n"
        "Reply with ONLY valid JSON, no markdown, no explanation:\n"
        '{"intent": "approved"}\n'
        'or {"intent": "feedback", "feedback": "<their feedback verbatim>"}\n'
        'or {"intent": "cancel"}'
    )

    # asyncio.to_thread auto-propagates contextvars (3.10+).
    # _llm_structured_call's signature is (system_prompt, user_prompt,
    # task_type, max_tokens) — no `model` or `temperature` kwargs. The
    # function picks model internally based on `task_type` via
    # stage_model_config. Passing model=/temperature= here used to
    # crash every "ok" preview reply with TypeError, which the
    # main.handle_message exception handler surfaced as the generic
    # error_spec_failed message ("ما قدرنا نحلل طلبك") — verified
    # session 99ef429b on 2026-05-04 12:20.
    #
    # Returns a dict with keys: ok / parsed / raw / error / model / ...
    # (NOT a JSON string — the local var was misleadingly named `raw`.)
    result = await _asyncio.to_thread(
        _llm_structured_call,
        task_type="preview_classify",
        system_prompt=system,
        user_prompt=f"User reply: {text}",
    )

    if isinstance(result, dict) and result.get("ok"):
        parsed = result.get("parsed") or {}
        if isinstance(parsed, dict) and parsed.get("intent") in (
            "approved", "feedback", "cancel",
        ):
            return parsed

    # Fallback: treat anything short and positive as approved
    _lower = (text or "").lower().strip()
    _positive = {"ok", "done", "yes", "good", "great", "perfect", "looks good",
                 "approved", "proceed", "continue", "next", "go", "تمام", "موافق", "حسنا"}
    if _lower in _positive or len(_lower) <= 5:
        return {"intent": "approved"}
    return {"intent": "feedback", "feedback": text}


__all__ = [
    "DECISION_SCHEMA_VERSION",
    "BrainDecision",
    "decide",
    "classify",
    "classify_preview_reply",
    "brain_routing_enabled_for",
]
