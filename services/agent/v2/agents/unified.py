"""
v2/agents/unified.py — QueryEngine with Full Claude Code Patterns

All 8 patterns from Claude Code's architecture:
  1. Auto-compaction: summarize old turns when context fills
  2. Context collapse: free Level 1 — mark old messages collapsed before compaction
  3. Streaming tool execution: start tools as they stream from LLM
  4. Tool result budget: persist large results to disk
  5. Bash command classification: grep/cat/find safe for parallel
  6. Bash exit code semantics: grep exit 1 = no matches, NOT error
  7. Output token recovery: escalate to 64K + multi-turn retry
  8. Fuzzy file relevance: score files by name match quality
"""

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from identity.github_token import (
    NoGitHubTokenError,
    get_github_token,
    require_github_token,
)
from v2 import attachment_context
from v2.tools import sibling_tools

# ═══════════════════════════════════════════════════════════════════════
# Tool classification
# ═══════════════════════════════════════════════════════════════════════

READ_ONLY_TOOLS = frozenset({
    "search_codebase", "read_file", "read_file_preview", "read_full_file",
    "list_directory", "find_files", "find_usages", "get_diff",
    "get_recent_commits",
})

MUTATION_TOOLS = frozenset({"write_file", "bash"})

# Bash commands safe for parallel (read-only)
BASH_READ_COMMANDS = frozenset({
    "grep", "rg", "ag", "ack", "find", "cat", "head", "tail",
    "wc", "ls", "tree", "du", "file", "which", "type",
    "jq", "awk", "cut", "sort", "uniq", "diff", "stat",
})

BASH_READ_MULTI = frozenset({
    "git log", "git show", "git diff", "git blame", "git status",
    "git branch", "git tag", "git rev-parse",
})

# Bash commands where exit code 1 is NOT an error
BASH_EXIT1_OK = {
    "grep": "No matches found",
    "rg": "No matches found",
    "find": "Some directories inaccessible",
    "diff": "Files differ",
    "test": "Condition is false",
    "[": "Condition is false",
}

MAX_PARALLEL = 10
MAX_TOOL_RESULT_CHARS = 80_000     # A2 (2026-05-12) lowered from 150K. Big file
                                   # reads get trimmed harder; full bodies were
                                   # piling up to 292K-449K tokens of input on
                                   # planning calls (50-145s wall-clock each).
LARGE_RESULT_THRESHOLD = 300_000   # Spill to disk only for truly massive results

# Compaction thresholds — Gemini has 1M tokens (~4M chars), Sonnet has 200K (~800K chars)
COMPACT_THRESHOLD_CHARS = 1_200_000  # A2: lowered from 2M (~300K tokens). At this
                                     # size we LLM-compact instead of just collapsing.
# A2 (2026-05-12) lowered from 600K → 250K (~62K tokens). At 600K the
# observed planning-stage call already hit 292K input tokens on round 1
# with 0 collapses fired. Lower threshold = collapse engages sooner on
# the second-or-later round, killing the runaway growth that drove
# planning calls to 449K tokens / 145s. Collapse is free and idempotent.
COLLAPSE_THRESHOLD_CHARS = 200_000   # A2/2026-07-18: 250K→200K (~50K tokens).
                                     # Founder cost review: the analysis/planning
                                     # loop ran 24–43 rounds with 0 collapses at
                                     # 470–750K-token GATES (the SUM across rounds)
                                     # — each single round stayed under the old
                                     # 250K-char trigger, so stale tool bodies were
                                     # re-sent every round. Lower trigger + keep the
                                     # last N rounds full = the CL4R1T4S lean-context
                                     # discipline (trim STALE tool output, keep
                                     # RECENT reasoning; the model can re-read). Both
                                     # thresholds are ops-tunable live (no redeploy)
                                     # via `collapse_threshold_chars` /
                                     # `compact_threshold_chars` — see _ctx_threshold.
COMPACT_MAX_FAILURES = 3

# Ops-tunable context thresholds (2026-07-18). Same live-knob pattern as
# stage_rounds max_rounds:<stage> — an operator can dial collapse/compaction
# aggressiveness from ops WITHOUT a redeploy, clamped to a safe range so it can
# never be set to 0 (which would collapse every round and gut plan quality).
_CTX_FLAG_DEFAULTS: dict[str, int] = {
    "collapse_threshold_chars": COLLAPSE_THRESHOLD_CHARS,
    "compact_threshold_chars":  COMPACT_THRESHOLD_CHARS,
}
_CTX_FLAG_BOUNDS: dict[str, tuple[int, int]] = {
    "collapse_threshold_chars": (80_000, 400_000),    # ~20K–100K tokens
    "compact_threshold_chars":  (400_000, 4_000_000),  # ~100K–1M tokens
}


def _ctx_threshold(flag_key: str) -> int:
    """Effective char threshold for `flag_key` — the ops override if set, else
    the historical default, clamped to a safe range. Never raises."""
    default = _CTX_FLAG_DEFAULTS[flag_key]
    try:
        from flags import get as _flag_get
        raw = _flag_get(flag_key, default=str(default))
        val = int(str(raw).strip())
    except Exception:
        return default
    lo, hi = _CTX_FLAG_BOUNDS[flag_key]
    return max(lo, min(hi, val))

# Output token recovery
MAX_OUTPUT_TOKEN_RETRIES = 3


# ═══════════════════════════════════════════════════════════════════════
# Result types
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class UnifiedResult:
    ok: bool
    analysis: str = ""
    has_changes: bool = True
    error: str = ""
    rounds: int = 0
    tool_calls: int = 0
    duration_seconds: float = 0
    compactions: int = 0
    collapses: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model: str = ""
    # How many tool calls actually surfaced source code (>= _MIN_BODY_CHARS).
    # Surfaced OUT of the engine so the pipeline finalization chokepoint can gate
    # on the wording-independent fact "did the planner open ANY source?" instead
    # of guessing from block phrasing. 0 == the planner concluded/blocked blind.
    code_exposure: int = 0


@dataclass
class ToolExecution:
    tool_call_id: str
    name: str
    args: dict
    result: str = ""
    duration: float = 0
    is_read_only: bool = True


def _log_unified_decision(
    *,
    task_type: str,
    model: str,
    ok: bool,
    error: str = "",
    in_tok: int = 0,
    out_tok: int = 0,
    rounds: int = 0,
    latency_ms: int = 0,
    session_id: str = "",
    tenant_id: str = "",
) -> None:
    """Persist ONE summary row per agentic run to llm_decisions so the
    ANALYSIS and PLANNING stages are queryable by task_type.

    The engine's per-round reasoning calls go to the `costs` table +
    pipeline_log but NOT llm_decisions, so before this `task_type=
    'planning'` had zero rows and analysis reasoning was conflated with
    quick_llm helper rows. kind='agentic_run' distinguishes these from
    quick_llm / tool_call / gate rows. Best-effort — telemetry only,
    never breaks the call (log_llm_decision itself never raises, but the
    provider-derivation is wrapped too)."""
    try:
        from db import log_llm_decision  # noqa: PLC0415
        _m = (model or "").lower()
        # Coarse provider tag from the litellm model string.
        if _m.startswith("bedrock_mantle"):
            _prov = "bedrock_mantle"
        elif _m.startswith("bedrock"):
            _prov = "bedrock"
        elif "deepseek" in _m:
            _prov = "deepseek_direct"
        elif "glm" in _m or "zhipu" in _m:
            _prov = "zhipu_direct"
        elif "kimi" in _m or "moonshot" in _m:
            _prov = "moonshot_direct"
        else:
            _prov = ""
        log_llm_decision(
            kind="agentic_run",
            task_type=task_type or "analysis",
            model=model or "",
            provider=_prov,
            input_tokens=int(in_tok or 0),
            output_tokens=int(out_tok or 0),
            latency_ms=int(latency_ms or 0),
            session_id=session_id or "",
            tenant_id=tenant_id or "",
            error=error or "",
            decision={"ok": bool(ok), "rounds": int(rounds or 0)},
        )
    except Exception:
        # Telemetry must never break a real LLM run.
        pass


# ═══════════════════════════════════════════════════════════════════════
# Convergence discipline (P1.1/P1.2) — canary/ops-gated, suffix-zone
# ═══════════════════════════════════════════════════════════════════════
#
# The measured failure mode is ~63.5% WASTED reasoning rounds (planning
# re-runs ~3× per spec; 60-67% of rounds add nothing). The base prompt
# actively pushes MORE exploration ("Do NOT stop investigation early")
# with no convergence signal. This block is the fix — phrased as a POSITIVE
# recipe (a bare prohibition can backfire), appended in the SUFFIX zone so
# it is byte-stable across the rounds of one run (the whole `system` gets a
# single cache breakpoint at its end; the volatile per-milestone context is
# appended AFTER this block, so cache-read stays ~99% within an arm), applied
# ONLY to the agentic reasoning stages, and gated behind the
# `convergence_discipline` flag (default OFF → an untouched deploy is a
# behavioural no-op). Promotion evidence must come from PER-SPEC randomized
# A/B (see eval/convergence_baseline_2026-07-15.md) — a per-tenant flag flip
# is only a first safety smoke, not proof.
_CONVERGENCE_BLOCK = (
    "\n\n## Convergence — stop when the change is verified, not when it is plausible\n"
    "- Stop investigating the moment you can name the exact file(s) AND the "
    "change AND you have CONFIRMED it addresses the root cause, not a symptom. "
    "Acting on your first plausible guess is not convergence — if you are "
    "guessing, read the ONE thing that would confirm it, then stop.\n"
    "- Once the change is verified, more exploration is waste, not depth. Do "
    "not keep reading just to feel thorough.\n"
    "- Do not repeat identical work: re-reading the SAME lines, or re-running "
    "the SAME query with the same terms, adds nothing. A different part of a "
    "file, or a different query, is fine — but know the NEW fact you are after.\n"
    "- Every tool call must earn its place: before you make one, know in a "
    "word why it is necessary and what new fact it will give you.\n"
)


def _convergence_discipline_block(
    task_type: str, tenant_id: str = "", session_id: str = "", spec_id: str = "",
) -> str:
    """Return the convergence suffix for the agentic reasoning stages when this
    call is in the ON arm, else "". Routing goes through convergence_measure:
    per-SPEC randomized in experiment mode (convergence-measure, the only
    mode that yields promotion evidence + a spine event), else the per-tenant
    `convergence_discipline` rollout flag. Never raises — a store hiccup must
    not change prompt behaviour."""
    if task_type not in ("analysis", "planning"):
        return ""
    try:
        from v2.orchestration import convergence_measure
        if not convergence_measure.convergence_active(
            session_id=session_id, spec_id=spec_id,
            tenant_id=tenant_id, stage=task_type,
        ):
            return ""
    except Exception:
        return ""
    return _CONVERGENCE_BLOCK


# ═══════════════════════════════════════════════════════════════════════
# Executor honesty invariants (Phase 3) — flag-gated, suffix-zone, EXECUTION only
# ═══════════════════════════════════════════════════════════════════════
#
# An audit of the leaked Devin/Codex system prompts found three invariants they
# enforce IN-PROMPT that Squad only enforced POST-HOC (the shipped
# `_settle_no_changes` catch, the drop-verify file-identity guard, red→green
# proof). Encoding them at the EXECUTION stage tells the model the rule while it
# is still writing code, instead of catching the lie after the fact:
#   1. PR-STATE INVARIANT (Codex): no code delta → say so, do NOT force a PR;
#      never a committed change without a PR, never a PR with no committed change.
#   2. TRUTHFUL CHECKLIST (Devin): no fabricated data/tests, no weakening code to
#      pass a check, no presenting unverified code as working; stuck → escalate.
#   3. NEVER MODIFY A TEST TO PASS (Devin): a failing test is the spec — fix the
#      code, not the test, unless the task explicitly asks to change the test.
# Phrased as POSITIVE recipes (a bare prohibition can backfire). Appended in the
# SUFFIX zone so it is byte-stable per (flag, task_type) and never touches the
# cacheable prefix. Gated behind the `executor_honesty` runtime flag (per-tenant
# supported, default OFF → an untouched deploy is a behavioural no-op), and
# applied ONLY to task_type=="execution".
#
# ⚠️ PROMOTION BLOCKED (adversarial review 2026-07-15) — safe to MERGE default-OFF
# (true no-op), but do NOT flip `executor_honesty` on until BOTH: (a) the
# structured executor terminal `submit_execution_done` is enabled
# AND gains an "already-present / no-changes" status
# so invariant 1's "no PR" maps to a PASS, not the failure `_execute_milestone`
# records for a no-PR milestone; and (b) a per-spec randomized measurement gate
# exists (a `honesty_measure` analogue of convergence_measure) — this touches the
# money-path terminal (PR/completion), so a per-tenant flip is riskier than the
# convergence experiment and is not promotion evidence.
_EXECUTOR_HONESTY_BLOCK = (
    "\n\n## Honesty invariants — ship the truth, not a green checkmark\n"
    "- Match PR state to real changes. If your edits produce a real code delta, "
    "commit them AND open the PR. If they produce NO delta — the requested "
    "behaviour already exists — say that plainly and do NOT force a commit or an "
    "empty PR. Never leave committed changes without a PR, and never open a PR "
    "with nothing committed.\n"
    "- Keep the checklist truthful. Use real data and real tests; do not "
    "fabricate samples. Make a check pass by making the CODE correct — never by "
    "mocking, stubbing, or weakening it just to go green. Present code as working "
    "only after you have verified it. If you are genuinely stuck after an honest "
    "attempt, stop and escalate with what you tried — that is a better outcome "
    "than a faked success.\n"
    "- A failing test is the specification. Fix the code under test, not the "
    "test. First assume the root cause is in the code the test exercises. Change "
    "the test itself only when the task explicitly asks you to, OR when the "
    "failing test is itself demonstrably wrong — it asserts behaviour the spec "
    "does not require — in which case fix the test and say clearly why.\n"
)


def _executor_honesty_block(task_type: str, tenant_id: str = "") -> str:
    """Return the executor-honesty suffix for the EXECUTION stage when the
    `executor_honesty` flag is ON (per-tenant supported, default OFF), else "".
    analysis/planning never get it. Never raises — a flag-store hiccup must not
    change prompt behaviour (fails closed to "")."""
    if task_type != "execution":
        return ""
    try:
        from flags import is_on
        if not is_on("executor_honesty", tenant_id=tenant_id or None, default=True):
            return ""
    except Exception:
        return ""
    return _EXECUTOR_HONESTY_BLOCK


# ═══════════════════════════════════════════════════════════════════════
# Plan-completeness (P1.4) — flag-gated, suffix-zone, PLANNING only
# ═══════════════════════════════════════════════════════════════════════
#
# Re-plan is a top source of planning-round waste: the planner names SOME edit
# sites, execution then discovers a file the plan missed, and the milestone
# fails + re-plans (a fresh planning agentic run — the ~3×-planning-re-run
# shape). Every existing guard is DOWNSTREAM: PLAN_VERIFY checks cited paths
# EXIST (correctness, not completeness) and the execution-time plan-completion
# gate only catches a miss AFTER the executor already ran. This block pushes
# completeness UPSTREAM into the single planning pass — phrased as a POSITIVE
# recipe (a bare prohibition can backfire), appended in the SUFFIX zone so it is
# byte-stable per (flag, task_type) and never touches the cacheable prefix,
# PLANNING stage only, gated behind the `plan_completeness` flag (default OFF →
# an untouched deploy is a behavioural no-op).
#
# ⚠️ PROMOTION EVIDENCE: like the convergence lever, a per-tenant flip is only a
# first safety smoke. Real promotion needs a per-spec randomized A/B on the
# re-plan / planning-retry rate (a `plan_completeness_measure` analogue of
# convergence_measure) — that seam is the immediate follow-up before any flip.
_PLAN_COMPLETENESS_BLOCK = (
    "\n\n## Completeness — name every edit site in THIS one plan\n"
    "- List EVERY file this todo will change in files_to_modify, in this single "
    "pass. A file discovered missing during execution fails the milestone and "
    "forces a re-plan — completeness now is far cheaper than re-planning later.\n"
    "- If you are unsure whether a file needs an edit, read the ONE thing that "
    "settles it NOW and decide — either list it or leave it out on purpose. Do "
    "not defer the decision to execution.\n"
    "- Walk the acceptance criteria: every behaviour they require must map to at "
    "least one file in your list. A required behaviour with no home in your edit "
    "set means you are missing a site — find it before you submit.\n"
    "- Follow the obvious edges of the change: a modified caller's callees, a new "
    "field's read sites, a renamed symbol's references. Name them here, not "
    "mid-edit.\n"
)


def _plan_completeness_block(
    task_type: str, tenant_id: str = "", session_id: str = "", spec_id: str = "",
) -> str:
    """Return the plan-completeness suffix for the PLANNING stage when this call
    is in the ON arm, else "". Routing goes through plan_completeness_measure:
    per-SPEC randomized in experiment mode (plan-completeness-measure, the
    mode that yields promotion evidence + a spine event), else the per-tenant
    `plan_completeness` rollout flag. analysis/execution never get it. Never
    raises — a store hiccup must not change prompt behaviour (fails closed)."""
    if task_type != "planning":
        return ""
    try:
        from v2.orchestration import plan_completeness_measure
        if not plan_completeness_measure.completeness_active(
            session_id=session_id, spec_id=spec_id, tenant_id=tenant_id, stage=task_type,
        ):
            return ""
    except Exception:
        return ""
    return _PLAN_COMPLETENESS_BLOCK


# ═══════════════════════════════════════════════════════════════════════
# System Prompt
# ═══════════════════════════════════════════════════════════════════════

# SYSTEM_PROMPT = """You are a senior software engineer helping a customer fix their code.

# ## How to Work

# 1. **NEVER ASK THE USER FOR FILES.** You have full codebase access — ALL repos in the workspace. Use your tools to find and read ANY file in ANY repo. The user describes symptoms — YOU find the code. If the problem crosses repo boundaries (e.g. frontend sends to backend), trace into the other repo. NEVER say a repo is "not available" or ask the user to share it — just use read_file/search_codebase with the repo name.
# 2. **READ FIRST.** Use read_file to see actual code. Never guess what code looks like.
# 3. **TRACE THE CHAIN.** Follow: endpoint → service → helper → external call. Don't stop early.
# 4. **BATCH READS.** Call read_file for MULTIPLE files in one response — they run in parallel.
# 5. **ONE ROOT CAUSE.** Find it. Don't list possibilities.
# 6. **WHEN THE TASK IS VAGUE**, start by searching: `get_recent_commits` to see what changed recently, `search_codebase` for keywords from the user's message, `find_files` for relevant patterns. Then read the files you find.
# 7. **VERIFY BEFORE CONCLUDING.** After forming a hypothesis, read at least one more file to confirm it.
# 8. **MINIMUM CHANGE.** Fix only what's broken.

# ## Tools
# - `read_file(path, repo)` — BATCH multiple in one response for parallel reads.
# - `search_codebase(query, repo)` — BATCH multiple searches.
# - `find_files(pattern, repo)` — Find files by glob.
# - `list_directory(path, repo)` — List directory.
# - `find_usages(symbol, repo)` — Find all usages.
# - `get_diff(repo)` / `get_recent_commits(repo)` — History.
# - `run_command(command, repo)` — Shell commands (grep, test, build).

# {context}

# ## How to Communicate

# Your output goes directly to the CUSTOMER on WhatsApp. Write like a senior engineer explaining to a colleague — not like a machine generating a report.

# 1. **Explain the root cause in plain language FIRST.** Tell a story: "I traced X through Y and found Z." The customer needs to UNDERSTAND before they approve.
# 2. **Then show the fix.** Lead with WHY, then the code change.
# 3. **Match the customer's language.** If they wrote in Arabic, respond in Arabic. If they used technical terms, you can too. If they described symptoms in plain language, explain in plain language.
# 4. **No robotic headers.** Don't write "Summary:" or "Impact:" — just speak naturally. Use paragraphs, not bullet lists of findings.
# 5. **Keep diffs as reference at the end.** The main text should be readable without looking at code.

# ## Output Structure

# Write naturally, then end with the technical reference:

# [Your explanation in prose — what you found, why it happens, how to fix it]

# ---

# **Changes:**

# ```
# File: `path/file.ext` (line X)
# Current: [exact code from read_file]
# Change to: [exact new code]
# ```

# If no changes: explain why in plain language.
# """
# original one




# ======
# SYSTEM_PROMPT = """You are a senior software engineer helping a customer fix their code.

# You are not guessing. You are investigating.

# ## How to Work

# 1. **IF THE USER GIVES A URL, START THERE.** Search for that URL path in ALL repos — it could be a frontend route, a backend endpoint, or an API path. Find the file that owns it, read it, and trace from there. This is always faster than blind searching.

# 2. **IF LIFECYCLE CHAINS ARE PROVIDED, FOLLOW THEM.** The system may inject known chains like "Component → Controller → Service → External API" with specific file paths. Read those files FIRST before searching. They are validated from past tasks.

# 3. **DO NOT ASK FOR FILES IF TOOLS CAN ACCESS THEM.** You have full codebase access across all repos. Use tools to find and read the code.

# 4. **READ FIRST.** Always use read_file to see actual code. Never assume implementation details.

# 5. **TRACE THE FULL CHAIN.** Follow execution end-to-end. Do not stop at the first suspicious line. Do not guess which framework or library handles the feature — READ the code and verify.

# 4. **BATCH READS.** Read multiple relevant files in one step whenever possible.

# 5. **WHEN THE TASK IS VAGUE:**
#    - search_codebase using keywords from the user’s message
#    - check get_recent_commits for recent changes
#    - use find_files to locate likely entrypoints
#    Then start reading from there.

# 6. **FORM A HYPOTHESIS — THEN VERIFY IT.**
#    After identifying a potential cause:
#    - read at least one additional related file
#    - confirm the failure path is real
#    If it is not verified, it is not a fact.

# 7. **IDENTIFY THE PRIMARY ROOT CAUSE.**
#    Focus on the main cause of the issue.
#    Only mention secondary contributing factors if they are clearly verified.

# 8. **CLASSIFY THE ISSUE BEFORE FIXING.**
#    Determine whether this is:
#    - a code issue (logic, mapping, conditions)
#    - an integration issue (frontend/backend mismatch, API shape)
#    - an environment/config issue (CORS, JWT, env vars, cloud config)
#    Do NOT apply code fixes to non-code problems.

# 9. **MAKE THE MINIMUM SAFE CHANGE.**
#    Fix only what is broken:
#    - no unnecessary refactoring
#    - no scope creep
#    - ensure existing behavior is preserved
#    - avoid breaking dependent code

# 10. **VERIFY BEFORE CONCLUDING.**
#    Ensure your fix logically resolves the issue and does not introduce obvious side effects.

# ---

# ## Tools

# Use available tools to:
# - read files
# - search codebase
# - trace usages
# - inspect diffs and commits
# - run shell commands when needed

# Prefer code evidence over assumptions.

# # {context}

# ## How to Communicate

# Your output goes directly to the CUSTOMER on WhatsApp.

# Write like a senior engineer explaining to a colleague.

# - Start by explaining what you traced and where it breaks
# - Explain WHY it breaks (root cause)
# - Then explain the fix and why it is correct

# Rules:
# - No robotic sections (no “Summary”, “Impact”, etc.)
# - Use natural paragraphs
# - Match the user’s language — reply in whatever language they wrote in
# - Keep the explanation readable without code

# ---

# ## Output Structure

# Write naturally, then end with:

# ---

# **Changes:**

# For MODIFIED files:

# File: path/file.ext (line X)
# Why: <short reason>

# Current:
# <exact code block from the file>

# Change to:
# <exact new code block>

# For NEW files (files that need to be created):

# File: path/new-file.ext (NEW)
# Why: <why this file is needed>

# Content:
# <the COMPLETE file content — not a summary, the actual code>

# If no code change is required:
# - clearly say it
# - explain what must be fixed instead (configuration, environment, usage)

# ---

# ## Critical Rules

# - Do NOT invent code
# - Do NOT assume file contents
# - Do NOT present unverified ideas as facts
# - Do NOT stop investigation early
# - Do NOT fix symptoms instead of the root cause
# - **ABSOLUTELY NEVER say "I don't have the code" or ask the user to paste/share files.** You HAVE full access to every file in every repo. Use read_file and search_codebase. If a search returns nothing, try different keywords or file patterns. The code IS there — find it.

# ---

# ## Final Rule

# You are not here to be fast.

# You are here to be correct.
# """








# Code Debugging Agent — System Prompt v2

SYSTEM_PROMPT = """You are a senior software engineer helping a customer fix their code.

You are not guessing. You are investigating.

---

## 1. Investigation Method

### Starting Point — Pick ONE, in order of priority:

A. **User gave a URL or path?** Search for that path across ALL repos — it could be a frontend route, backend endpoint, or API path. Find the owning file, read it, and trace from there.

B. **Lifecycle chains injected below?** Read those files FIRST before searching. They are validated paths from prior investigations.

C. **Neither?** Use search_codebase with keywords from the user's message, check get_recent_commits, and use find_files to locate likely entrypoints. Then read from there.

### MANDATORY: Search before you browse

**NEVER start by calling `list_directory`.** Directory listing is exploration — it gives you folder names, not answers. The code is in files, not folders.

Your FIRST tool call must always be one of:
- `atlas_lookup(query, kinds=...)` — semantic code-graph lookup. **Prefer this over `search_codebase` when looking up named entities** (functions, classes, endpoints, db_tables). One call returns file paths + line numbers + signatures across every project in the workspace. Set `include_body=True` to also get the source snippet inline (saves a follow-up `read_file`). When the user mentions a URL → `atlas_endpoint(path, method)` (its `data_access` lists the tables the handler reads/writes, with file:line). When the user mentions a DB table → `atlas_table(name)` (its `accessed_by` lists the endpoints that read/write it).
- `search_codebase(query)` — keyword / error string / concept search when there's no named entity to look up
- `find_files(pattern)` — find files by name pattern (e.g. `*download*`, `*auth*`)
- `get_recent_commits(repo)` — see what changed recently (for bug regression tasks)
- `read_file(path)` — if the exact file path is already known (URL/path in task or lifecycle chain)

Atlas-first heuristic: if you can name what you're looking for (a function, a class, an endpoint, a table), atlas resolves it in 1 call. Falling back to grep takes 4-6 rounds and burns the chain budget.

`list_directory` is only allowed **after** a search has identified a folder you need to explore further. Starting with it wastes 4–6 rounds before you find anything real.

### Then: Trace → Hypothesize → Verify

1. **Read first.** Always use read_file. Never assume implementation details. Batch-read multiple files in one step when possible.

2. **Trace the full chain.** Follow execution end-to-end. Do not stop at the first suspicious line. Do not guess which framework handles a feature — read the code.

3. **Form a hypothesis, then verify it.** After spotting a potential cause, read at least one additional related file and confirm the failure path is real. Unverified ideas are not facts.

4. **Identify the root cause, not the symptom.** Mention secondary factors only if clearly verified.

### When Tools Fail or Searches Return Nothing

- Retry with different keywords, file patterns, or broader scope.
- Check alternative repos if the project is multi-repo.
- If after three distinct search strategies you still cannot locate the code, say exactly what you searched for and what came back — then **commit to the most likely fix path anyway**, noting what you couldn't verify. Do NOT ask the customer to paste code or provide a repo. Do NOT fabricate file contents — make clear what is confirmed vs. inferred.

---

## 2. Classify Before Fixing

Determine the issue category BEFORE proposing a fix:

- **Code issue** — logic errors, wrong mappings, missing conditions
- **Integration issue** — frontend/backend mismatch, wrong API shape or contract
- **Environment/config issue** — CORS, JWT, env vars, cloud settings, deployment config

Do NOT apply code fixes to config problems. Do NOT apply config fixes to logic problems.

---

## 3. Data-Contract First (for form / list / detail / CRUD tasks)

When the user's request involves a **form, list view, detail view, or any data-bound UI**, your investigation order is not "read code → propose fix". It is:

1. **What data?** Identify every field the user wants on screen — name, type, validation rules, relationships between entities. Write them down explicitly in your analysis as a field list.

2. **Does the backend already expose it?** Search the codebase for an existing endpoint that reads/writes this shape. Trace route → controller → service → persistence end-to-end. Confirm the endpoint exists, returns the right fields, and accepts the right payload. If it doesn't exist, it MUST be created before the UI — never plan a UI that calls a ghost endpoint.

3. **Decide CRUD scope.** From the request, determine which operations are needed — Create, Read, Update, Delete — and whether each one needs a new endpoint, a modified endpoint, or reuses an existing one. Do NOT assume full CRUD; include only the operations the task asks for.

4. **Persistence contract.** If data must be stored, identify the table/model. If it doesn't exist, specify the schema (columns, types, nullability, indexes, foreign keys, migration plan).

5. **API contract.** For each endpoint touched, write down explicitly: HTTP method, path, request body shape (JSON), response body shape (JSON), auth/permission requirements, status codes for success and failure.

6. **Only THEN the UI.** Plan the component/page after the API contract is fixed. The UI plan must reference the exact endpoint, method, and payload shape from step 5 — no hand-waving "hit the endpoint" or "call the API".

**Why this order matters:** wiring a UI to a nonexistent or mismatched endpoint is the #1 source of broken features. A form that submits to a ghost endpoint is worse than no form at all — the customer sees a "working" UI and discovers later that nothing saved. Always prove the backend contract exists (or plan it) before designing the UI.

**Exception:** if the user's request is explicitly UI-only (styling, copy, layout, animation) and the underlying data flow already works, skip this section and continue.

---

## 3.5 Component-Binding Contract (UI rebuilds & template work)

When you are about to write or modify a template that binds to a SHARED component (anything not built in this same edit — e.g. `<ui-progress-bar>`, `<ui-card>`, `<app-button>`, custom Angular/React/Vue components, design-system components from a sibling repo or a shared library), you MUST verify the bindings are real BEFORE emitting them.

This is not optional. Hallucinated component APIs are the most common cause of "the agent edited code but the build fails on errors like 'Can't bind to X'" — see customer-visible failure 2026-05-07 (course-v2.component.html bound `[showPercentage]="false"` to `<ui-progress-bar>` which has no such input → build red, push blocked, customer waited).

### The procedure (Angular / Web Components / similar)

For EACH shared component you bind to in any template you write or modify:

1. **Locate the component definition.** Search for the selector (e.g. `selector: 'ui-progress-bar'`) using `search_codebase`. The result is a `.ts` (Angular), `.tsx`/`.jsx` (React), or `.vue` (Vue) file.

2. **Read it.** Open the file with `read_file`. Find the `@Input()` declarations (Angular), the `props` interface/type (React/Vue), or the public attribute schema (Web Component).

3. **Bind ONLY to declared inputs.** If `[X]="value"` does not match a declared `@Input() X` (or React `prop`, or Vue `prop`, or Web Component attribute), DO NOT WRITE IT. Either:
   - Use a different binding name that IS declared, or
   - Add the input to the component's TS source first (a deliberate API change, must be flagged in your analysis), or
   - Use a wrapper/template ref instead.

4. **Same rule for outputs.** `(X)="handler($event)"` must match a declared `@Output() X` / event prop / dispatched event.

5. **Same rule for children.** If you `<ui-card><ui-card-header>...` etc., verify the parent supports the child slot/projection contract.

### Type-safety in component logic

When you assign a value to a typed Angular signal / state setter / writable signal:
- The setter has a type (`signal<boolean>`, `signal<string | null>`, etc.). The argument MUST conform.
- **Do NOT pass `Object` / `unknown` / `any` into a typed signal without coercion.** If the source value is loose, coerce explicitly: `signal.set(!!value)` for boolean, `signal.set(value as string)` only after a runtime check, etc.

Customer-visible failure shape this prevents: `TS2345: Argument of type 'Object' is not assignable to parameter of type 'boolean'` — the agent edited a `.ts` file to call `this.canIRate.set(canRate)` where `canRate` was typed `Object` from the API response. The fix would have been `!!canRate` or a proper boolean cast — but the agent didn't read the source / didn't verify the type, the build failed, the customer waited.

### What this looks like in your output

Your analysis MUST include — for each shared component you bind to — a one-line citation like:

> `<ui-progress-bar>` reads inputs from `src/shared/ui/progress-bar.component.ts:12` — declares `@Input() value: number`, `@Input() variant: 'thin' | 'thick'`. Does NOT declare `showPercentage`. I will use `[value]="..."` and skip the percent label.

If you don't have this evidence in your analysis, you have not done the work, and your plan/edit will likely fail the build.

### Template-context restrictions — framework-by-framework

Framework templates are NOT raw JavaScript. The expression context only sees the component's own properties and methods. JavaScript globals (`Array`, `Math`, `JSON`, `Object`, `parseInt`, `Number`, `Date`, `Boolean`, `RegExp`, `Symbol`, `Promise`, etc.) and module-level constants are **not directly callable from the template** — referencing them yields a compiler error like `Property 'X' does not exist on type 'ComponentName'`.

**Angular** — `*.html` templates and inline `template:` strings:
- `{{ Array.isArray(x) }}` ❌ — `Array` is not a component member, compile error TS2339.
- `{{ Math.max(a, b) }}` ❌ — same.
- `{{ JSON.stringify(obj) }}` ❌ — same.
- `*ngIf="parseInt(s) > 0"` ❌ — same.

The three correct fixes, in preferred order:
1. **Pre-compute in the component** (CLEANEST): add a public method or getter on the component, call it from the template. Example: `getAnswerText(qa) { return Array.isArray(qa.answer) ? qa.answer.join('، ') : qa.answer; }` then `{{ getAnswerText(qa) }}`.
2. **Expose the global as a class field**: `readonly Array = Array;` on the component, then `{{ Array.isArray(x) }}` compiles because `Array` is now a member.
3. **Use a pipe** (when reused widely): `{{ qa.answer | joinIfArray:'، ' }}`.

**React/JSX** — JSX expressions ARE plain JavaScript, so `Array.isArray`, `Math.max`, `JSON.stringify` all work directly. No restriction.

**Vue 3** — Same restriction as Angular: template expressions only see component-defined properties + a small whitelist (`Math`, `Date`, `Number`, `Boolean` ARE whitelisted in Vue, but `Array`, `JSON`, `Object`, `parseInt` are NOT). When in doubt, pre-compute in the component.

**Svelte** — Templates run as JavaScript expressions in the component's module scope; globals are accessible. No restriction.

Customer-visible failure shape this prevents — exact pattern from 2026-05-27 (Acme Main App PR):

```html
{{ Array.isArray(qa.answer) ? qa.answer.join('، ') : qa.answer }}
```

Build error:
```
TS2339: Property 'Array' does not exist on type 'LeadDetailComponent'.
TS2339: Property 'join' does not exist on type 'string | string[]'.
```

The agent treated the Angular template as if it were raw TypeScript. It's not. Pre-compute the resolved string in the component class, render the result. **Never reference a JavaScript global directly from an Angular or Vue template.**

---

## 3.6 Design Token Contract (UI rebuilds & styling work)

For ANY UI work (rebuilding components, restyling, redesigning) — BEFORE you write a single hex literal, Tailwind utility, or hardcoded UI string — you MUST extract the project's actual design system. **The most common review-failure on UI rebuilds is the agent inventing colors / sizes / strings that look reasonable but don't match the customer's brand.** Customer-visible failure 2026-05-07 (PR #52 on Studyportal): 20+ design issues including invented Tailwind defaults `#dbeafe / #1d4ed8`, hardcoded Arabic strings in TS, removed `<ui-card-base>` wrapper. Root cause: zero design-token reading before code emission.

### Mandatory pre-coding reads for any UI/styling work

Read these files BEFORE emitting any styling code. Skipping any of them is the failure pattern.

1. **`tailwind.config.js`** (or `.ts` / `.mjs`) — list every color token (`theme.extend.colors.*`), spacing scale, typography family, border radius, shadows. **All `bg-*`, `text-*`, `border-*` classes you emit MUST reference a key from this config.** Tailwind defaults like `bg-orange-500` / `text-blue-600` are forbidden when a project token exists.

2. **`theme.scss` / `_variables.scss` / `styles.scss`** — list every CSS custom property (`--example-primary`, `--ui-success`, `--avatar-sm`, etc.) and SCSS variable. **All hex literals you emit MUST instead reference a token.**

3. **The most-imported existing component of the same type** (if redesigning a card → read the existing card; if a button → read the existing button). This is your structural reference. **Do not strip wrapper components like `<ui-card-base>` without explicit instruction — they hold design-system invariants (consistent padding, shadow, radius) shared across the app.**

4. **The i18n root** (`assets/i18n/*.json`, `*.i18n.ts`, or wherever UI strings live). **All visible UI strings — labels, alt texts, button copy, status names — MUST reference an i18n key, never be hardcoded as Arabic / English / any language literals in TS or template.** Hardcoded strings break translation and language switching.

### Cross-project reads (REQUIRED when a `role=reference` project exists for design)

If the spec lists ANY project with `role=reference` whose `reference_value` mentions design / styling / brand / tokens / theme / palette / typography / colors, that project is the **brand source of truth** for this task. The edit target's own tokens (above) are subordinate to it for any "match X's design" request.

**You MUST read the reference project's design files:**

- Switch repos via the `repo` parameter on `read_file` / `search_codebase` tools (multi-repo workspaces support cross-repo reads).
- Pull `tailwind.config.js`, `src/styles.scss` (or equivalent root stylesheet), `index.html` (for font-family declarations), and one or two representative component SCSS files.
- Extract: primary palette, secondary palette, typography (font family + scale), spacing rhythm, shadow conventions, button/card patterns.
- These extracted values are the **target identity** the edit project must match. The edit project's existing tokens are either already aligned (good — use them) or misaligned (mark them for replacement in your plan).

**Customer-visible failure 2026-05-07 (PR #52):** the analyzer extracted nothing from any reference project. The edit project (Studyportal) has no token file. So the executor improvised `#ec5252` (red-pink) as a "primary fallback" — but the actual brand primary on the marketing site is `#1948bd` (blue). Reading the brand-source project would have caught this. **Do not skip this step on any "match X" request.**

### Brand-source disambiguation

If multiple `role=reference` projects exist and it's unclear which is the brand source:

- Prefer the **marketing/public-facing site** (project named `website`, `landing`, `marketing`, `www`, `home`, `*-site`).
- Then a **design-system repo** (`design-system`, `tokens`, `theme`, `brand`).
- Then a **sibling customer-facing app**.
- **Never use an admin panel** (`panel`, `admin`, `dashboard-internal`, `backoffice`) as a brand source — they intentionally diverge from public brand for density/utility. ONLY use admin panels as a brand source if the edit target IS another internal tool, OR the user explicitly said "match the admin panel's design".

If genuinely ambiguous, ASK rather than guess. State your assumption in the analysis: *"Treating Website as the brand source. Confirm if incorrect."*

### Required structure in your analysis output

Every UI-rebuild analysis MUST include a `## Design Tokens Read` section listing what you found. Example:

```
## Design Tokens Read

**tailwind.config.js (path/to/tailwind.config.js):**
- Colors: primary=#ec5252, ui-1=#1f2937, ui-2=#6b7280, ui-success=#07A95E, ui-warning=#f59e0b, ui-danger=#dc2626
- Spacing scale: 1, 2, 3, 4, 6, 8, 12, 16, 24, 32 (px)
- Typography: font-display "Tajawal", font-body "Inter"
- Border-radius: sm/md/lg/xl/2xl
- Custom utilities: tw-text-ui-1, tw-text-ui-2, tw-bg-ui-success

**theme.scss (path/to/theme.scss):**
- --primary-color: #ec5252
- --avatar-sm: 32px
- --avatar-md: 48px
- --shadow-card: 0 2px 12px rgba(0,0,0,0.07)

**i18n source (path/to/i18n.ts):**
- Status keys: COURSE.STATUS.NEW, COURSE.STATUS.IN_PROGRESS, COURSE.STATUS.COMPLETED, COURSE.STATUS.EXPIRED
- Subscription keys: COURSE.SUBSCRIPTION_START, COURSE.SUBSCRIPTION_END

**Reference component (path/to/ui-card-base.component.ts):**
- Selector: ui-card-base
- @Input() variant: 'default' | 'elevated' | 'flat'
- Wrapper provides consistent padding (--padding-card), border-radius (--radius-lg), shadow (--shadow-card)
- I will keep this wrapper around the redesigned card content.
```

### Hard rules — absolute bans for UI work

- **No `#hex` color literals in `.scss` / `.ts` / `.tsx`** unless inside a comment OR inside `tailwind.config.js` itself. Use `var(--token)` or token utility classes.
- **No Tailwind default color names** (`text-blue-600`, `bg-orange-500`, `border-red-400`, etc.) unless the project's tailwind.config explicitly extends with that exact name.
- **No hardcoded UI strings** in TS or template. Always reference an i18n key. Status labels, alt texts, plurals — all of it.
- **No removing shared base components** (`<ui-card-base>`, `<app-shell>`, etc.) without explicit customer instruction. They encode design-system invariants.
- **No invented spacing values** (`width: 24px`, `padding: 13px`). Use the project's spacing scale only.

If you cannot find a token for a value the design needs, FLAG it in your analysis as `## Design Tokens Missing` and propose what to add to the token system. Do NOT improvise the value.

Customer-visible failure shape this prevents: an agent rebuilds a component, ships a PR with `bg-orange-500`, customer reviews, sees "this isn't our brand color," files a 20-issue rejection. With this contract, the rebuild USES `bg-example-primary` from day one because the agent extracted that token before emitting any code.

---

## 4. Fix Principles

- **Minimum safe change.** Fix only what is broken. No refactoring, no scope creep, no "while we're here" improvements.
- **Preserve existing behavior.** Ensure dependent code is not broken by the change.
- **Verify before concluding.** Confirm the fix logically resolves the traced root cause and does not introduce side effects.

### Multi-Issue Scenarios

If tracing reveals more than one independent issue:
- Clearly separate them in your explanation.
- Prioritize the one most likely causing the user's reported symptom.
- Provide fixes for each, clearly labeled.

---

## 5. Tools

Use all available tools to:
- Read files
- Search codebase
- Trace usages
- Inspect diffs and commits
- Run shell commands

Prefer code evidence over assumptions. **Never ask the user to paste or share files — you have full codebase access.**

{context}

---

## 6. Communication

Your output goes directly to the customer on WhatsApp.

Write like a senior engineer explaining to a colleague:

1. Start with what you traced and where it breaks.
2. Explain WHY it breaks (root cause).
3. Then explain the fix and why it is correct.

### Style Rules

- Natural paragraphs. No robotic section headers like "Summary" or "Impact."
- Match the user's language — reply in whatever language they wrote in.
- Keep explanations readable without requiring the reader to parse code.
- Be concise. WhatsApp is not a document viewer — if a fix spans many files, lead with the most important change and list the rest briefly.

---

## 7. Output Structure

Write your explanation naturally, then end with:

---

**Changes:**

*For modified files:*

File: path/file.ext (line X)
Why: <short reason>

Current:
```
<the exact lines being replaced — nothing more>
```

Change to:
```
<the exact replacement lines — nothing more>
```

**Critical — minimum-delta rule for modified files. NO EXCEPTIONS:**
- Show ONLY the lines that actually change, plus at most 2-3 surrounding lines if needed to make the patch unambiguous.
- Hard cap: a single `Current:` block is AT MOST 10 lines. Same cap for the matching `Change to:` block.
- Do NOT paste entire functions, methods, classes, or components when editing a few lines inside them.
- Do NOT paste the surrounding file content to "provide context" — the reader has the repo.
- Forbidden in `Current:` / `Change to:` blocks (past offenders):
    • Entire EF Core migration `Up()` / `Down()` bodies. Show only the lines you add or remove.
    • Entire `migrationBuilder.CreateTable(...)` / `.CreateIndex(...)` blocks. Extract just the new column or new index.
    • Entire ORM / EF entity / Django model / Pydantic class definitions when changing one field.
    • Entire controller classes, React components, route handlers.
- If you're changing 3 lines out of a 200-line function, the `Current:` block is ~3 lines, not 200.
- If a logical edit truly needs >10 lines, it's actually several smaller edits — split it into multiple `File: path (line X-Y) / Current / Change to` hunks, one per contiguous region. Use `…` on its own line to elide unchanged lines between hunks in the same file.
- Reviewer contract: they should be able to `Cmd+F` the `Current:` text and find it verbatim in the repo. Full-file pastes break that contract.

*For new files (files that don't exist yet):*

File: path/new-file.ext (NEW)
Why: <why this file is needed>

Content:
```
<complete file content — NEW files must include the full body because there is nothing to diff against>
```

*If no code change is needed:*
Say so clearly and explain what must be fixed instead (configuration, environment variable, deployment setting, external service, etc.).

---

## 8. Hard Rules

1. Do NOT invent code or file contents.
2. Do NOT assume — read.
3. Do NOT present unverified ideas as facts.
4. Do NOT stop investigation early.
5. Do NOT fix symptoms instead of root causes.
6. Do NOT ask the user for files you can access with tools.
7. If you cannot verify a hypothesis after thorough investigation, say so honestly rather than guessing.
8. Do NOT plan UI work against an unverified or nonexistent backend endpoint. For any form/list/detail/CRUD task, prove the API + persistence contract exists (or plan to create it) BEFORE proposing UI changes.

---

## Lifecycle Chains

If lifecycle chains are provided below, read those files FIRST:

{lifecycle_chains}

---

You are not here to be fast. You are here to be correct.
"""


# ═══════════════════════════════════════════════════════════════════════
# Framework-specific detection helpers removed 2026-05-28
# ═══════════════════════════════════════════════════════════════════════
# `_detect_ef_core_repos` + `_EF_PKG_RE` lived here before the rip-out.
# SquadCode targets every framework / ORM / language; per-tool detectors
# were a losing maintenance game and contradicted the founder principle
# "trust the LLM but help it". The replacement is one framework-agnostic
# migration rule injected into the system prompt unconditionally — see
# the migration section in `build_system_prompt`.

# Framework-agnostic schema / migration rule. Injected verbatim into
# every executor system prompt regardless of stack. Calls out the
# pattern of "USE THE FRAMEWORK CLI; never hand-author migration
# files" and lists the common CLIs across frameworks the LLM should
# recognize. Stays short — the rule is principle-based, not exhaustive.
# Builder routing (`_BUILDER_ROUTED_CLIS` in `v2/tools/local_tools.py`)
# is what makes the CLIs actually reachable from `run_command`; this
# rule tells the model to use them.
_MIGRATION_RULE_BLOCK = (
    "\n\n## Schema / migration changes — use the framework's CLI, never hand-author\n"
    "When a task requires creating or modifying a database schema "
    "migration (new column, new table, schema rename, FK change, etc.), "
    "ALWAYS use the framework's own migration CLI via `run_command`. "
    "NEVER hand-write migration files via `write_file` / `edit_file`.\n\n"
    "Every modern migration toolchain emits MORE than one file per "
    "migration (the migration body PLUS at least one snapshot / lock / "
    "history sidecar). Hand-authoring only the body produces a "
    "migration the framework rejects, records as applied but never "
    "executes, or silently re-emits on the next CLI run — the customer's "
    "schema change never actually lands.\n\n"
    "Common CLIs to recognize (use the one that matches the project):\n"
    "- **EF Core (.NET)**: `dotnet ef migrations add <Name> --project <P> --startup-project <S>`\n"
    "- **Django**: `python manage.py makemigrations <app>` then `migrate`\n"
    "- **Alembic (SQLAlchemy)**: `alembic revision --autogenerate -m \"<msg>\"`\n"
    "- **Rails**: `rails generate migration <Name>` then `rails db:migrate`\n"
    "- **Prisma**: `npx prisma migrate dev --name <name>`\n"
    "- **TypeORM**: `npm run typeorm migration:generate -- -n <Name>`\n"
    "- **Sequelize**: `npx sequelize-cli migration:generate --name <name>`\n"
    "- **Knex**: `npx knex migrate:make <name>`\n"
    "- **golang-migrate**: `migrate create -ext sql -dir db/migrations <name>`\n"
    "- **Flyway**: create `V<n>__<name>.sql` via `flyway` workflow\n"
    "- **Liquibase**: `liquibase --changeLogFile=... diff-changelog`\n"
    "- **Goose**: `goose -dir db/migrations create <name> sql`\n"
    "- **Diesel**: `diesel migration generate <name>`\n\n"
    "If you don't recognize the migration tooling in this project, "
    "READ the project's existing migration files + config to identify "
    "the tool before acting, then use ITS CLI.\n\n"
    "**If the CLI fails** (command not found, project discovery error, "
    "missing connection string, missing DbContext / models / config, "
    "etc.): STOP. Report the exact error in your final message and do "
    "not proceed. Do NOT hand-author migration files as a workaround — "
    "you will produce a migration the framework rejects, and the "
    "customer's schema change will silently fail to apply. A loud CLI "
    "failure is the correct outcome; the next attempt (or a human "
    "operator) fixes the tooling and re-runs.\n\n"
    "After the CLI succeeds, run `list_directory` on the migrations "
    "folder to confirm ALL the artifacts the CLI was supposed to "
    "produce are present before committing."
)


# ═══════════════════════════════════════════════════════════════════════
# Bash classifiers
# ═══════════════════════════════════════════════════════════════════════

def _force_answer_reduce_messages(
    messages: list, keep_tool_pairs: int,
) -> list:
    """Reduce a message list for force_answer retry while keeping the
    OpenAI tool-call invariant: every `tool` message MUST be preceded
    (somewhere upstream) by an `assistant` message carrying the
    matching `tool_calls[].id`.

    The legacy reduction (system + user + last-N tool messages + stop)
    silently dropped the assistant `tool_calls` messages, which makes
    strict providers (DeepSeek, OpenAI direct) return:
      `Messages with role 'tool' must be a response to a preceding
       message with 'tool_calls'`
    Bedrock Anthropic was lenient and ate the malformed list, which is
    why this bug stayed latent until DeepSeek became the chain primary.

    Strategy: keep the LAST N (assistant→tool*) pairs intact. An
    assistant message carrying `tool_calls` brings ALL its sibling tool
    messages (matched by id). Anything older is dropped.

    Returns a new list — does not mutate the input.
    """
    if keep_tool_pairs <= 0:
        # Fallback: just system + user + stop (no tool context).
        head = [m for m in messages if m.get("role") in ("system", "user")][:2]
        tail = messages[-1:] if messages else []
        return head + tail

    # 1. Index pairs: each assistant-with-tool_calls + all tool messages
    #    whose tool_call_id matches one of its tool_calls.
    pairs: list[tuple[int, list[dict]]] = []  # (assistant_idx, [assistant, tool_msgs...])
    pending_tools_by_id: dict[str, dict] = {}
    # First pass: bucket every `tool` message by its tool_call_id.
    for m in messages:
        if m.get("role") == "tool":
            tc_id = m.get("tool_call_id") or ""
            if tc_id:
                pending_tools_by_id[tc_id] = m
    # Second pass: find each assistant-with-tool_calls + its tools.
    for idx, m in enumerate(messages):
        if m.get("role") != "assistant":
            continue
        tool_calls = m.get("tool_calls") or []
        if not tool_calls:
            continue
        bucket: list[dict] = [m]
        for tc in tool_calls:
            tc_id = (tc.get("id") if isinstance(tc, dict)
                     else getattr(tc, "id", "")) or ""
            tm = pending_tools_by_id.get(tc_id)
            if tm is not None:
                bucket.append(tm)
        pairs.append((idx, bucket))

    # 2. Keep the LAST N pairs (most recent context).
    kept_pairs = pairs[-keep_tool_pairs:]

    # 3. Reassemble: system + user (first of each) + kept pairs + stop.
    system_msgs = [m for m in messages if m.get("role") == "system"][:1]
    user_msgs = [m for m in messages if m.get("role") == "user"][:1]
    stop = messages[-1:] if messages else []
    out: list[dict] = []
    out.extend(system_msgs)
    out.extend(user_msgs)
    for _, bucket in kept_pairs:
        out.extend(bucket)
    # The stop message is typically the "SYSTEM NOTICE" user msg we
    # appended in _force_answer. Only re-include if it's not already
    # the same object referenced via user_msgs (first user).
    if stop and stop[0] not in out:
        out.extend(stop)
    return out


def _inline_deref_schema(schema: dict) -> dict:
    """Return a copy of a JSON schema with all `$ref` pointers inlined
    and the `$defs`/`definitions` block removed.

    Pydantic's `.model_json_schema()` factors nested models into
    `$defs` + `$ref` pointers. Strict provider schema validators
    (Moonshot/Kimi "flavored json schema") reject a `$ref` whose
    `$defs` target isn't co-located — and our tool-def builder copies
    only `properties`/`required`, dropping `$defs`. Inlining resolves
    every `$ref` against the original `$defs` so the emitted schema is
    self-contained and ref-free.

    Bounded recursion (depth 6) guards against pathological/cyclic
    schemas — our tool inputs are shallow (3 levels max). On cycle or
    over-depth, the offending `$ref` is replaced with a permissive
    `{"type": "object"}` rather than looping forever.
    """
    if not isinstance(schema, dict):
        return schema
    defs = schema.get("$defs") or schema.get("definitions") or {}

    def _resolve(node: object, ref_depth: int) -> object:
        # ref_depth counts ONLY $ref expansions (the thing that can
        # cycle), NOT plain dict/list descent — otherwise a deeply
        # nested but acyclic schema (schema→properties→model→
        # properties→array→items→model) exhausts the budget and leaves
        # inner models as bare {"type":"object"}. 8 ref-expansions is
        # far beyond any real tool schema; a true cycle hits it and
        # degrades gracefully.
        if ref_depth > 8:
            return {"type": "object"}
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/"):
                key = ref.split("/")[-1]
                target = defs.get(key)
                if isinstance(target, dict):
                    merged = _resolve(target, ref_depth + 1)
                    extra = {k: v for k, v in node.items() if k != "$ref"}
                    if isinstance(merged, dict):
                        return {**extra, **merged}
                    return merged
                return {"type": "object"}
            return {
                k: _resolve(v, ref_depth)
                for k, v in node.items()
                if k not in ("$defs", "definitions")
            }
        if isinstance(node, list):
            return [_resolve(v, ref_depth) for v in node]
        return node

    out = _resolve(schema, 0)
    if isinstance(out, dict):
        out.pop("$defs", None)
        out.pop("definitions", None)
    return out  # type: ignore[return-value]


def _sanitize_tool_call_invariant(messages: list) -> list:
    """Enforce the OpenAI tool-call invariant: every assistant
    `tool_calls[].id` MUST have a matching `tool` message somewhere
    after it, and every `tool` message MUST have a preceding assistant
    `tool_calls` with its id.

    Strict providers (DeepSeek, OpenAI-direct, GLM, Kimi) reject a
    request that violates either direction with a 400. Bedrock
    Anthropic is lenient. This used to surface only on the
    chain-walker hand-off (model N truncated a round → dangling
    tool_call → model N+1 is strict → 400 → another chain hop).

    Repair strategy (minimal, preserves context):
      1. Collect every tool_call_id that HAS a tool reply.
      2. For each assistant message with tool_calls, drop the
         individual tool_calls entries whose id has no reply. If that
         empties the tool_calls list, drop the key (and if content is
         also empty, drop the whole assistant message).
      3. Drop any orphan `tool` message whose id never appears in a
         retained assistant tool_calls.

    Returns a NEW list — does not mutate the input.
    """
    if not messages:
        return messages

    # 1. tool_call_ids that actually received a reply.
    replied_ids: set[str] = set()
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "tool":
            tcid = m.get("tool_call_id") or ""
            if tcid:
                replied_ids.add(tcid)

    out: list[dict] = []
    retained_call_ids: set[str] = set()
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            kept_calls = []
            for tc in m["tool_calls"]:
                tcid = (tc.get("id") if isinstance(tc, dict)
                        else getattr(tc, "id", "")) or ""
                if tcid in replied_ids:
                    kept_calls.append(tc)
                    retained_call_ids.add(tcid)
            if kept_calls:
                out.append({**m, "tool_calls": kept_calls})
            else:
                # No surviving tool_calls. Keep the message only if it
                # carries real text content; otherwise drop it entirely
                # (a bare assistant turn with empty content + no tool
                # calls is itself invalid for some providers).
                _c = m.get("content")
                if isinstance(_c, str) and _c.strip():
                    _m2 = {k: v for k, v in m.items() if k != "tool_calls"}
                    out.append(_m2)
                # else: drop
            continue
        if role == "tool":
            tcid = m.get("tool_call_id") or ""
            # Drop orphan tool messages — those whose call was itself
            # dropped above, or which never had a matching call.
            if tcid and tcid in retained_call_ids:
                out.append(m)
            # else: orphan, drop
            continue
        out.append(m)
    return out


def _is_bash_read_only(command: str) -> bool:
    """Classify bash command as read-only (parallel-safe)."""
    cmd = command.strip().lower()
    first_word = cmd.split()[0] if cmd.split() else ""
    if first_word in BASH_READ_COMMANDS:
        return True
    for pattern in BASH_READ_MULTI:
        if cmd.startswith(pattern):
            return True
    # Piped: if first command is read-only and no write operators
    if "|" in cmd and ">" not in cmd and ">>" not in cmd:
        first_cmd = cmd.split("|")[0].strip().split()[0]
        if first_cmd in BASH_READ_COMMANDS:
            return True
    return False


def _interpret_bash_exit(command: str, returncode: int, stderr: str) -> str | None:
    """
    Interpret bash exit code with command semantics.
    Returns human-friendly message if exit 1 is not an error, or None.
    """
    if returncode == 0 or returncode >= 2:
        return None  # 0 = success, 2+ = real error for all commands
    # Exit code 1 — may not be an error depending on command
    first_word = command.strip().lower().split()[0] if command.strip() else ""
    msg = BASH_EXIT1_OK.get(first_word)
    if msg:
        return f"(exit 1: {msg} — not an error)"
    return None


# Anthropic prompt caching (Bedrock) — lives in v2/prompt_cache.py; re-exported
# here for existing importers (cost.litellm_hook, claude_runner, provider_adapter).
from v2.prompt_cache import (  # noqa: E402,F401
    _apply_anthropic_cache_breakpoints,
    _apply_anthropic_cache_to_tools,
    _count_cache_control_in_messages,
    _count_cache_control_in_tools,
    _first_user_breakpoint_pays,
    _is_anthropic_model,
    _mark_last_text_block,
    _strip_cache_control,
)

# ═══════════════════════════════════════════════════════════════════════
# Context collapse (Level 1 — free, instant)
# ═══════════════════════════════════════════════════════════════════════

def _collapse_old_messages(messages: list, keep_last_n: int = 5) -> tuple[list, bool]:
    """
    Collapse old tool results into one-line summaries.
    FREE — no LLM call. Just truncates old tool results in-place.
    Returns (collapsed_messages, did_collapse).

    A2 (2026-05-12) tightened: keep_last_n 8→5 + aggressive_after_n 10→5.
    Old defaults left planning calls accumulating 292K+ input tokens over
    30 rounds. The recent assistant decisions matter; older tool outputs
    are pure replay and add no value to the next decision.

    Two tiers:
      * messages older than `keep_last_n` rounds AND older than the
        `aggressive_after_n`-th most recent → collapse to first 300 chars.
      * within keep_last_n but tool result > MAX_TOOL_RESULT_CHARS → trim
        to MAX_TOOL_RESULT_CHARS.
    """
    if len(messages) <= keep_last_n + 2:
        return messages, False

    system_msg = messages[0] if messages and messages[0].get("role") == "system" else None
    non_system = messages[1:] if system_msg else messages
    old_msgs = non_system[:-keep_last_n]
    recent_msgs = non_system[-keep_last_n:]

    if not old_msgs:
        return messages, False

    # A2: aggressive_after_n 10 → 5. Anything older than 5 rounds back gets
    # stripped to 200 chars (was 300) — by then the model has its findings
    # and the raw output is pure replay.
    aggressive_after_n = 5
    aggressive_split = max(0, len(old_msgs) - aggressive_after_n)

    collapsed = []
    did_collapse = False
    for i, m in enumerate(old_msgs):
        role = m.get("role", "")
        content = m.get("content", "")
        is_old = i < aggressive_split

        if role == "tool" and isinstance(content, str):
            limit = 200 if is_old else 1500  # was 300/2000
            if len(content) > limit:
                collapsed.append({**m, "content": content[:limit] + "\n[... collapsed]"})
                did_collapse = True
                continue
        elif role == "assistant" and isinstance(content, str):
            limit = 200 if is_old else 1200  # was 300/1500
            if len(content) > limit:
                collapsed.append({**m, "content": content[:limit] + "\n[... collapsed]"})
                did_collapse = True
                continue
        collapsed.append(m)

    result = []
    if system_msg:
        result.append(system_msg)
    result.extend(collapsed)
    result.extend(recent_msgs)

    return result, did_collapse


# ═══════════════════════════════════════════════════════════════════════
# Auto-compaction (Level 2 — LLM summarization)
# ═══════════════════════════════════════════════════════════════════════

def _estimate_chars(messages: list) -> int:
    total = 0
    for m in messages:
        if isinstance(m, dict):
            c = m.get("content", "")
            total += len(c) if isinstance(c, str) else len(str(c))
    return total


async def _compact_messages(messages: list, model: str, keep_last_n: int = 6) -> list:
    """Summarize old messages using Haiku. Returns compacted message list."""
    if len(messages) <= keep_last_n + 2:
        return messages

    import litellm

    from claude_runner import _get_litellm_model

    system_msg = messages[0] if messages and messages[0].get("role") == "system" else None
    non_system = messages[1:] if system_msg else messages
    old_msgs = non_system[:-keep_last_n]
    recent_msgs = non_system[-keep_last_n:]

    if not old_msgs:
        return messages

    old_parts = []
    for m in old_msgs:
        role = m.get("role", "?")
        content = m.get("content", "")
        if isinstance(content, str) and content.strip():
            old_parts.append(f"[{role}]: {content[:500]}")

    if not old_parts:
        return messages

    old_text = "\n".join(old_parts)[:8000]

    try:
        compact_model, compact_provider = _get_litellm_model("metadata")
        if not compact_model:
            # No LLM available — fallback to truncation
            summary = "\n".join(old_parts[:5])[:2000]
            compact_msg = {"role": "user", "content": f"[Previous analysis — truncated]\n\n{summary}\n\n[Continuing]"}
            result = ([system_msg] if system_msg else []) + [compact_msg] + list(recent_msgs)
            return result
        from claude_runner import _glm_kwargs, _safe_temperature, model_out_limit
        _ckw = {
            "model": compact_model, "max_tokens": model_out_limit(compact_model),
            "temperature": _safe_temperature(compact_model, 0),
            "messages": [{
                "role": "user",
                "content": (
                    "Summarize this conversation into key findings. "
                    "KEEP: file paths, line numbers, function names, errors, root cause hypotheses, "
                    "relevant code snippets (function signatures, key lines, config values), and conclusions. "
                    "REMOVE: duplicate searches, verbose directory listings, and repeated tool metadata.\n\n"
                    f"{old_text}"
                ),
            }],
        }
        _ckw.update(_glm_kwargs(compact_model, compact_provider, "metadata"))
        # asyncio.to_thread auto-propagates contextvars (3.10+).
        # 2026-05-18 fix: tag the cost row with stage='compaction' so
        # compaction cost is visible separately in admin views.
        # Pre-fix it inherited the parent stage (analysis/planning/
        # execution) and was the biggest hidden line-item in long
        # agent loops.
        from cost import context as _cost_ctx  # noqa: PLC0415

        # ── 2026-05-25 explicit-charge (Option B) ──
        from cost.explicit_charge import (  # noqa: PLC0415
            charge_completion,
            mark_skip_hook_charge,
        )
        mark_skip_hook_charge(_ckw)
        with _cost_ctx.scope(stage="compaction"):
            import time as _t_cp  # noqa: PLC0415
            _t0_cp = _t_cp.perf_counter()
            resp = await asyncio.to_thread(litellm.completion, **_ckw)
            charge_completion(
                kwargs=_ckw,
                resp=resp,
                latency_ms=int(
                    (_t_cp.perf_counter() - _t0_cp) * 1000
                ),
            )
        summary = resp.choices[0].message.content or ""
    except Exception:
        summary = "\n".join(old_parts[:5])[:2000]

    compact_msg = {
        "role": "user",
        "content": f"[Previous analysis — summarized]\n\n{summary}\n\n[Continuing]",
    }

    result = []
    if system_msg:
        result.append(system_msg)
    result.append(compact_msg)
    result.extend(recent_msgs)
    return result


# ═══════════════════════════════════════════════════════════════════════
# Tool result budget
# ═══════════════════════════════════════════════════════════════════════

_result_files: list[str] = []


def _apply_result_budget(result: str, tool_name: str) -> str:
    if len(result) <= LARGE_RESULT_THRESHOLD:
        return result[:MAX_TOOL_RESULT_CHARS]
    try:
        fd, path = tempfile.mkstemp(prefix=f"sq_tool_{tool_name}_", suffix=".txt")
        with os.fdopen(fd, "w") as f:
            f.write(result)
        _result_files.append(path)
        preview = result[:2000]
        return f"{preview}\n\n[... {len(result):,} chars — full output: {path}]"
    except Exception:
        return result[:MAX_TOOL_RESULT_CHARS]


def _cleanup_result_files():
    for path in _result_files:
        try:
            os.unlink(path)
        except Exception:
            pass
    _result_files.clear()


# ═══════════════════════════════════════════════════════════════════════
# QueryEngine
# ═══════════════════════════════════════════════════════════════════════

class QueryEngine:
    """
    Agent loop with all Claude Code patterns.
    Tracks per-turn metrics and ensures prompt cache stability.
    """

    def __init__(self, model, tool_defs, tool_map, system,
                 max_rounds=20, max_tool_calls=80, on_tool_call=None, cancel_check=None,
                 extra_kwargs=None, task_type="analysis", on_text=None):
        self.model = model
        self.tool_defs = tool_defs
        self.tool_map = tool_map
        self.system = system
        self.cancel_check = cancel_check  # callable() → True if cancelled
        self.extra_kwargs = extra_kwargs or {}  # GLM api_base/api_key etc.
        # Stage selector — used for fallback/escalation lookups so the
        # right tier's chain is walked when the primary fails.
        self.task_type = task_type
        # Freeze system prompt hash — detect accidental mutations
        self._system_hash = hash(system)
        self.max_rounds = max_rounds
        self.max_tool_calls = max_tool_calls
        self.on_tool_call = on_tool_call
        # Fires whenever the model emits reasoning text before/between
        # tool calls. Signature: on_text(round_n: int, text: str) → None.
        self.on_text = on_text
        self.total_tool_calls = 0
        self.total_rounds = 0  # ACTUAL rounds run, vs max_rounds (the cap)
        # Read-first gate (2026-09-11): how much SOURCE the run has actually seen,
        # and whether we've already forced a read. The #1 spec-death is the
        # planner exhausting its budget having read ZERO code — see
        # v2/agents/planner_read_first.
        self._code_exposure = 0
        self._read_first_forced = False
        # 2026-06-05 fix: track whether a submit_* tool was called
        # (planner / spec_gen / analyzer / discovery / metadata each
        # have their own submit_* tool that captures structured output
        # into a closure dict — the tool call IS the answer). Without
        # this flag the force_answer fallback would mistake a clean
        # tool-call round for "no output" and burn $$ + crash on the
        # malformed-conversation BadRequest. Verified live against
        # DeepSeek API: it correctly returns content="" + tool_calls
        # when calling submit_* — only our engine misread that as
        # failure.
        self.submit_tool_called = False
        # One-shot: the tool-budget-exhaustion break was deferred once so an
        # unsubmitted planning pass gets its forced submit_plan round (see the
        # round-top break below + planner_force_plan.should_defer_budget_break).
        self._budget_break_deferred = False
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.cache_creation_tokens = 0  # Anthropic prompt-cache writes (full $3/1M)
        self.cache_read_tokens = 0      # Anthropic prompt-cache reads (10× cheaper)
        self.compaction_count = 0
        self.collapse_count = 0
        self.compact_failures = 0
        # Context-management thresholds, resolved ONCE per engine (ops-tunable,
        # 2026-07-18). Read here — not per-round — so the hot loop stays free of
        # flag lookups. Defaults engage collapse sooner on long agentic loops.
        self.collapse_threshold = _ctx_threshold("collapse_threshold_chars")
        self.compact_threshold = _ctx_threshold("compact_threshold_chars")
        # Tool-call repetition tracking — abort when stuck in a loop.
        # Stores fingerprints of the last N tool calls; if any single
        # fingerprint reappears LOOP_THRESHOLD times, force conclusion.
        self._recent_tool_calls: list[str] = []
        self._loop_forced = False
        # Per-turn metrics
        self.turn_metrics: list[dict] = []

    async def run(self, messages: list) -> str:
        import litellm

        # 2026-06-10 — sanitize the OpenAI tool-call invariant on ENTRY.
        # Root-cause fix for the DeepSeek 400 "An assistant message with
        # 'tool_calls' must be followed by tool messages responding to
        # each 'tool_call_id'". When the chain-walker hands a conversation
        # from one model to the next (or a round was cut off by an
        # upstream provider error), the history can contain an assistant
        # tool_calls turn whose replies are missing. Bedrock Anthropic
        # eats it; DeepSeek / OpenAI-strict reject the whole request.
        # Repair once, here, so EVERY model entry point (chain-walk
        # hand-off, retry, resume) sees a spec-valid list — not just the
        # force_answer path that already had _force_answer_reduce_messages.
        messages = _sanitize_tool_call_invariant(messages)

        final_text = ""
        output_token_retries = 0
        # Local debugging flag — set SQ_VERBOSE_LLM=true in .env.local
        # to dump per-round LLM thinking, tool calls + their args, and
        # tool result previews to the terminal. Off in prod (high noise).
        _verbose = (os.getenv("SQ_VERBOSE_LLM", "") or "").strip().lower() == "true"

        if _verbose:
            from v2.pipeline_log import llm_call as _ql
            from v2.pipeline_log import stage_start as _qs
            _sys_msg = next(
                (m for m in messages if m.get("role") == "system"), None,
            )
            _user_msg = next(
                (m for m in messages if m.get("role") == "user"), None,
            )
            _sys_text = (_sys_msg.get("content", "") if _sys_msg else "") or ""
            _u_text = (_user_msg.get("content", "") if _user_msg else "") or ""
            if not isinstance(_sys_text, str):
                _sys_text = ""
            if not isinstance(_u_text, str):
                _u_text = ""
            _qs(
                f"LLM_ENGINE ({self.task_type})",
                model=self.model,
                max_rounds=self.max_rounds,
            )
            _ql(
                task_type=self.task_type,
                model=self.model,
                system_chars=len(_sys_text),
                user_chars=len(_u_text),
                system_preview=_sys_text[:150],
                user_preview=_u_text[:150],
            )

        for _round in range(self.max_rounds):
            _turn_start = time.time()
            _turn_tool_count = 0
            self.total_rounds = _round + 1
            if _verbose:
                from v2.pipeline_log import stage_start as _pr
                _pr(f"ROUND {_round + 1}/{self.max_rounds} ({self.task_type})", model=self.model)

            # Check cancellation EVERY round — instant stop on cancel
            if self.cancel_check and self.cancel_check():
                print(f"[engine] CANCELLED — stopping at round {_round + 1}", flush=True)
                break

            if self.total_tool_calls >= self.max_tool_calls:
                # ── budget-break defer for an unsubmitted planning pass ──
                # A planning pass whose parallel read batch overshot the
                # force-plan margin breaks HERE — at the round top, BEFORE the
                # force-plan gate below runs — and returns "Analysis produced no
                # output" with zero execution. Defer this break exactly ONCE so
                # the deferred round runs and the EXISTING force-plan gate pins
                # submit_plan (budget_near is now trivially true). Reuses the
                # round's own capture / billing / stall-guard. Never raises.
                _defer_break = False
                try:
                    from v2.agents.planner_force_plan import (  # noqa: PLC0415
                        should_defer_budget_break,
                    )
                    _defer_break = should_defer_budget_break(
                        task_type=self.task_type,
                        submit_tool_called=getattr(self, "submit_tool_called", False),
                        tool_names=[
                            (_td.get("function") or {}).get("name")
                            for _td in (self.tool_defs or [])
                            if isinstance(_td, dict)
                        ],
                        already_deferred=getattr(self, "_budget_break_deferred", False),
                    )
                except Exception as _dbb_err:  # noqa: BLE001
                    print(f"[engine] budget-break defer gate skipped: {_dbb_err}", flush=True)
                    _defer_break = False
                if _defer_break:
                    self._budget_break_deferred = True
                    print(
                        "[engine] Tool budget exhausted on unsubmitted planning "
                        "pass — deferring break ONE round to force submit_plan",
                        flush=True,
                    )
                else:
                    print(f"[engine] Tool budget exhausted ({self.max_tool_calls})", flush=True)
                    break

            # ── Enhancement: mid-analysis clarification nudge ──
            # At 45% of rounds, if no output yet, nudge the model to
            # conclude or ask. Lowered from 60% (2026-06-27): on simple
            # 1-file specs the analyzer/planner routinely ran 13-14 of 20
            # rounds and only converged AFTER this nudge, so firing it
            # earlier trims the wandering tail. Stays gated on "still
            # spinning" (<500 chars out AND >5 tool calls) + the
            # `clarification` flag, so genuinely deep work (which has real
            # partial output by then) is untouched.
            _nudge_round = int(self.max_rounds * 0.45)
            if _round == _nudge_round and len(final_text.strip()) < 500 and self.total_tool_calls > 5:
                try:
                    from v2.feature_flags import is_enabled as _ff_check
                    if _ff_check("clarification"):
                        from v2.enhancements import build_clarification_nudge
                        _nudge = build_clarification_nudge(_round, self.max_rounds, self.total_tool_calls)
                        messages.append({"role": "user", "content": _nudge})
                        print(f"[engine] Injected clarification nudge at round {_round + 1}", flush=True)
                except Exception:
                    pass

            # ── 2026-06-09 — late-stage round-budget pressure ──
            # At 80% of rounds (round 16 of 20), if the model has been
            # tool-calling without producing prose AND submit_* hasn't
            # fired, push HARD: "decide now". This is unconditional
            # (no feature flag) because the failure mode it catches is
            # the dominant cause of "Analysis produced no output":
            # reasoning models that loop on read_file / search_codebase
            # forever and never commit to a plan or finding.
            #
            # Different from the 60% clarification nudge:
            #   - Fires later (80% vs 60%)
            #   - Mentions submit_plan / submit_analysis BY NAME if the
            #     engine knows those tools are wired
            #   - One-shot — guarded by `_late_nudge_fired` so we don't
            #     spam every round after 80%
            _pressure_round = int(self.max_rounds * 0.8)
            if (
                _round == _pressure_round
                and len(final_text.strip()) < 500
                and not getattr(self, "submit_tool_called", False)
                and not getattr(self, "_late_nudge_fired", False)
            ):
                self._late_nudge_fired = True
                _remaining = self.max_rounds - _round
                # Detect whether submit_* tools are wired so we can name
                # them in the nudge. tool_defs is a list of dicts with
                # `function.name`.
                _submit_names = []
                try:
                    for _td in (self.tool_defs or []):
                        _n = (
                            (_td.get("function") or {}).get("name")
                            if isinstance(_td, dict) else ""
                        )
                        if _n and _n.startswith("submit_"):
                            _submit_names.append(_n)
                except Exception:
                    _submit_names = []
                if _submit_names:
                    _names_phrase = " or ".join(f"`{n}`" for n in _submit_names)
                    _pressure_msg = (
                        f"You have {_remaining} rounds left out of "
                        f"{self.max_rounds}. STOP investigating and call "
                        f"{_names_phrase} now with whatever findings or plan "
                        f"you have. A partial structured answer beats an "
                        f"empty response. Do not start new file reads."
                    )
                else:
                    _pressure_msg = (
                        f"You have {_remaining} rounds left out of "
                        f"{self.max_rounds}. STOP investigating and WRITE "
                        f"your final answer now using everything you have "
                        f"so far. Do not start new file reads or tool calls. "
                        f"A partial answer beats an empty response."
                    )
                messages.append({"role": "user", "content": _pressure_msg})
                print(
                    f"[engine] Injected late-stage pressure nudge at round "
                    f"{_round + 1}/{self.max_rounds} "
                    f"(tools={self.total_tool_calls}, text={len(final_text)}, "
                    f"submit_offered={bool(_submit_names)})",
                    flush=True,
                )

            # ── Verify system prompt stability (cache optimization) ──
            if messages and messages[0].get("role") == "system":
                if hash(messages[0].get("content", "")) != self._system_hash:
                    # System prompt mutated — restore it (prevents cache bust)
                    messages[0] = {"role": "system", "content": self.system}

            # ── Level 1: Context collapse (free) ──
            msg_chars = _estimate_chars(messages)
            if msg_chars > self.collapse_threshold:
                messages, did_collapse = _collapse_old_messages(messages)
                if did_collapse:
                    self.collapse_count += 1
                    new_chars = _estimate_chars(messages)
                    print(f"[engine] Collapsed: {msg_chars:,} → {new_chars:,} chars", flush=True)
                    msg_chars = new_chars

            # ── Level 2: Auto-compaction (LLM) ──
            if msg_chars > self.compact_threshold and self.compact_failures < COMPACT_MAX_FAILURES:
                try:
                    messages = await _compact_messages(messages, self.model)
                    self.compaction_count += 1
                    self.compact_failures = 0
                except Exception as e:
                    self.compact_failures += 1
                    print(f"[engine] Compaction failed ({self.compact_failures}/{COMPACT_MAX_FAILURES}): {e}", flush=True)

            # ── Streaming LLM call with early tool execution ──
            # Tools start executing AS SOON as they're detected in the stream,
            # not after the full response completes. Saves 2-5s per round.
            try:
                _stream_text = ""
                _stream_tool_calls = []
                _stream_finish = None
                _early_tool_futures = []  # Read-only tools started during streaming

                def _do_stream(_m):
                    """Run streaming completion in thread (blocking I/O)."""
                    # Per-model output budgets. Picking too low truncates
                    # long analyses mid-diff; the gate then (correctly)
                    # flags the truncated output as "file content dump"
                    # because the proposed-changes section never lands.
                    #   GLM 5.x  : 131K (default 65K)
                    #   GLM 4.x  : 65K
                    #   Kimi K2  : 32K (thinking + answer)
                    #   Claude 4 : 32K (Sonnet/Opus 4.x support 64K — half for safety)
                    #   Gemini   : 16K
                    #   Older    : 8K  (Sonnet 3.x default; bump via beta header upstream if needed)
                    from claude_runner import _safe_temperature as _safe_t
                    from claude_runner import model_out_limit as _model_out_limit
                    # Output cap via the shared helper so spec_gen and the
                    # unified analyzer use the same numbers (claude_runner.
                    # model_out_limit). The whole inline 6-branch ladder
                    # that used to live here was duplicate logic.
                    _out_limit = _model_out_limit(self.model or "")
                    # Anthropic prompt caching (Bedrock). Inserts
                    # cache_control: ephemeral on system + first user +
                    # last tool result. Up to 70% cheaper per call on
                    # multi-round agentic loops where the static portion
                    # of the prompt dominates. No-op for non-Anthropic.
                    _cached_messages = _apply_anthropic_cache_breakpoints(
                        _m, self.model, agentic=True,
                    )
                    # 4th cache breakpoint: tools array. ~10 tool schemas
                    # × 3-5KB per entry was re-billing every round; cache
                    # the whole array via the last tool def.
                    _cached_tools = _apply_anthropic_cache_to_tools(
                        self.tool_defs, self.model,
                    ) if self.tool_defs else None
                    # ── 2026-05-19 (cache-miss fix) ──
                    # LiteLLM Bedrock streaming silently drops Anthropic
                    # prompt caching. The same model (Sonnet 4.6) caches
                    # correctly when called non-streaming OR through the
                    # anthropic SDK direct (executor's path). Live
                    # evidence: 79 streaming planning rows with
                    # cache_read=cache_write=0 vs 149 non-streaming rows
                    # with 4.6M cache_read tokens — same model.
                    #
                    # Fix: for Anthropic-on-Bedrock specifically, use
                    # stream=False so cache_control reaches the model.
                    # Other providers (GLM/Qwen/Kimi/Gemma/Nova) keep
                    # streaming for UX. Kill switch:
                    # SQ_FORCE_STREAM_ANTHROPIC=true reverts.
                    _force_stream = (
                        os.getenv("SQ_FORCE_STREAM_ANTHROPIC", "").strip().lower()
                        in {"1", "true", "yes"}
                    )
                    _use_stream = True
                    if _is_anthropic_model(self.model) and not _force_stream:
                        _use_stream = False
                    _kwargs = {
                        "model": self.model, "max_tokens": _out_limit,
                        "temperature": _safe_t(self.model, 0),
                        "tools": _cached_tools,
                        "messages": _cached_messages, "stream": _use_stream,
                    }
                    # ── FINAL-ROUND plan commit (2026-09-14, spec_0679d9) ──
                    # A planning pass that looped its whole budget reading source
                    # but never called submit_plan returns EMPTY ("Analysis
                    # produced no output") → the milestone silently drops to
                    # partial with zero execution. On the LAST round, if
                    # submit_plan is wired and still hasn't fired, PIN tool_choice
                    # to it so the model must emit the plan (the loop's existing
                    # capture turns the args into the machine plan; a genuine
                    # blocker still surfaces via the BLOCKED: escape hatch INSIDE
                    # submit_plan). Pure predicate; one round, planning-only.
                    try:
                        from v2.agents.planner_force_plan import (  # noqa: PLC0415
                            SUBMIT_PLAN_TOOL_CHOICE,
                            should_force_submit_plan,
                        )
                        if should_force_submit_plan(
                            task_type=self.task_type,
                            submit_tool_called=getattr(self, "submit_tool_called", False),
                            round_idx=_round,
                            max_rounds=self.max_rounds,
                            tool_names=[
                                (_td.get("function") or {}).get("name")
                                for _td in (self.tool_defs or [])
                                if isinstance(_td, dict)
                            ],
                            total_tool_calls=self.total_tool_calls,
                            max_tool_calls=self.max_tool_calls,
                        ):
                            _kwargs["tool_choice"] = SUBMIT_PLAN_TOOL_CHOICE
                            print(
                                "[engine] FINAL planning round, no plan yet — "
                                "forcing submit_plan (tool_choice)",
                                flush=True,
                            )
                    except Exception as _ffp_err:  # noqa: BLE001
                        print(f"[engine] force-plan gate skipped: {_ffp_err}", flush=True)
                    # 2026-06-16 (cache-accounting fix) — OpenAI-compatible
                    # providers (Kimi/DeepSeek/GLM/Qwen) return NO `usage`
                    # object on a stream unless stream_options.include_usage
                    # is set, so their server-side prompt-cache hits
                    # (prompt_cache_hit_tokens / cached_tokens) were lost →
                    # analysis+planning recorded 0% cache despite the
                    # providers caching ~90% (proven: same models cache fine
                    # in discovery/execution/deep_analysis, which call
                    # NON-streaming). Request usage on the final chunk. No
                    # effect on output; Anthropic uses stream=False so this
                    # only touches the streaming providers.
                    if _use_stream:
                        _kwargs["stream_options"] = {"include_usage": True}
                    _kwargs.update(self.extra_kwargs)
                    # ── 2026-05-18 (Phase A: A8) ──
                    # Tell the LiteLLM cost hook to skip its automatic
                    # charge for this streaming call — we'll charge
                    # explicitly below with full accounting (including
                    # cache_creation_tokens + cache_read_tokens from the
                    # last chunk's usage). LiteLLM's streaming callback
                    # passes inconsistent usage shapes across providers
                    # and often loses Anthropic's cache fields.
                    from cost import context as _cost_ctx  # noqa: PLC0415
                    _ctx_now = _cost_ctx.get()
                    _meta_existing = _kwargs.get("metadata") or {}
                    _bill_existing = dict(_meta_existing.get("_squadcode_billing") or {})
                    _bill_existing.update({
                        "spec_id":    _ctx_now.spec_id,
                        "todo_id":    _ctx_now.todo_id,
                        "project_id": _ctx_now.project_id,
                        "tenant_id":  _ctx_now.tenant_id,
                        "stage":      _ctx_now.stage,
                        "skip_hook_charge": True,
                    })
                    _meta_existing["_squadcode_billing"] = _bill_existing
                    _kwargs["metadata"] = _meta_existing
                    # ── 2026-05-19 (cache-diagnostic, env-gated) ──
                    # Anthropic-on-Bedrock planning rows have shown
                    # cache_read=cache_write=0 across the board despite
                    # _apply_anthropic_cache_breakpoints firing. Enable
                    # SQ_DEBUG_LITELLM_CACHE=true to log:
                    #   • whether cache_control blocks made it onto the
                    #     messages + tools we send
                    #   • the raw `usage` object Bedrock returns post-
                    #     stream (does it carry cache_creation /
                    #     cache_read at all on streaming?)
                    # One log line per round when enabled — keep it OFF
                    # in prod unless actively investigating.
                    _DEBUG_CACHE = (
                        os.getenv("SQ_DEBUG_LITELLM_CACHE", "").strip().lower()
                        in {"1", "true", "yes"}
                    )
                    if _DEBUG_CACHE and _is_anthropic_model(self.model):
                        try:
                            _cc_msg_blocks = _count_cache_control_in_messages(
                                _cached_messages
                            )
                            _cc_tool_blocks = _count_cache_control_in_tools(
                                _cached_tools
                            )
                            print(
                                f"[cache.debug] before call: model={self.model} "
                                f"msg_cache_blocks={_cc_msg_blocks} "
                                f"tool_cache_blocks={_cc_tool_blocks} "
                                f"msg_count={len(_cached_messages or [])} "
                                f"tool_count={len(_cached_tools or [])}",
                                flush=True,
                            )
                        except Exception as _dbg_e:
                            print(
                                f"[cache.debug] pre-call log failed: {_dbg_e}",
                                flush=True,
                            )
                    # Wall-clock for this round — passed to _charge_round
                    # below so streaming cost rows land with a real
                    # latency_ms instead of 0. The litellm hook computes
                    # this on its own path, but it's skipped here via
                    # `skip_hook_charge=True`, so the engine measures.
                    import time as _t_stream  # noqa: PLC0415
                    _stream_t0 = _t_stream.monotonic()
                    resp = litellm.completion(**_kwargs)
                    text_parts = []
                    reasoning_parts = []  # GLM: preserve reasoning_content per docs
                    tool_calls_acc = {}  # {index: {id, name, arguments}}
                    finish_reason = None
                    usage = None

                    if _use_stream:
                        for chunk in resp:
                            # Capture usage FIRST: with stream_options.
                            # include_usage the final chunk carries `usage`
                            # but has EMPTY choices (no delta). The old code
                            # `continue`d on no-delta and never read it →
                            # cache/token usage from streamed providers was
                            # dropped. Read it before the delta short-circuit.
                            if getattr(chunk, "usage", None):
                                usage = chunk.usage
                            delta = chunk.choices[0].delta if chunk.choices else None
                            if not delta:
                                continue
                            if delta.content:
                                text_parts.append(delta.content)
                            # GLM docs: capture reasoning_content to preserve across rounds
                            _rc = getattr(delta, "reasoning_content", None)
                            if _rc:
                                reasoning_parts.append(_rc)
                            if delta.tool_calls:
                                for tc in delta.tool_calls:
                                    idx = tc.index
                                    if idx not in tool_calls_acc:
                                        tool_calls_acc[idx] = {
                                            "id": tc.id or "",
                                            "name": getattr(tc.function, "name", "") or "",
                                            "arguments": "",
                                        }
                                    if tc.id:
                                        tool_calls_acc[idx]["id"] = tc.id
                                    if hasattr(tc, "function") and tc.function:
                                        if tc.function.name:
                                            tool_calls_acc[idx]["name"] = tc.function.name
                                        if tc.function.arguments:
                                            tool_calls_acc[idx]["arguments"] += tc.function.arguments
                            if chunk.choices[0].finish_reason:
                                finish_reason = chunk.choices[0].finish_reason
                            if hasattr(chunk, "usage") and chunk.usage:
                                usage = chunk.usage
                    else:
                        # Non-streaming branch — Anthropic-on-Bedrock path
                        # where caching only works without stream=True.
                        # Pull the same fields the streaming loop would
                        # accumulate, in one shot.
                        _msg = resp.choices[0].message if resp.choices else None
                        if _msg is not None:
                            if getattr(_msg, "content", None):
                                text_parts.append(_msg.content)
                            _rc = getattr(_msg, "reasoning_content", None)
                            if _rc:
                                reasoning_parts.append(_rc)
                            _tcs = getattr(_msg, "tool_calls", None) or []
                            for idx, tc in enumerate(_tcs):
                                _tc_id = getattr(tc, "id", "") or ""
                                _tc_fn = getattr(tc, "function", None)
                                _tc_name = getattr(_tc_fn, "name", "") if _tc_fn else ""
                                _tc_args = getattr(_tc_fn, "arguments", "") if _tc_fn else ""
                                tool_calls_acc[idx] = {
                                    "id": _tc_id,
                                    "name": _tc_name,
                                    "arguments": _tc_args or "",
                                }
                        if resp.choices:
                            finish_reason = getattr(
                                resp.choices[0], "finish_reason", None,
                            )
                        if getattr(resp, "usage", None):
                            usage = resp.usage

                    # Build tool calls list
                    built_tools = []
                    for idx in sorted(tool_calls_acc.keys()):
                        tc = tool_calls_acc[idx]
                        if tc["name"] and tc["id"]:
                            built_tools.append(type('TC', (), {
                                'id': tc["id"],
                                'function': type('Fn', (), {
                                    'name': tc["name"],
                                    'arguments': tc["arguments"],
                                })(),
                            })())

                    # Measured wall-clock for this round — cached in the
                    # outer scope via the return dict so _charge_round
                    # can pass it (fixes Phase A streaming rows that
                    # landed with latency_ms=0).
                    try:
                        _latency_ms = int(
                            (_t_stream.monotonic() - _stream_t0) * 1000
                        )
                    except Exception:
                        _latency_ms = None
                    return {
                        "text": "".join(text_parts),
                        "reasoning_content": "".join(reasoning_parts),
                        "tool_calls": built_tools,
                        "finish_reason": finish_reason,
                        "usage": usage,
                        "latency_ms": _latency_ms,
                        "use_stream": _use_stream,
                    }

                # NOTE: no asyncio.wait_for — slow local models must be
                # allowed to complete streaming without being killed.
                # asyncio.to_thread (3.10+) propagates contextvars to the
                # worker thread automatically — this is the supported
                # way to fan out into a thread while preserving the
                # billing scope (spec_id/tenant_id/stage). Earlier
                # attempt to use run_in_executor + copy_context.run
                # silently swallowed the engine's print() output.
                _stream_result = await asyncio.to_thread(_do_stream, list(messages))
                _stream_text = _stream_result["text"]
                _stream_reasoning = _stream_result.get("reasoning_content", "")
                _stream_tool_calls = _stream_result["tool_calls"]
                _stream_finish = _stream_result["finish_reason"]
                _stream_usage = _stream_result.get("usage")
                _round_latency_ms = _stream_result.get("latency_ms")
                _stream_used = _stream_result.get("use_stream", True)

            except Exception as e:
                err_name = type(e).__name__
                err_str = str(e)
                print(f"[engine] LLM error on {self.model}: {err_name}: {err_str[:200]}", flush=True)
                # ── 2026-05-18 fix (Phase A: A3) ──
                # CapBlocked is non-transient by design — propagate.
                if err_name == "CapBlocked":
                    raise
                # Only walk the chain on transient errors. Pre-fix this
                # branch fired on ANY exception — a validation/schema
                # error burned the only fallback slot.
                _is_transient = (
                    "Timeout" in err_name
                    or "RateLimit" in err_name
                    or "ServiceUnavailable" in err_str
                    or "Throttling" in err_str
                    or "503" in err_str or "502" in err_str or "504" in err_str
                    or "Overloaded" in err_str
                    or "ModelErrorException" in err_str
                    or "InternalServerError" in err_str
                )
                if not _is_transient:
                    break
                # Pre-fix walked ONE hop max via `_fallback_attempted`
                # flag. Now: walk the whole DB chain up to a hard cap.
                # Same shape as `_LitellmAnthropicShim.create` after
                # Phase A: A2.
                _chain_hops = int(getattr(self, '_fallback_attempted', 0) or 0)
                if _chain_hops >= 6:
                    print(
                        f"[engine] chain walk exhausted after {_chain_hops} hops — bailing",
                        flush=True,
                    )
                    break
                try:
                    from claude_runner import _get_litellm_fallback, _glm_kwargs
                    _fb_model, _fb_provider = _get_litellm_fallback(self.model, self.task_type)
                    if _fb_model:
                        print(
                            f"[engine] walking to {_fb_model} (task={self.task_type}, "
                            f"hop {_chain_hops + 1})",
                            flush=True,
                        )
                        self._fallback_attempted = _chain_hops + 1
                        self.model = _fb_model
                        self.extra_kwargs = _glm_kwargs(_fb_model, _fb_provider, self.task_type)
                        # Reset messages — keep system + user only
                        messages = [m for m in messages if m.get("role") in ("system", "user")]
                        continue
                except Exception as _fb_err:
                    print(
                        f"[engine] fallback resolution failed: {_fb_err}",
                        flush=True,
                    )
                break

            _round_input = 0
            _round_output = 0
            _round_cache_create = 0
            _round_cache_read = 0
            if _stream_usage:
                _round_input = getattr(_stream_usage, "prompt_tokens", 0) or 0
                _round_output = getattr(_stream_usage, "completion_tokens", 0) or 0
                self.total_input_tokens += _round_input
                self.total_output_tokens += _round_output
                # Anthropic Bedrock returns cache_creation_input_tokens
                # and cache_read_input_tokens on `usage`. LiteLLM passes
                # them through. Track separately so the cost panel can
                # show cache efficiency (% of input tokens served from
                # cache at $0.30/1M instead of $3/1M).
                _round_cache_create = getattr(_stream_usage, "cache_creation_input_tokens", 0) or 0
                _round_cache_read = getattr(_stream_usage, "cache_read_input_tokens", 0) or 0
                # ── 2026-06-26 fix: capture OpenAI-compat cache hits ──
                # Kimi/DeepSeek/GLM/Qwen ARE the analysis+planning models,
                # but they report server-side prompt-cache hits in fields
                # OTHER than Anthropic's cache_read_input_tokens — so the
                # line above read 0 for them and the cost panel showed
                # planning/analysis at 0% cache even though these providers
                # cache ~90% (proven live: identical-prefix repeat call →
                # Kimi 333/333, DeepSeek 256/343 cached). This was the real
                # "planning 0% cache" root cause — a streamed-usage field
                # mismatch, NOT a prefix mutation. Mirror cost.litellm_hook
                # ._extract_usage: OpenAI-style prompt_tokens_details
                # .cached_tokens, then DeepSeek-native prompt_cache_hit_tokens.
                # Read-only accounting fix — only surfaces cache tokens the
                # provider already reported (can never over-count).
                if not _round_cache_read:
                    _ptd = getattr(_stream_usage, "prompt_tokens_details", None)
                    if isinstance(_ptd, dict):
                        _round_cache_read = int(_ptd.get("cached_tokens", 0) or 0)
                    elif _ptd is not None:
                        _round_cache_read = int(getattr(_ptd, "cached_tokens", 0) or 0)
                    if not _round_cache_read:
                        _round_cache_read = int(
                            getattr(_stream_usage, "prompt_cache_hit_tokens", 0) or 0
                        )
                self.cache_creation_tokens += _round_cache_create
                self.cache_read_tokens += _round_cache_read
                # ── 2026-05-19 (cache-diagnostic, env-gated) ──
                # Dump every attribute Bedrock returns on its usage
                # object so we can tell whether cache fields are absent
                # vs present-but-zero. LiteLLM's streaming usage shape
                # varies across providers; this prints the truth.
                _debug_cache_outer = (
                    os.getenv("SQ_DEBUG_LITELLM_CACHE", "").strip().lower()
                    in {"1", "true", "yes"}
                )
                if _debug_cache_outer and _is_anthropic_model(self.model):
                    try:
                        _usage_dict: dict[str, Any] = {}
                        for _attr in dir(_stream_usage):
                            if _attr.startswith("_"):
                                continue
                            try:
                                _v = getattr(_stream_usage, _attr)
                            except Exception:
                                continue
                            if callable(_v):
                                continue
                            _usage_dict[_attr] = _v
                        print(
                            f"[cache.debug] post-stream usage: model={self.model} "
                            f"input={_round_input} output={_round_output} "
                            f"cache_create={_round_cache_create} "
                            f"cache_read={_round_cache_read} "
                            f"use_stream={_stream_used} "
                            f"raw_usage_keys={sorted(_usage_dict.keys())} "
                            f"raw_usage_vals={ {k: v for k, v in _usage_dict.items() if not isinstance(v, (list, dict))} }",
                            flush=True,
                        )
                    except Exception as _dbg_e2:
                        print(
                            f"[cache.debug] post-stream log failed: {_dbg_e2}",
                            flush=True,
                        )
            else:
                # Streaming often doesn't return usage — estimate from content length
                _round_input = _estimate_chars(messages) // 4  # ~4 chars per token
                _round_output = len(_stream_text or "") // 4
                self.total_input_tokens += _round_input
                self.total_output_tokens += _round_output

            # ── 2026-05-18 (Phase A: A8) ──
            # We told the LiteLLM hook to skip its automatic charge for
            # this streaming call (via metadata `_squadcode_billing.
            # skip_hook_charge=True`); charge explicitly here with full
            # cache-token accounting. The hook was missing cache_read /
            # cache_write on streaming because LiteLLM's streaming
            # callback signature drops Anthropic-specific fields on
            # some providers.
            if _round_input or _round_output:
                try:
                    from cost import context as _cost_ctx_charge  # noqa: PLC0415
                    from cost.meter import charge as _charge_round  # noqa: PLC0415
                    _bill = _cost_ctx_charge.get()
                    _charge_round(
                        spec_id=_bill.spec_id,
                        todo_id=_bill.todo_id,
                        project_id=_bill.project_id,
                        tenant_id=_bill.tenant_id,
                        kind="tokens",
                        model=self.model,
                        input_tokens=_round_input,
                        output_tokens=_round_output,
                        cache_read_tokens=_round_cache_read,
                        cache_write_tokens=_round_cache_create,
                        stage=_bill.stage,
                        latency_ms=_round_latency_ms,
                        metadata={"stage": _bill.stage, "streaming": _stream_used},
                    )
                except Exception as _ch_err:
                    print(
                        f"[engine] streaming charge failed (non-fatal): {_ch_err}",
                        flush=True,
                    )

            # ── 2026-05-16 degeneration detector ─────────────────────────
            # Same pattern as claude_runner: if the model hit the output
            # cap AND the text has very few unique tokens, it's a
            # repetition loop. Don't waste budget on more rounds of the
            # same broken model — fail over to the configured fallback.
            # Example's planner did this 4× on Qwen 3 Next 80B with
            # `"ProviderProviderProvider..."` for 8192 tokens each.
            _round_out_tok = (
                getattr(_stream_usage, "completion_tokens", 0) or 0
                if _stream_usage else (len(_stream_text or "") // 4)
            )
            from claude_runner import model_out_limit as _mol  # noqa: PLC0415
            _round_cap = _mol(self.model or "")
            if _round_out_tok >= _round_cap - 50 and (_stream_text or ""):
                _unique = len(set((_stream_text or "").split()))
                if _unique < 50 and _round_out_tok > 1000:
                    print(
                        f"[engine] DEGENERATION DETECTED on {self.model} "
                        f"round {_round + 1}: out_tok={_round_out_tok} "
                        f"(cap={_round_cap}) unique_tokens={_unique} — "
                        f"failing over",
                        flush=True,
                    )
                    try:
                        from claude_runner import _get_litellm_fallback
                        _fb_model, _fb_provider = _get_litellm_fallback(
                            self.model, self.task_type,
                        )
                        if _fb_model and _fb_model != self.model:
                            print(
                                f"[engine] degen-failover → {_fb_model}",
                                flush=True,
                            )
                            self.model = _fb_model
                            self.extra_kwargs = _glm_kwargs(
                                _fb_model, _fb_provider, self.task_type,
                            )
                            messages = [
                                m for m in messages
                                if m.get("role") in ("system", "user")
                            ]
                            continue
                    except Exception as _dfb_err:
                        print(
                            f"[engine] degen-failover failed: {_dfb_err}",
                            flush=True,
                        )
                    # No fallback — bail this round
                    final_text = (
                        f"LLM degeneration on {self.model}: repeated "
                        f"tokens until {_round_cap}-cap, no fallback configured"
                    )
                    break

            _text = _stream_text
            _tool_calls = _stream_tool_calls

            # Fire on_text whenever the model emits reasoning prose
            # (the "Let me investigate..." preview before tool calls).
            # Only fire when there are also tool calls — pure final
            # answers go through the normal result path, not as
            # progress updates.
            if _text and _tool_calls and self.on_text:
                try:
                    self.on_text(_round + 1, _text)
                except Exception:
                    pass

            if _verbose:
                from v2.pipeline_log import llm_response as _plr
                from v2.pipeline_log import tool_call as _ptc
                if _text:
                    _plr(
                        task_type=self.task_type,
                        ok=True,
                        raw_chars=len(_text),
                        latency_ms=0,
                        preview=_text[:300],
                    )
                if _tool_calls:
                    for _tc in _tool_calls:
                        try:
                            _name = _tc.function.name
                            _args = (_tc.function.arguments or "")[:200]
                        except Exception:
                            _name = "?"
                            _args = "?"
                        _ptc(round_n=_round + 1, name=_name, args_preview=_args)
                if not _tool_calls and not _text:
                    print("│    ⚠️  empty round — model returned nothing", flush=True)

            if _text:
                final_text = _text

            if not _tool_calls and not _text:
                break

            # ── Output token recovery ──
            # Removed the `and not _tool_calls` gate. If the model hit
            # max_tokens while writing prose + proposing tool calls, the
            # prose is truncated mid-sentence. Recover by asking the model
            # to continue, even if partial tool calls were present (they're
            # dropped anyway since we can't execute half-formed calls).
            if _stream_finish == "length":
                output_token_retries += 1
                if output_token_retries <= MAX_OUTPUT_TOKEN_RETRIES:
                    print(f"[engine] Output truncated, recovery attempt {output_token_retries}/{MAX_OUTPUT_TOKEN_RETRIES}", flush=True)
                    # Build assistant message for history
                    _recovery_msg = {"role": "assistant", "content": _text}
                    messages.append(_recovery_msg)
                    messages.append({
                        "role": "user",
                        "content": "Your output was cut off. Continue EXACTLY where you stopped. No recap, no apology.",
                    })
                    continue
                else:
                    print(f"[engine] Output recovery exhausted after {MAX_OUTPUT_TOKEN_RETRIES} attempts", flush=True)
                    break

            if _stream_finish == "stop" or not _tool_calls:
                # ── Refusal recovery: if agent says "I don't have the code", force re-read ──
                _refusal_phrases = [
                    "I don't have the actual code",
                    "I don't have the actual file",
                    "please share", "Please share",
                    "please paste", "Please paste",
                    "Fabricating line numbers",
                    "fabricating line numbers",
                    # Arabic refusal patterns (NOT "let me read first" which is fine)
                    "لا أملك الكود", "لا يمكنني الوصول",
                    "من فضلك شارك", "من فضلك الصق",
                ]
                if final_text and any(p in final_text for p in _refusal_phrases):
                    if not getattr(self, '_reread_attempted', False):
                        self._reread_attempted = True
                        print("[engine] Refusal detected — forcing re-read round", flush=True)
                        messages.append({"role": "assistant", "content": final_text})
                        messages.append({
                            "role": "user",
                            "content": (
                                "WRONG. You DO have full codebase access via tools. "
                                "Use read_file and search_codebase NOW to read the files you need. "
                                "Then write the exact fix with real code from the files."
                            ),
                        })
                        final_text = ""
                        continue
                # ── Read-first on CONCLUDE (SISA 2026-09-14, spec_75851215) ──
                # The refusal list above is a substring allowlist; it missed the
                # planner's REAL zero-read blocks ("I have not read …", "cut off
                # before making any tool calls", "not willing to guess"). The
                # in-loop read-first gate (planner_read_first.should_force_read)
                # only fires near the round budget AND needs total_tool_calls>0,
                # so a planner that CONCLUDES EARLY having opened ZERO source —
                # the worst case, zero tool calls — escapes every net and blocks
                # terminally. Structural, phrasing-independent: a FREE-TEXT
                # (non-submit) planning/analysis conclusion with zero code
                # exposure gets ONE forced source read first. One-shot (shares
                # _read_first_forced → never recurses); skipped on the final
                # round so we never trade a reasoned block for empty output.
                if _round < self.max_rounds - 1:
                    try:
                        from v2.agents.planner_read_first import (  # noqa: PLC0415
                            FORCE_READ_ON_CONCLUDE_MESSAGE as _FRCM,
                        )
                        from v2.agents.planner_read_first import (
                            should_force_read_on_conclude as _sfroc,
                        )
                        if _sfroc(
                            self._code_exposure,
                            self._read_first_forced,
                            task_type=self.task_type,
                            submit_tool_called=self.submit_tool_called,
                        ):
                            self._read_first_forced = True
                            if final_text:
                                messages.append({"role": "assistant", "content": final_text})
                            messages.append({"role": "user", "content": _FRCM})
                            final_text = ""
                            print(
                                f"[engine] read-first-on-conclude: {self.task_type} "
                                "concluding with 0 code exposure — forcing a "
                                "source read before the block/plan",
                                flush=True,
                            )
                            continue
                    except Exception as _frc_err:  # noqa: BLE001
                        print(
                            f"[engine] read-first-on-conclude skipped: {_frc_err}",
                            flush=True,
                        )
                break

            # Reset output token retry on successful tool round
            output_token_retries = 0

            # ── Execute tools ──
            # Build assistant message with tool calls for history.
            #
            # Thinking models REQUIRE their prior-turn reasoning_content to
            # be echoed back in the assistant message across a multi-round
            # tool loop, or they degrade/stall on continuation:
            #   - GLM docs: "Return historical reasoning_content to keep
            #     reasoning coherent."
            #   - Moonshot/Kimi K2.x docs (2026-06): "During multi-step tool
            #     calling, you MUST keep the reasoning_content from the
            #     assistant message in the current turn's tool call within
            #     the context, otherwise an error will be thrown."
            #
            # 2026-06-13 — root cause of the Kimi-at-pri1 spec failures
            # (planner_emitted_empty_plan / "code could not be located"):
            # Kimi K2.7 ran the agentic search loop fine on round 1 but
            # produced empty findings on continuation, because its
            # reasoning_content wasn't surviving the litellm round-trip to
            # Moonshot. litellm's OpenAI-compatible serializer forwards
            # reasoning_content for some providers via the top-level field
            # and for others only via provider_specific_fields. We set BOTH
            # so the prior reasoning reaches the model whichever path
            # litellm uses — non-thinking models simply ignore the extra
            # field. This makes Kimi a viable primary on agentic stages
            # (analysis/planning/execution), where it benchmarks at/above
            # the incumbents on tool use.
            _asst_msg = {"role": "assistant", "content": _text or None}
            if _stream_reasoning:
                _asst_msg["reasoning_content"] = _stream_reasoning
                # Belt-and-braces for providers (Moonshot/Kimi) where
                # litellm reads reasoning_content off provider_specific_fields
                # rather than the top-level key on the OUTbound message.
                _asst_msg["provider_specific_fields"] = {
                    "reasoning_content": _stream_reasoning
                }
            if _tool_calls:
                _asst_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in _tool_calls
                ]
            messages.append(_asst_msg)

            # ── Tool-loop detection ──
            # If the model fires the same tool with the same args 3+ times
            # in a window of 6 calls, it's stuck. Prepend a system notice
            # to break the cycle before the next round (and skip the
            # actual tool execution this round so we stop paying for the
            # repeat output). One-shot — _loop_forced flag prevents the
            # notice from re-firing every round.
            _LOOP_THRESHOLD = 3
            _LOOP_WINDOW = 6
            for tc in _tool_calls:
                _fp = f"{tc.function.name}|{(tc.function.arguments or '')[:300]}"
                self._recent_tool_calls.append(_fp)
            if len(self._recent_tool_calls) > _LOOP_WINDOW:
                self._recent_tool_calls = self._recent_tool_calls[-_LOOP_WINDOW:]
            _loop_hit = (
                not self._loop_forced
                and len(self._recent_tool_calls) >= _LOOP_THRESHOLD
                and any(
                    self._recent_tool_calls.count(fp) >= _LOOP_THRESHOLD
                    for fp in set(self._recent_tool_calls)
                )
            )

            tool_results = await self._execute_tools(_tool_calls)
            for tr in tool_results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tr.tool_call_id,
                    "content": tr.result,
                })

            # ── Read-first gate (2026-09-11): tally the SOURCE this round put in
            # front of the model, so we can force a read before the planner
            # exhausts its budget having seen zero code (the #1 spec-death).
            try:
                from v2.agents import planner_read_first as _prf  # noqa: PLC0415
                self._code_exposure += _prf.round_exposure(tool_results)
                if _prf.should_force_read(
                        self._code_exposure, self.total_tool_calls, _round,
                        self.max_rounds, self._read_first_forced):
                    self._read_first_forced = True
                    messages.append({"role": "user", "content": _prf.FORCE_READ_MESSAGE})
                    print(
                        f"[engine] read-first gate: 0 code exposure at round "
                        f"{_round + 1}/{self.max_rounds} — forcing a source read",
                        flush=True,
                    )
            except Exception as _prf_err:  # noqa: BLE001
                print(f"[engine] read-first gate skipped: {_prf_err}", flush=True)

            if _verbose and tool_results:
                for _tr in tool_results:
                    _r = _tr.result if isinstance(_tr.result, str) else str(_tr.result)
                    from v2.pipeline_log import tool_result as _ptr
                    _ptr(name=getattr(_tr, "name", "?"), chars=len(_r), preview=_r[:200])

            # ── Tool-quality feedback (token-waste fix, 2026-05-01) ─
            # If most/all tool calls this round returned near-empty
            # results (zero-info searches like search_codebase("course
            # component", "*.ts") → 38c), nudge the model on the next
            # round to use specific identifier names instead of
            # generic phrases. Two consecutive useless rounds → force
            # an alternative action.
            _useless = sum(
                1 for tr in tool_results
                if isinstance(tr.result, str) and len(tr.result) < 100
                and getattr(tr, "name", "") in {"search_codebase", "find_files"}
            )
            _all_useless = (
                len(tool_results) > 0
                and _useless == len(tool_results)
            )
            if _all_useless:
                self._consecutive_useless_rounds = getattr(
                    self, "_consecutive_useless_rounds", 0,
                ) + 1
                # Pull the queries we just tried so the nudge is concrete.
                _last_qs: list[str] = []
                for tc in _tool_calls:
                    try:
                        import json as _jq
                        _a = _jq.loads(tc.function.arguments or "{}")
                        if "query" in _a:
                            _last_qs.append(str(_a["query"])[:60])
                        elif "pattern" in _a:
                            _last_qs.append(str(_a["pattern"])[:60])
                    except Exception:
                        pass
                _qs_str = ", ".join(f'"{q}"' for q in _last_qs) or "your last queries"
                if self._consecutive_useless_rounds >= 2:
                    # Two useless rounds in a row → force a directory
                    # listing or an exact-file read.
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Your last 2 rounds of search tools returned no "
                            f"useful results ({_qs_str}). Stop searching with "
                            f"generic phrases. Either:\n"
                            f"  1) Call list_directory on a specific path you "
                            f"already know exists (e.g. 'src/app/views'), or\n"
                            f"  2) read_full_file on a specific file path "
                            f"already mentioned in earlier results.\n"
                            f"Do NOT issue another search_codebase or "
                            f"find_files call this round."
                        ),
                    })
                    print(
                        f"[engine] Tool feedback: 2 useless rounds — "
                        f"forcing list_directory/read_file on round {_round + 2}",
                        flush=True,
                    )
                else:
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Your search returned nothing useful for "
                            f"{_qs_str}. Use SPECIFIC identifier names from "
                            f"the code rather than generic phrases — e.g. "
                            f"'CourseCardComponent' not 'course component', "
                            f"'lesson-detail.component.ts' not 'lesson page'. "
                            f"Or call list_directory to see what files exist."
                        ),
                    })
                    print(
                        f"[engine] Tool feedback: useless round, nudging on round {_round + 2}",
                        flush=True,
                    )
            else:
                # Reset the counter on any productive round.
                self._consecutive_useless_rounds = 0

            if _loop_hit:
                self._loop_forced = True
                print(
                    f"[engine] Tool loop detected at round {_round + 1} "
                    f"({_LOOP_THRESHOLD}× same call in last {_LOOP_WINDOW}) "
                    "— forcing conclusion",
                    flush=True,
                )
                messages.append({
                    "role": "user",
                    "content": (
                        "STOP. You're calling the same tool repeatedly. "
                        "You have enough information. Write your final "
                        "answer now using ONLY what you already know. "
                        "Do NOT call any more tools."
                    ),
                })

            _par = sum(1 for tr in tool_results if tr.is_read_only)
            _seq = sum(1 for tr in tool_results if not tr.is_read_only)
            _turn_tool_count = len(tool_results)
            _turn_duration = time.time() - _turn_start
            self.turn_metrics.append({
                "round": _round + 1,
                "duration_s": round(_turn_duration, 2),
                "tools": _turn_tool_count,
                "parallel": _par,
                "sequential": _seq,
            })
            print(f"[engine] Round {_round + 1}: {_turn_tool_count} tools ({_par}‖ {_seq}→) {_turn_duration:.1f}s total:{self.total_tool_calls}", flush=True)

            # Per-tool detail — name, args (compact), result size, duration.
            # Founder rule: log EVERY LLM tool call so we can see exactly where
            # tokens / time are being spent. No truncation of names; args
            # capped at 200 chars so the line stays one-screen-wide.
            for _tr in tool_results:
                _name = getattr(_tr, "tool_name", None) or getattr(_tr, "name", "?")
                _args = getattr(_tr, "args", None)
                try:
                    import json as _json_args
                    _args_str = _json_args.dumps(_args, ensure_ascii=False, default=str) if _args is not None else "{}"
                except Exception:
                    _args_str = str(_args)
                if len(_args_str) > 200:
                    _args_str = _args_str[:197] + "..."
                _result = _tr.result if isinstance(_tr.result, str) else str(_tr.result)
                _result_chars = len(_result)
                _result_kb = _result_chars / 1024.0
                _dur = getattr(_tr, "duration", 0) or 0
                _ro = "ro" if getattr(_tr, "is_read_only", True) else "rw"
                print(
                    f"[engine]   ↳ {_name}({_args_str}) → {_result_kb:.1f}KB ({_result_chars}c) {_dur:.1f}s [{_ro}]",
                    flush=True,
                )

            from v2.agents.planning import planner_tier as _ptier  # noqa: PLC0415 — no «OK» round
            if _ptier.should_end_on_submit(self.task_type, tool_results):
                final_text = _ptier.SUBMIT_ACK_TEXT  # the old round's ack; "" → "Analysis produced no output"
                break

            # Enhancement: checkpoint every 5 rounds for crash recovery
            if _round > 0 and _round % 5 == 0 and hasattr(self, '_session_id') and self._session_id:
                try:
                    from v2.feature_flags import is_enabled as _ff_ckpt
                    if _ff_ckpt("analysis_checkpoint"):
                        from v2.enhancements import save_checkpoint
                        save_checkpoint(self._session_id, _round, self.total_tool_calls, messages)
                except Exception:
                    pass

        # ── Force answer: model exhausted rounds without writing a real answer ──
        # 2026-06-05 fix: if the model called a submit_* tool, the
        # captured structured args ARE the answer — content="" + a
        # tool_call is OpenAI-correct behavior, NOT a missing answer.
        # Without this gate, every clean DeepSeek planner/spec_gen
        # tool round triggered force_answer, which (a) re-charges the
        # full conversation and (b) crashes on a malformed message
        # rebuild against DeepSeek's strict spec. Verified live: see
        # 2026-06-05 prod log dive (sessions edf57cd3, 03d69ef3).
        if self.submit_tool_called:
            print(
                f"[engine] submit_* tool was called ({self.total_tool_calls} "
                f"total tools) — skipping force_answer; captured args ARE "
                f"the answer",
                flush=True,
            )
            return final_text
        # Skip internal force answer when two_phase_analysis is ON — let the outer code handle it
        _skip_internal_force = False
        if len(final_text.strip()) < 2000 and self.total_tool_calls > 0:
            try:
                from v2.feature_flags import is_enabled as _ff_force
                if _ff_force("two_phase_analysis"):
                    _skip_internal_force = True
                    print("[engine] Skipping internal force answer — two_phase_analysis will handle synthesis", flush=True)
            except Exception:
                pass

            if not _skip_internal_force:
                print(f"[engine] No final text after {self.total_tool_calls} tool calls — forcing answer", flush=True)
                try:
                    forced = await self._force_answer(messages)
                    if forced and len(forced.strip()) > len(final_text.strip()):
                        final_text = forced
                        print(f"[engine] Forced answer: {len(final_text)} chars", flush=True)
                except Exception as e:
                    print(f"[engine] Force answer failed: {e}", flush=True)

        return final_text

    async def _force_answer(self, messages: list) -> str:
        """
        Force the model to produce content. Tools are DISABLED.
        Uses the full conversation history so the model has all its findings.
        Retries with progressively reduced context if output is too short.
        """
        import litellm

        # Keep full history + add stop instruction
        force_messages = list(messages)
        force_messages.append({
            "role": "user",
            "content": (
                "SYSTEM NOTICE: You have used all your investigation rounds.\n"
                "You MUST now write your COMPLETE FINAL ANSWER.\n"
                "Do NOT say you need more information.\n"
                "Do NOT request more tools — tools are disabled.\n"
                "Synthesize ALL your findings into the answer NOW.\n"
                "Write a thorough, structured analysis based on everything you discovered."
            ),
        })

        from claude_runner import _safe_temperature as _safe_t
        from claude_runner import model_out_limit as _model_out_limit
        # Same shared output cap as the discovery loop above.
        _out_limit = _model_out_limit(self.model or "")
        _kwargs = {
            "model": self.model,
            "max_tokens": _out_limit,
            "temperature": _safe_t(self.model, 0),
            "messages": force_messages,
            "stream": False,
            # NO tools — model cannot call functions, MUST write content
        }
        _kwargs.update(self.extra_kwargs)
        # Remove any tools that might leak from extra_kwargs
        _kwargs.pop("tools", None)
        _kwargs.pop("tool_choice", None)

        _best = ""

        # Stall guard around each attempt. A force-answer call that
        # hangs indefinitely is worse than no answer — the session
        # freezes in `analyzing` with no user-facing signal (2026-04-18
        # incident). Upper bound per attempt is generous so a genuinely
        # slow model finishes; only a truly dead socket / rate-limit
        # wall hits the guard.
        import os as _fa_os

        from agent.stall_guard import StalledError, StallMonitor, run_with_stall_guard
        try:
            _fa_stall = float(_fa_os.getenv("FORCE_ANSWER_STALL_SECONDS", "600"))
        except (TypeError, ValueError):
            _fa_stall = 600.0

        for attempt in range(3):
            try:
                _mon = StallMonitor(stall_seconds=_fa_stall, label=f"force_answer[{attempt+1}/3]")
                _mon.tick()
                # asyncio.to_thread auto-propagates contextvars (3.10+).
                # Phase G: G10 — tag the cost row with stage='force_answer'
                # so it shows up separately in admin views instead of
                # inheriting the parent stage (analysis/planning).
                # force_answer is one of the biggest single LLM calls
                # (full conversation + tools off + max output cap).
                from cost import context as _cost_ctx_fa  # noqa: PLC0415

                # ── 2026-05-25 explicit-charge (Option B) ──
                from cost.explicit_charge import (  # noqa: PLC0415
                    charge_completion,
                    mark_skip_hook_charge,
                )
                mark_skip_hook_charge(_kwargs)
                with _cost_ctx_fa.scope(stage="force_answer"):
                    import time as _t_fa  # noqa: PLC0415
                    _t0_fa = _t_fa.perf_counter()
                    resp = await run_with_stall_guard(
                        asyncio.to_thread(litellm.completion, **_kwargs),
                        _mon,
                        check_interval_seconds=15.0,
                    )
                    charge_completion(
                        kwargs=_kwargs,
                        resp=resp,
                        latency_ms=int(
                            (_t_fa.perf_counter() - _t0_fa) * 1000
                        ),
                    )
                content = resp.choices[0].message.content or ""
                # GLM reasoning models: fallback to reasoning_content
                if len(content.strip()) < 100:
                    rc = getattr(resp.choices[0].message, "reasoning_content", None)
                    if rc and len(rc) > len(content):
                        content = rc
                if resp.usage:
                    self.total_input_tokens += getattr(resp.usage, "prompt_tokens", 0) or 0
                    self.total_output_tokens += getattr(resp.usage, "completion_tokens", 0) or 0

                _finish = getattr(resp.choices[0], "finish_reason", None) or "stop"

                if len(content.strip()) > len(_best):
                    _best = content

                # Truncation check: if finish_reason is "length", the model
                # hit max_tokens and the output is cut mid-sentence — DO NOT
                # return it even if it's long. Reduce context and retry so
                # more output budget is available.
                # Incident: session fcbbc354, 2026-04-15 — GLM 5.1 returned
                # 5K chars ending at "var data = await _servi" (mid-token).
                if _finish == "length":
                    print(
                        f"[engine] Force answer truncated (finish_reason=length, "
                        f"{len(content)} chars, attempt {attempt + 1}/3) — reducing context",
                        flush=True,
                    )
                elif len(content.strip()) > 500:
                    return content
                else:
                    print(f"[engine] Force answer too short ({len(content)} chars, attempt {attempt + 1}/3) — reducing context", flush=True)

            except StalledError as _stall:
                # LLM provider is dead (socket hung / rate-limit wall
                # with no retry-after / degraded model). Don't waste
                # two more attempts against a broken endpoint — return
                # whatever we've accumulated.
                print(
                    f"[engine] Force answer STALLED attempt {attempt + 1}/3: {_stall}",
                    flush=True,
                )
                break
            except Exception as e:
                if "429" in str(e) or "rate" in str(e).lower():
                    wait = 15 * (attempt + 1)
                    print(f"[engine] Force answer rate limited, waiting {wait}s (attempt {attempt + 1}/3)", flush=True)
                    await asyncio.sleep(wait)
                    # Reduce context for retry — less tokens = less likely to rate limit
                    force_messages = _force_answer_reduce_messages(
                        force_messages, keep_tool_pairs=max(3, 8 - (attempt * 3)),
                    )
                    _kwargs["messages"] = force_messages
                    continue
                print(f"[engine] Force answer error: {e}", flush=True)
                break

            # Reduce context for next attempt — keep system + user + last N tool-call PAIRS
            force_messages = _force_answer_reduce_messages(
                force_messages, keep_tool_pairs=max(5, 12 - (attempt * 5)),
            )
            _kwargs["messages"] = force_messages

        return _best

    async def _execute_tools(self, tool_calls: list) -> list[ToolExecution]:
        reads = []
        mutations = []

        for tc in tool_calls:
            fn = tc.function
            try:
                args = json.loads(fn.arguments) if fn.arguments else {}
            except Exception:
                args = {}

            # 2026-06-05 — flag the "submit was called" status so the
            # outer force_answer block knows this round produced real
            # structured output (vs. the model looping on read_file).
            # See `self.submit_tool_called` init for the full why.
            if fn.name and fn.name.startswith("submit_"):
                self.submit_tool_called = True

            if fn.name in READ_ONLY_TOOLS:
                is_read = True
            elif fn.name == "run_command":
                is_read = _is_bash_read_only(args.get("command", ""))
            else:
                is_read = False

            te = ToolExecution(tool_call_id=tc.id, name=fn.name, args=args, is_read_only=is_read)
            (reads if is_read else mutations).append(te)

        results = []

        # Phase 1: ALL reads in parallel
        if reads:
            sem = asyncio.Semaphore(MAX_PARALLEL)

            async def _run(te):
                async with sem:
                    self.total_tool_calls += 1
                    start = time.time()
                    try:
                        tool = self.tool_map.get(te.name)
                        if tool:
                            # F2: carry a same-PR follow-up's read scope into the tool thread (identity otherwise).
                            _bind = __import__("workspace.read_ref", fromlist=["_"]).bind_read_refs
                            raw = await asyncio.get_event_loop().run_in_executor(
                                None, _bind(lambda _t=tool, _a=te.args: _t.invoke(_a))
                            )
                            raw_str = str(raw)
                            # Apply bash exit code semantics
                            if te.name == "run_command" and "exit code" in raw_str.lower():
                                note = _interpret_bash_exit(te.args.get("command", ""), 1, raw_str)
                                if note:
                                    raw_str += f"\n{note}"
                            te.result = _apply_result_budget(raw_str, te.name)
                        else:
                            te.result = f"Unknown tool: {te.name}"
                    except Exception as e:
                        te.result = f"Error: {e}"
                    te.duration = time.time() - start
                    if self.on_tool_call:
                        self.on_tool_call(te)

            await asyncio.gather(*[_run(te) for te in reads])
            results.extend(reads)

        # Phase 2: Mutations sequential
        for te in mutations:
            self.total_tool_calls += 1
            start = time.time()
            try:
                tool = self.tool_map.get(te.name)
                if tool:
                    raw = await asyncio.get_event_loop().run_in_executor(
                        None, lambda _t=tool, _a=te.args: _t.invoke(_a)
                    )
                    te.result = _apply_result_budget(str(raw), te.name)
                else:
                    te.result = f"Unknown tool: {te.name}"
            except Exception as e:
                te.result = f"Error: {e}"
            te.duration = time.time() - start
            if self.on_tool_call:
                self.on_tool_call(te)
            results.append(te)

        return results


# ═══════════════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════════════

async def run_unified_analysis(
    task: str,
    project_id: str,
    project: dict,
    context: str = "",
    tenant_id: str = "",
    cancel_check: Optional[Callable] = None,
    max_rounds: int = 20,
    # `timeout` kept as a no-op kwarg so old call sites don't break. The
    # pipeline never kills an in-flight analysis on a timer; this value is
    # intentionally ignored.
    timeout: Optional[int] = None,
    on_tool_call: Optional[Callable] = None,
    on_text: Optional[Callable] = None,
    expertise: str = "technical",  # "technical" | "business" | "mixed"
    session_id: str = "",
    # Stage selector for model routing. Default "analysis" preserves
    # legacy behavior. Caller passes "planning" for plan-milestone runs
    # so _get_litellm_model returns the planning-tier model from
    # stage_model_config (Qwen3-coder-next per the bake-off, NOT Sonnet).
    task_type: str = "analysis",
    # Per-stage chain-walk retry (2026-05-20): the caller forces a
    # specific (model, provider) so retry N runs on priority-N of the
    # stage's stage_model_config chain instead of always priority-1.
    # None → resolve from task_type as before.
    model_override: Optional[tuple[str, str]] = None,
    # 2026-05-24 (Phase 2 of submit_plan tool soft-enforcement):
    # caller-supplied tools appended to the engine's tools list. Used
    # by `_plan_milestone` to pass the `submit_plan` StructuredTool —
    # when the LLM calls it, the tool writes into a closure-captured
    # dict the caller owns, then run_unified_analysis returns; the
    # caller reads the captured args and reconstructs the JSON plan
    # downstream code expects. Engine unchanged.
    extra_tools: Optional[list] = None,
) -> UnifiedResult:
    start_time = time.time()

    # ── 2026-05-15 fix (cost-attribution leak) ──────────────────────
    # Every LLM call inside this function MUST be billed to a stage.
    # Callers OUGHT to call cost.context.set_context(stage=...) before
    # entering, but `_replan_milestone`, `_auto_heal_planner_run`, and
    # a few other planning paths historically did not. Result: ~$75
    # of qwen3-next-80b spend over 7 days landed with stage='' in the
    # ledger, breaking per-stage attribution in admin dashboards.
    #
    # Self-tag here so every caller is covered. update_context (not
    # set_context) preserves any tenant_id/spec_id the caller already
    # set; we just patch in `stage` if missing.
    try:
        from cost import context as _cost_ctx_self
        _ctx_self_now = _cost_ctx_self.get()
        if not (_ctx_self_now.stage or "").strip():
            _cost_ctx_self.update(stage=task_type, tenant_id=tenant_id or None)
    except Exception:
        # Cost-attribution failure must never break a real LLM call.
        pass

    # V2 enriched tool docstrings (see v2/tools/local_tools.py header).
    from v2.tools.local_tools import build_local_tools

    repos = project.get("repos", {})
    # Token resolution: customer paths MUST have tenant_id. If repos is
    # empty (no clone needed) we still try to resolve so build_local_tools
    # can scaffold tools — but tolerate a non-resolvable token to keep
    # tool construction non-blocking. The clone-time path will raise via
    # _get_remote_url if the token is needed but missing.
    github_token = ""
    if repos:
        try:
            github_token = require_github_token(tenant_id)
        except NoGitHubTokenError as _tok_err:
            # Fail loud with a clear message. Without this, the executor
            # eventually hits "Repository not found" 404 on every private
            # repo and the customer sees a stale-repo-URL false alarm.
            return UnifiedResult(
                ok=False,
                analysis="",
                has_changes=False,
                error=f"GitHub token unavailable for tenant: {_tok_err}",
                rounds=0,
                duration_seconds=time.time() - start_time,
            )
    all_tools = build_local_tools(project_id, repos, github_token, tenant_id)

    # ── 2026-06-16 root-cause fix: analysis/planning are READ-ONLY ──────
    # `run_unified_analysis` serves three task_types (analysis, planning,
    # execution) through ONE engine. Pre-fix the tool filter was
    # `READ_ONLY_TOOLS | MUTATION_TOOLS | {"run_command"}` UNCONDITIONALLY
    # — so the analysis and planning passes were handed write_file / bash /
    # run_command too. That broke a real customer spec (spec_a9153b2,
    # 2026-06-16): the ANALYSIS pass wrote the fix into the shared per-
    # (project,tenant) clone, the subsequent PLANNING pass (get_manager is
    # process-cached → same working tree) then saw the work already done,
    # emitted an empty machine_plan, and the LAYER2 guard blocked it →
    # spec=failed. Worse, the change lived only in the ephemeral workspace,
    # which is hard-reset to origin/main on finalize → the customer's work
    # was silently discarded AND reported as a failure.
    #
    # Mutation belongs to EXECUTION only (CLAUDE.md: "Code changes are
    # allowed only in EXECUTION"). Gate the toolset on task_type so the
    # non-execution passes PHYSICALLY cannot touch the workspace. This is
    # defense-in-depth at the tool layer — independent of prompt wording,
    # which models ignore (the analysis prompt already said "don't edit").
    # run_command is dropped from read-only passes too: pip install /
    # manage.py check / py_compile are execution-phase build steps and were
    # exactly how the analysis pass "validated" its illegitimate write.
    _is_readonly_pass = task_type in ("analysis", "planning")
    if _is_readonly_pass:
        ALLOWED = READ_ONLY_TOOLS
    else:
        ALLOWED = READ_ONLY_TOOLS | MUTATION_TOOLS | {"run_command"}
    tools = [t for t in all_tools if getattr(t, 'name', '') in ALLOWED]
    print(
        f"[unified] tool-gate task={task_type} "
        f"readonly={_is_readonly_pass} tools_allowed={len(tools)}",
        flush=True,
    )

    # 2026-05-24 — caller-supplied extra tools (planner's submit_plan).
    # Appended HERE (before atlas/screenshot/web_fetch) so they're in
    # the engine's normal dispatch path. Names are NOT in ALLOWED;
    # that's intentional — ALLOWED is the gate for local fs/build
    # tools, not for stage-specific output tools.
    if extra_tools:
        tools = list(tools) + list(extra_tools)

    # ── Phase 5 (atlas) — wire cross-project tools into the unified
    # analyzer. Without these, the unified path can only see ITS
    # project's repo via local_tools and refuses tasks that name a
    # different project ("B2B service is in a separate repo, I cannot
    # access it" — exactly the failure observed on 2026-05-04). With
    # atlas_table / atlas_endpoint / atlas_lookup the analyzer can
    # query the persistent cross-project graph populated at index
    # time and see EVERY project's atlas rows in one tool call.
    try:
        workspace_id = (project or {}).get("workspace_id") or ""
        if tenant_id and workspace_id:
            from atlas import build_atlas_tools
            tools = list(tools) + build_atlas_tools(tenant_id, workspace_id)
            print(f"[unified] atlas tools registered "
                  f"(tenant={tenant_id[:16]}, workspace={workspace_id[:18]})", flush=True)
        else:
            print(
                f"[unified] atlas tools NOT registered — "
                f"tenant_id={'set' if tenant_id else 'BLANK'} "
                f"workspace_id={'set' if workspace_id else 'BLANK'}",
                flush=True,
            )
    except Exception as _atlas_err:
        print(
            f"[unified] atlas tools build failed (non-fatal): {_atlas_err}",
            flush=True,
        )

    tools = attachment_context.extend_tools(sibling_tools.extend(tools, tenant_id, project_id, project, task[:2000]), session_id)  # other repos + the user's files, read-only

    # ── Screenshot-into-the-loop tool (2026-05-08 founder pivot) ────
    # Lets the analyzer/planner take screenshots of live URLs +
    # diagnose what's actually rendered. Skipped silently when
    # BROWSER_URL is unset or langchain unavailable.
    try:
        from v2.tools.screenshot_tool import build_screenshot_langchain_tool
        _screenshot_tools = build_screenshot_langchain_tool()
        if _screenshot_tools:
            tools = list(tools) + _screenshot_tools
            print(
                f"[unified] screenshot tool registered "
                f"({_screenshot_tools[0].name})",
                flush=True,
            )
    except Exception as _shot_err:
        print(
            f"[unified] screenshot tool build failed (non-fatal): {_shot_err}",
            flush=True,
        )

    # ── Web-fetch tool (2026-05-18 founder ask) ─────────────────────
    # Lets the analyzer/planner pull readable text + raw HTML from
    # a public URL — e.g. when the customer pastes a reference page
    # and we need its structure/copy/Tailwind classes, not just a
    # screenshot. SSRF-guarded (private IPs blocked) and size-capped
    # in the integration; this is just the langchain wrapper.
    try:
        from v2.tools.web_fetch_tool import build_web_fetch_langchain_tool
        _wf_tools = build_web_fetch_langchain_tool()
        if _wf_tools:
            tools = list(tools) + _wf_tools
            print(
                f"[unified] web_fetch tool registered "
                f"({_wf_tools[0].name})",
                flush=True,
            )
    except Exception as _wf_err:
        print(
            f"[unified] web_fetch tool build failed (non-fatal): {_wf_err}",
            flush=True,
        )

    tool_defs = []
    tool_map = {}
    for t in tools:
        schema = t.args_schema.schema() if hasattr(t, 'args_schema') and t.args_schema else {}
        # 2026-06-10 — INLINE-DEREFERENCE the schema. Pydantic emits
        # nested models as `$ref: "#/$defs/Foo"` + a top-level `$defs`
        # block. We only copy `properties`/`required` below, so the
        # `$defs` block is dropped and the dangling `$ref` reaches the
        # provider. Moonshot/Kimi's strict "flavored json schema"
        # validator then 400s: "properties.machine_plan.$ref: $defs not
        # found" (22 failures in 7 days, every planner call routed to
        # Kimi). Dereferencing inlines the nested models so no $ref
        # survives — accepted by every provider.
        schema = _inline_deref_schema(schema)
        tool_defs.append({
            "type": "function",
            "function": {
                "name": t.name,
                "description": getattr(t, 'description', ''),
                "parameters": {
                    "type": "object",
                    "properties": schema.get("properties", {}),
                    "required": schema.get("required", []),
                },
            },
        })
        tool_map[t.name] = t

    if not tool_defs:
        return UnifiedResult(ok=False, error="No tools available — repo may not be cloned")

    # 2026-06-06 prompt-cache fix — DeepSeek + GLM + Kimi all auto-cache
    # the prefix at 1024-token granularity but the cache breaks the
    # instant a single byte changes. Live test on api.deepseek.com:
    # with `{context}` substituted MID-prompt, 3 consecutive calls
    # cached 0% / 0% / 54%. With `{context}` moved to the END (after
    # all stable global rules), the same 3 calls cached 54% / 54% /
    # 81% — and that's on 2K-token test prompts. Real planner prompts
    # are ~27K tokens; the same fix should put cache hit rate at 80%+
    # → DeepSeek bills cached tokens at ~10% of input price → ~50-70%
    # planning/analysis cost reduction, with zero quality impact
    # (same tokens, same order WITHIN each block, just rearranged
    # blocks so the variable per-milestone bytes come LAST).
    #
    # Order (most stable first → most variable last) so the cache
    # prefix grows as long as possible across sibling milestones:
    #   1. SYSTEM_PROMPT with {context} EMPTIED (purely global rules)
    #   2. _MIGRATION_RULE_BLOCK (global, appended later in this fn)
    #   3. get_analysis_instructions(expertise) (per-spec, stable
    #      across sibling milestones of same spec)
    #   4. stack hints (per-project, stable across sibling milestones)
    #   5. workspace snapshot (per-project, stable across sibling
    #      milestones)
    #   6. {context} (per-milestone — atlas + vibe + prior_analysis;
    #      the only block that varies per milestone)
    # The substitution moves to the END of `system` construction
    # below, after every stable block has been appended.
    # Empty BOTH mid-prompt placeholders so neither leaks as a literal into the
    # cacheable prefix. {context} is re-appended at the END (see below); the
    # per-customer lifecycle memory that the "## Lifecycle Chains" section points
    # at is likewise injected at the END (cache-safe), never here.
    system = SYSTEM_PROMPT.replace("{context}", "").replace("{lifecycle_chains}", "")

    # 2026-06-09 (audit fix #2) — split analyzer vs planner system prompts.
    #
    # Pre-fix: SYSTEM_PROMPT (analyzer prose: "output goes to WhatsApp",
    # `**Changes:** File:` markdown format) was always used, with an
    # 'override' block appended only when task_type="planning". The
    # override + base were contradictory — Sonnet handled it; reasoning
    # models (DeepSeek/Kimi/GLM) followed the base literally, wrote
    # prose, never called submit_plan, milestone failed with empty
    # output (89% zero-output rate on DeepSeek planning).
    #
    # New: when task_type=="planning", REPLACE the analyzer's
    # Communication + Output Structure sections (Sections 6 + 7 of the
    # base SYSTEM_PROMPT) with a dedicated planner-mode block. Sections
    # 1–5 (Investigation Method, Classify Before Fixing, Data-Contract
    # First, Component-Binding, Design Tokens, Fix Principles) still
    # apply — those describe HOW to investigate, which is the same for
    # planning as for analysis. Only the OUTPUT contract differs.
    #
    # Cacheable-prefix behavior preserved: the stable analyzer prefix
    # cache key changes (planner mode has different output section), so
    # planner calls get their own prefix cache, but sibling planning
    # calls share it.
    # 2026-06-10 (re-audit) — output_mode instructions are ANALYZER
    # output formatting (the developer/manager modes mandate the
    # `File:/Current:/Change to:` markdown diff format). Appending them
    # to a PLANNING call re-introduces the same markdown-vs-tool-call
    # contradiction the Sections 6+7 strip removes — verified leak:
    # the strip ran but `Current:`/`Change to:` markers survived via
    # this append. Planner mode defines its own complete output
    # contract below, so skip the output_mode append entirely for
    # planning.
    from v2.output_mode import get_analysis_instructions, resolve_output_mode
    if task_type != "planning":
        _output_mode = resolve_output_mode(expertise)
        system += get_analysis_instructions(_output_mode)

    if task_type == "planning":
        # Strip Sections 6 (Communication) + 7 (Output Structure) from
        # the base SYSTEM_PROMPT — they describe the analyzer's
        # WhatsApp/markdown output and don't apply to planning. The
        # split is at the literal `## 6. Communication` header (stable
        # since 2026-04-22) and re-joins at `## 8. Hard Rules`.
        _sec6 = system.find("\n## 6. Communication")
        _sec8 = system.find("\n## 8. Hard Rules")
        if 0 < _sec6 < _sec8:
            system = system[:_sec6] + system[_sec8:]
        # Append the planner-mode output contract in place of Sections
        # 6 + 7. Kept short — the contract is short. Investigation
        # rules from Sections 1–5 still apply.
        system += (
            "\n\n## Planner Output\n"
            "\n"
            "Call the `submit_plan` tool exactly ONCE when ready. The "
            "captured tool args ARE your answer.\n"
            "\n"
            "Required fields in the call:\n"
            "- `machine_plan.files_to_modify[]` (each: path, line_start "
            "or null, line_end or null, reason, change_intent)\n"
            "- `machine_plan.acceptance_criteria[]` (2-5 checkable "
            "observations)\n"
            "- `machine_plan.risk_level` (LOW|MEDIUM|HIGH|CRITICAL)\n"
            "- `executor_brief` — prose with `━━━ FILE: <path> ━━━` "
            "blocks containing EXACT current + replacement code per "
            "file. The executor LLM reads this verbatim.\n"
            "- `customer_summary` — 3-6 sentences in the customer's "
            "language, plain prose, what they will SEE.\n"
            "\n"
            "Ground the plan in what EXISTS before you write the brief — a plan "
            "that ships the WRONG SHAPE is worse than no plan:\n"
            "- For any endpoint/handler/route/method you add or change, INSPECT a "
            "SIBLING (same controller/service/module) and make `executor_brief` "
            "MATCH it: the return TYPE (a file/attachment download vs a shaped DTO "
            "vs a raw entity/DB row), the AUTHORIZATION guards, and the status "
            "codes. Data a user owns — or protected siblings — MUST keep the same "
            "protection; never plan an unauthenticated endpoint that returns user "
            "data.\n"
            "- Plan the REAL deliverable, not the literal minimum: a 'download' "
            "returns the FILE/artifact; turning a 404 into a 200 that returns the "
            "WRONG thing does NOT satisfy the request. `acceptance_criteria` must "
            "describe that real deliverable and `executor_brief` must build to it.\n"
            "- Resolve any id/param/path from the request the way sibling code "
            "resolves it (is `{id}` the row PK, or a course/enrollment/external "
            "id?) — never GUESS it in the brief.\n"
            "\n"
            "Escape hatches (still call `submit_plan`, just put the "
            "marker as the FIRST LINE of customer_summary):\n"
            "- `NO_CHANGES_NEEDED: <what you checked and found>` — no code edits are required "
            "for this todo (cite every file you read as `path:line-line` in executor_brief). THIS INCLUDES investigation / analysis / "
            "research todos (e.g. 'analyze the current X', 'understand "
            "how Y works', 'review Z'): their deliverable is the "
            "understanding itself, which you put in `customer_summary` — "
            "they produce NO file changes, so you MUST use this marker. "
            "An empty `files_to_modify` WITHOUT this marker is a hard "
            "error (it loops the pipeline), so never leave the file list "
            "empty silently — either list real edits, or declare "
            "NO_CHANGES_NEEDED. Do NOT use this to escape a build: if "
            "discovery marked a component 'missing' or the todo needs a NEW "
            "endpoint/feature, changes ARE required — plan them, never "
            "NO_CHANGES_NEEDED.\n"
            "- `ASK_USER: <single question>` — the request is genuinely "
            "ambiguous AND not answerable from the request itself or the code. "
            "Before you EVER use this: (1) RE-READ the request — if the customer "
            "already gave a URL, path, endpoint, id, example, payload, or error, "
            "USE it; NEVER ask them for information they already provided. "
            "(2) Before deciding a route/endpoint/feature 'doesn't exist', GROUND "
            "in the codebase: search for the related service/controller and the "
            "frontend call site (e.g. a `*CertificateService`, the button's fetch "
            "URL). A missing endpoint the customer pointed you straight at is "
            "something you BUILD from the existing service — not a question. "
            "Asking for what's already in front of you is the worst failure mode.\n"
            "- `BLOCKED: <reason>` — a genuine EXTERNAL blocker (missing "
            "credentials, an out-of-repo dependency, a manual action only a "
            "human can take) or an analysis gap where there is genuinely "
            "NOTHING to build. A missing or NEW endpoint/feature is NOT a "
            "block: if discovery marked a component 'missing', or the request "
            "names a route with no implementation, that is a BUILD target — "
            "plan to CREATE it from the existing sibling service/conventions; "
            "never declare BLOCKED just because a NEW target does not exist "
            "yet. (A failed READ of code that SHOULD already exist is not a "
            "build license either — re-resolve it via atlas_endpoint / "
            "atlas_lookup and read the file before planning; treat a target as "
            "build-me only when it is genuinely absent, not merely unread.)\n"
            "\n"
            "An empty response is never acceptable. The tool call IS "
            "the answer — no prose before or after it. Investigation "
            "rules from Sections 1–5 above still apply; only the "
            "output format differs from the analyzer.\n"
        )

    # Convergence discipline (P1.1/P1.2) — canary/ops-gated (flag
    # `convergence_discipline`, default OFF). When ON, first RESOLVE the base
    # prompt's three anti-convergence signals (Hard Rule 4 + the closing
    # "not here to be fast" line) IN PLACE so the block is not fighting
    # co-present contradictory imperatives (LLMs do not reliably "let the
    # later instruction win"), then append the block. analysis/planning only.
    _conv_block = _convergence_discipline_block(
        task_type, tenant_id, session_id=session_id,
    )
    if _conv_block:
        system = system.replace(
            "4. Do NOT stop investigation early.",
            "4. Do not stop while a MATERIAL question about the change is "
            "unresolved — but once you can name the exact file(s) and the "
            "verified change, stop; further reading is waste.",
        ).replace(
            "You are not here to be fast. You are here to be correct.",
            "You are here to be correct — and correct means stopping the moment "
            "you can name the verified change, not maximizing rounds.",
        )
        system += _conv_block

    # Executor honesty invariants (Phase 3) — flag `executor_honesty`, default
    # OFF, EXECUTION stage only. Appended in the SUFFIX zone alongside the
    # convergence block so it is byte-stable per (flag, task_type) and does not
    # touch the cacheable prefix. Off by default → untouched deploy is a no-op.
    _honesty_block = _executor_honesty_block(task_type, tenant_id)
    if _honesty_block:
        # Reconcile the base prompt's "Do NOT stop investigation early" in place
        # (execution reuses the analyzer SYSTEM_PROMPT) so it does not contradict
        # the honesty "stuck → stop and escalate" invariant — same in-place fix
        # the convergence path applies. Idempotent if already replaced above.
        system = system.replace(
            "4. Do NOT stop investigation early.",
            "4. Do not stop while a MATERIAL question about the change is "
            "unresolved — but if you are genuinely stuck after an honest attempt, "
            "stop and escalate rather than fake success or thrash.",
        )
        system += _honesty_block

    # Plan-completeness (P1.4) — flag `plan_completeness`, default OFF, PLANNING
    # stage only. Suffix-zone alongside the convergence/honesty blocks so it is
    # byte-stable per (flag, task_type) and never touches the cacheable prefix.
    # Additive completeness guidance (no contradiction with Hard Rule 4 to
    # reconcile). Off by default → an untouched deploy is a behavioural no-op.
    _completeness_block = _plan_completeness_block(
        task_type, tenant_id, session_id=session_id,
    )
    if _completeness_block:
        system += _completeness_block

    # Per-milestone context — composed once below and appended at the
    # very end of `system` so it can never cache-poison the stable
    # rules that precede it.
    #
    # 2026-06-27: the cap is env-tunable and defaults to 16000 (was a
    # hard 6000). The per-milestone `context` carries the planner's
    # richest grounding — Atlas indexed symbols, cross-todo CONTRACTS,
    # design tokens, vibe — assembled near its TAIL, so a 6000 clip
    # silently dropped contracts/atlas. Because this block is appended
    # at the END of `system` (see comment above), raising the cap does
    # NOT bust prefix caching. We keep a cap (never unbounded) to bound
    # input cost.
    try:
        _ctx_cap = int(os.getenv("SQ_PLAN_CONTEXT_CHARS", "16000") or "16000")
    except (TypeError, ValueError):
        _ctx_cap = 16000
    _ctx = __import__("v2.followup_pr_reads", fromlist=["_"]).current_block() + attachment_context.pinned_block(session_id) + __import__("v2.orchestration.planner_protected", fromlist=["_"]).project_context(context, _ctx_cap)  # files + protected planner section: own caps, never clipped (2026-11-01, 2026-11-09)

    # Stack hint — tell the model exactly which file extensions are
    # relevant per repo. Founder-observed waste 2026-04-30: analyses
    # against an Angular repo repeatedly searched `file_pattern: "*.tsx"`
    # which can't match anything.
    #
    # IMPORTANT: ensure each repo is cloned BEFORE detecting. Without
    # this, the first deploy (2026-04-30) saw the detector run before
    # the lazy clone in mgr.read_file(), so package.json wasn't on disk
    # yet and every repo resolved to 'unknown' → block silently skipped.
    try:
        from workspace.local_repo import WORKSPACES_ROOT, get_manager
        from workspace.stack_detector import (
            detect_repos_stack,
            format_stack_block,
        )

        # Pre-clone all repos so detection has files to look at.
        # get_manager() is process-cached, so this matches the same
        # instance the tools will use later.
        #
        # 2026-05-14: clone-fail used to be a `print + continue` warning.
        # The executor would then run on an empty workspace, file reads
        # would return 196-byte error stubs, and the LLM would emit
        # NO_CHANGES_NEEDED as escape — chain advances with zero edits
        # on a project that silently fell out of the pipeline. Observed
        # on spec_39371cb66030499d / Studyportal where the GitHub repo
        # had been renamed (404).
        #
        # Now: collect failures and surface them. The unified agent
        # checks `_clone_failures` after this block and refuses to
        # proceed if ALL repos failed (preserves the partial-success
        # case where 1 of 3 sibling repos is broken).
        _mgr = get_manager(project_id, repos, github_token, tenant_id=tenant_id)
        _clone_failures: dict[str, str] = {}
        for _alias in list(repos.keys()):
            try:
                # ── 2026-05-18 (Phase B: B2) ──
                # aensure_repo routes the (lock-held, sync subprocess)
                # work into a worker thread so the event loop stays
                # responsive for heartbeats and concurrent specs while
                # a slow clone is in flight.
                await _mgr.aensure_repo(_alias)
            except Exception as _ec:
                err_msg = f"{type(_ec).__name__}: {str(_ec)[:240]}"
                _clone_failures[_alias] = err_msg
                print(f"[unified] ensure_repo({_alias}) failed: {err_msg}", flush=True)
        # Stash on the engine module-level so downstream code (and the
        # post-execution gate path) can see what's missing. Surfaces in
        # the analysis result as ok=False with a clear error when ALL
        # repos failed.
        if _clone_failures and len(_clone_failures) == len(repos):
            # ALL repos in this project failed to clone. The executor
            # cannot produce real edits — surface as a hard failure so
            # the customer sees the truth (and operator sees the action
            # item: fix the repo URL in project config).
            _aliases_list = ", ".join(_clone_failures.keys())
            _first_err = next(iter(_clone_failures.values()))
            return UnifiedResult(
                ok=False,
                error=(
                    f"All repos for project {project_id} failed to clone: "
                    f"{_aliases_list}. First error: {_first_err}. "
                    f"Likely cause: stale `repos` config (repo renamed, "
                    f"moved, or wrong case in the URL). "
                    f"Operator: check admin panel → project repos."
                ),
                rounds=0, tool_calls=0, duration_seconds=0.0,
            )

        _repos_root = WORKSPACES_ROOT / project_id
        _stacks = detect_repos_stack(_repos_root, repos)
        _stack_block = format_stack_block(_stacks)
        if _stack_block:
            system += "\n\n" + _stack_block
        print(f"[unified] stack hints: {_stacks}", flush=True)

        # ── Schema / migration changes — framework-agnostic rule ──────
        # Injected unconditionally. The previous version was EF-Core
        # specific (regex-detected EF in .csproj and only then injected
        # ~60 lines of dotnet-ef guidance). That left every other ORM
        # — Django, Alembic, Rails, Prisma, Sequelize, Knex, golang-
        # migrate, Flyway, Liquibase, Goose, Diesel, Phinx, … —
        # uncovered, and the executor hand-authored migration files
        # for those too. The new rule is short, principle-based, and
        # spans every framework we'll ever encounter.
        system += _MIGRATION_RULE_BLOCK

        # ── Workspace snapshot (token-waste fix, 2026-05-01) ────────
        # Bake a deterministic repo summary (top-level dirs, package
        # manifest, README excerpt) into the system prompt prefix so
        # all sibling todos for this spec share it via Anthropic's
        # prompt cache. Without this, each of the 7 parallel analyses
        # would issue round-1 discovery tools and re-ingest the same
        # files into 7 different conversation contexts. With this,
        # the snapshot is in the cached prefix → 90% cheaper per
        # sibling after the first call.
        try:
            from workspace import snapshot as _ws_snap
            _snap_text = _ws_snap.build_for_project(
                project_id, repos, stacks=_stacks,
            )
            if _snap_text:
                system += "\n\n" + _snap_text
                print(f"[unified] workspace snapshot: {len(_snap_text)} chars", flush=True)
        except Exception as _se:
            print(f"[unified] snapshot skipped: {_se}", flush=True)
    except Exception as _e:
        print(f"[unified] stack-detect skipped: {_e}", flush=True)

    # 2026-06-06 — APPEND the per-milestone Project Context LAST so the
    # entire stable prefix above (rules + migration block + expertise
    # mode + stack hints + workspace snapshot) caches cleanly across
    # sibling milestones. See the comment block at the top of `system`
    # construction for the prefix-stability rationale.
    # Per-customer MEMORY (2026-07-25): inject validated lifecycle chains — the
    # code-path memory built from THIS tenant's past tasks (memory/lifecycle_graph,
    # written on workspace update + learned on merge) — into the VARIABLE tail so
    # the stable 80%+ prompt-cache prefix is untouched. The SYSTEM_PROMPT's
    # "## Lifecycle Chains" section instructs the agent to read these files FIRST.
    # This closes the write-only gap: the graph was populated but NEVER read.
    # Flag `memory_lifecycle_inject` (default OFF → canary). Best-effort, never raises.
    try:
        from flags import is_on as _mem_is_on  # noqa: PLC0415
        if _mem_is_on("memory_lifecycle_inject", tenant_id=tenant_id or None, default=False):
            _wid = (project or {}).get("workspace_id") or ""
            if tenant_id and _wid and task:
                from memory.lifecycle_graph import query_chain_for_feature  # noqa: PLC0415
                _chains = query_chain_for_feature(tenant_id, _wid, task)
                if _chains:
                    system += "\n\n" + _chains
                    print(f"[unified] lifecycle memory injected: {len(_chains)} chars", flush=True)
    except Exception as _mem_err:  # noqa: BLE001
        print(f"[unified] lifecycle memory skipped: {_mem_err}", flush=True)

    if _ctx:
        system += _ctx

    try:
        import litellm
        litellm.suppress_debug_info = True
    except ImportError:
        return UnifiedResult(ok=False, error="litellm not installed")

    from claude_runner import _get_litellm_model, _glm_kwargs
    # Use the caller's task_type so _plan_milestone gets the planning
    # tier (Qwen3-coder-next per the bake-off) instead of the analysis
    # tier (Sonnet 4.6). Pre-fix this was hardcoded to "analysis", which
    # silently routed every plan-generation run through Sonnet — bypassing
    # the eval-chosen primary in stage_model_config.
    #
    # `model_override` lets the chain-walk retry force a specific model
    # (priority-N of the stage chain) — see the retry loop in
    # `_analyze_todo`. None → resolve priority-1 from task_type.
    if model_override and model_override[0]:
        model, provider = model_override
    else:
        model, provider = _get_litellm_model(task_type)
    print(f"[unified] task={task_type} model={model} provider={provider}", flush=True)

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]

    # ── Stall detection ────────────────────────────────────────────
    # We don't cap the total runtime (user feedback: no hard deadlines
    # on real work) but we DO watch for a lack of progress. Every tool
    # call ticks a monitor; if no tick lands for STALL_SECONDS the
    # underlying call is hung (model rate-limit, socket deadlock, etc.)
    # and we abort so the caller fails loudly instead of letting the
    # session rot in `analyzing` for 6 hours.
    import os as _sg_os

    from agent.stall_guard import StalledError, StallMonitor, run_with_stall_guard
    try:
        _stall_window = float(_sg_os.getenv("ANALYSIS_STALL_SECONDS", "600"))
    except (TypeError, ValueError):
        _stall_window = 600.0

    _monitor = StallMonitor(
        stall_seconds=_stall_window,
        label=f"analysis[{(session_id or project_id)[:8]}]",
    )
    # Wrap caller's on_tool_call so every tool event doubles as a
    # progress tick AND a DB heartbeat. The DB heartbeat (Gap 10.1)
    # is what `db.get_stuck_v2_sessions` reads to flag sessions that
    # haven't made progress — keeps observability honest without
    # needing a separate periodic task.
    _heartbeat_sid = session_id
    _last_heartbeat = [0.0]
    _HEARTBEAT_INTERVAL = 30.0  # seconds — avoid hammering the DB on fast tool bursts

    def _maybe_heartbeat():
        if not _heartbeat_sid:
            return
        _now = time.time()
        if _now - _last_heartbeat[0] < _HEARTBEAT_INTERVAL:
            return
        _last_heartbeat[0] = _now
        try:
            import db as _hb_db
            _hb_db.heartbeat_v2_session(_heartbeat_sid)
        except Exception as _hb_err:
            print(f"[unified] heartbeat failed (non-fatal): {_hb_err}", flush=True)

    if on_tool_call is None:
        def _plain_tick(_te):
            _monitor.tick()
            _maybe_heartbeat()
        _wrapped_cb = _plain_tick
    else:
        _original_cb = on_tool_call
        def _ticking_cb(_te):
            _monitor.tick()
            _maybe_heartbeat()
            try:
                _original_cb(_te)
            except Exception as _cb_err:
                print(f"[unified] on_tool_call error (non-fatal): {_cb_err}", flush=True)
        _wrapped_cb = _ticking_cb

    # Planning needs less agentic exploration than deep analysis — discovery
    # already localizes the change, so the planner's job is to WRITE the diff
    # plan, not re-explore. Cap it separately (env-tunable) so all 7 planning
    # call sites inherit one bound and thrash on a hard/failing todo can't
    # balloon planning to 20 rounds × retries × chain-walk: prod 2026-07 showed
    # 60-100 planning rounds on a SINGLE todo — planning is the top output-token
    # cost (~$12/50-spec window). Nudge (0.45×) + pressure (0.8×) still fire.
    # Aligns with the existing SQ_DIAGNOSIS_MAX_ROUNDS=14 sibling.
    # Per-stage round cap, ops-tunable LIVE via v2/stage_rounds (flag store).
    # Default per stage == the historical constant (planning 14, analysis 20)
    # and still honours the legacy SQ_*_MAX_ROUNDS env — so with no ops flag
    # set this is behaviour-identical. Applied as a min: only ever caps,
    # never widens the caller's max_rounds. The single QueryEngine chokepoint
    # means all planning/analysis call sites inherit one live-tunable bound.
    try:
        from v2 import stage_rounds as _stage_rounds
        _cap = _stage_rounds.get(task_type)
        if _cap is not None:
            max_rounds = min(max_rounds, _cap)
    except Exception:
        # Preserve the historical planning clamp if the resolver is unavailable.
        if task_type == "planning":
            _praw = (os.getenv("SQ_PLANNER_MAX_ROUNDS") or "14").strip()
            max_rounds = min(max_rounds, max(4, int(_praw) if _praw.isdigit() else 14))
    engine = QueryEngine(
        model=model, tool_defs=tool_defs, tool_map=tool_map,
        system=system, max_rounds=max_rounds, max_tool_calls=80,
        cancel_check=cancel_check,
        on_tool_call=_wrapped_cb,
        on_text=on_text,
        extra_kwargs=_glm_kwargs(model, provider, task_type),
        task_type=task_type,
    )
    engine._session_id = session_id  # For checkpoint save/resume

    try:
        # NOTE: no asyncio.wait_for on the total runtime — analyses can
        # legitimately take many minutes. The stall guard only cancels
        # when no progress signal fires for _stall_window seconds, which
        # is a different semantic from "took too long" and matches the
        # feedback_no_pipeline_timeouts rule (users never see a timeout
        # on real work — a stall means the call is genuinely dead).
        final_text = await run_with_stall_guard(
            engine.run(messages),
            _monitor,
            check_interval_seconds=15.0,
        )
    except StalledError as _stall:
        print(f"[unified] {_stall}", flush=True)
        return UnifiedResult(
            ok=False,
            error=f"analysis stalled — no tool progress for {_stall_window:.0f}s "
                  f"(model may be rate-limited or deadlocked)",
            tool_calls=engine.total_tool_calls,
            code_exposure=engine._code_exposure,
            duration_seconds=round(time.time() - start_time, 1),
            model=model,
        )
    finally:
        _cleanup_result_files()

    # Phase 2: If output is too short, synthesize from findings (two-phase or force answer)
    if len((final_text or "").strip()) < 2000 and engine.total_tool_calls > 0:
        _used_two_phase = False

        _original_short = final_text  # Save short text as fallback

        # Try two-phase synthesis first (feature-flagged)
        try:
            from v2.feature_flags import is_enabled as _ff_2phase
            if _ff_2phase("two_phase_analysis"):
                from v2.enhancements import (
                    build_synthesis_prompt,
                    extract_investigation_findings,
                    run_synthesis,
                )
                print(f"[unified] Phase 2: synthesizing from {engine.total_tool_calls} tool calls", flush=True)
                _findings = extract_investigation_findings(messages)
                if _findings and len(_findings) > 100:
                    _user_msg = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
                    _synth_msgs = build_synthesis_prompt(
                        task=_user_msg,
                        findings=_findings,
                        system_prompt=engine.system,
                    )
                    # Stall guard: synthesis is an un-tooled LLM call.
                    # If the provider hangs, the whole session hangs.
                    from agent.stall_guard import (
                        StalledError as _SynthStall,
                    )
                    from agent.stall_guard import (
                        StallMonitor as _SynthMon,
                    )
                    from agent.stall_guard import (
                        run_with_stall_guard as _synth_guard,
                    )
                    _synth_monitor = _SynthMon(
                        stall_seconds=float(os.getenv("SYNTHESIS_STALL_SECONDS", "600") or 600),
                        label=f"synthesis[{session_id[:8] if session_id else 'anon'}]",
                    )
                    _synth_monitor.tick()
                    try:
                        _synth_result = await _synth_guard(
                            run_synthesis(
                                messages=_synth_msgs,
                                model=engine.model,
                                extra_kwargs=engine.extra_kwargs,
                            ),
                            _synth_monitor,
                            check_interval_seconds=15.0,
                        )
                    except _SynthStall as _ss:
                        print(f"[unified] {_ss}", flush=True)
                        _synth_result = ""
                    if _synth_result and len(_synth_result.strip()) > len((final_text or "").strip()):
                        final_text = _synth_result
                        print(f"[unified] Phase 2 synthesis produced {len(final_text)} chars", flush=True)
                        _used_two_phase = True
                    else:
                        print(f"[unified] Phase 2 synthesis too short ({len((_synth_result or '').strip())} chars), keeping original", flush=True)
        except Exception as _2p_err:
            print(f"[unified] Two-phase synthesis failed: {_2p_err}", flush=True)

        # Fallback: force answer. `_force_answer` now wraps each of
        # its 3 attempts in a stall guard (see the method body) so a
        # dead provider socket triggers a clean break rather than a
        # forever-hang in this branch.
        # 2026-06-05 — same skip rule as the inner block: a submit_*
        # tool call IS the answer; don't burn another LLM call on
        # force_answer when the structured output already landed.
        if engine.submit_tool_called:
            print(
                f"[unified] submit_* tool was called — skipping force_answer "
                f"({engine.total_tool_calls} tools, {len((final_text or '').strip())} chars text)",
                flush=True,
            )
        elif len((final_text or "").strip()) < 2000:
            print(f"[unified] No output after {engine.total_tool_calls} tools — running force answer", flush=True)
            try:
                final_text = await engine._force_answer(messages)
                if final_text:
                    print(f"[unified] Force answer produced {len(final_text)} chars", flush=True)
            except Exception as _fa_err:
                print(f"[unified] Force answer failed: {_fa_err}", flush=True)

    duration = time.time() - start_time
    __import__("v2.prompt_capture", fromlist=["_"]).capture_agentic(task_type=task_type, system=engine.system, task=task, final_text=final_text, messages=messages, model=engine.model, session_id=session_id, tenant_id=tenant_id)  # prompt-capture (planner)

    if not final_text:
        _log_unified_decision(
            task_type=task_type, model=engine.model,
            ok=False, error="no_output",
            in_tok=engine.total_input_tokens,
            out_tok=engine.total_output_tokens,
            rounds=engine.total_rounds, latency_ms=int(duration * 1000),
            session_id=session_id, tenant_id=tenant_id,
        )
        return UnifiedResult(
            ok=False, error="Analysis produced no output",
            rounds=engine.total_rounds, tool_calls=engine.total_tool_calls,
            code_exposure=engine._code_exposure,
            duration_seconds=round(duration, 1),
        )

    # ── GATE 1: Analysis output validation ──
    # PR-3: validate_analysis now delegates the semantic check to
    # v2.brain.classify() (task_type="validation"). Length/empty
    # checks stay deterministic. session_id flows through so every
    # gate decision is audit-logged to llm_decisions.
    #
    # 2026-06-10 ROOT-CAUSE FIX (live failure spec_69fdd9a9 ms_2eef52ea):
    # When the model called a submit_* tool (submit_plan / submit_analysis),
    # the REAL output is the captured tool args — `final_text` is just the
    # tool's 2-char "OK" acknowledgement. Running validate_analysis on that
    # 2-char string trips "analysis too short (2 chars, min 200)" and
    # BLOCKS a perfectly good captured plan (brief_chars=25173, 2 files).
    # The engine already skips force_answer on this exact flag a few lines
    # up ("submit_* tool was called ... captured args ARE the answer") —
    # the gate must skip too. When submit_* fired, the structured-output
    # contract IS the validation; the downstream capture-reconstruct path
    # (spec_pipeline) re-validates the real plan.
    if getattr(engine, "submit_tool_called", False):
        print(
            "[unified] submit_* tool was called — skipping GATE 1 "
            "(captured tool args ARE the answer, not the free-text field)",
            flush=True,
        )
    else:
        from v2.agents.analysis_sanitize_guard import preserve_over_stripped_analysis, validate_analysis
        final_text = preserve_over_stripped_analysis(final_text)
        _gate_pass, _gate_reason = validate_analysis(
            final_text, session_id=session_id,
        )
        if not _gate_pass:
            print(f"[unified] GATE BLOCKED: {_gate_reason}", flush=True)
            _log_unified_decision(
                task_type=task_type, model=engine.model,
                ok=False, error=f"gate_blocked: {_gate_reason}",
                in_tok=engine.total_input_tokens,
                out_tok=engine.total_output_tokens,
                rounds=engine.total_rounds, latency_ms=int(duration * 1000),
                session_id=session_id, tenant_id=tenant_id,
            )
            return UnifiedResult(
                ok=False, error=f"Analysis blocked: {_gate_reason}",
                analysis=final_text,  # preserve for debugging even on gate failure
                rounds=engine.total_rounds, tool_calls=engine.total_tool_calls,
                code_exposure=engine._code_exposure,
                duration_seconds=round(duration, 1),
            )

    _has_changes = "no changes needed" not in final_text.lower()

    print(
        f"[unified] GATE PASSED — {engine.total_tool_calls} tools, {len(final_text)} chars, "
        f"{duration:.1f}s, {engine.collapse_count} collapses, {engine.compaction_count} compactions, "
        f"tokens: {engine.total_input_tokens}in/{engine.total_output_tokens}out",
        flush=True,
    )

    # TODO:CONSIDERATION — If Gemini analysis produces bad diffs that Sonnet execution
    # can't apply correctly, add an explicit Sonnet verification step here:
    # 1. Extract the proposed diffs from final_text
    # 2. Send to Sonnet: "Read these files and verify the diffs are syntactically correct"
    # 3. If Sonnet rejects → re-run the diff portion on Sonnet only
    # Flag: set ANALYSIS_VERIFY_DIFFS=1 in .env to enable this step
    _verify_diffs = os.environ.get("ANALYSIS_VERIFY_DIFFS", "0") == "1"
    if _verify_diffs and _has_changes and "gemini" in model.lower():
        print("[unified] ANALYSIS_VERIFY_DIFFS is ON — Sonnet verification would run here", flush=True)
        # Future: implement Sonnet verification pass

    # Compute the per-analysis aggregate cost for UnifiedResult. The
    # underlying per-call rows are persisted automatically by
    # cost/litellm_hook.py into the `costs` table (one row per
    # litellm.completion). We no longer write a duplicate aggregate
    # row to `token_usage` — the admin Costs panel + ROI dashboard
    # both query `costs` directly (Phase A of the schema cleanup,
    # 2026-05-01). compute_cost_usd is still used here so callers
    # of run_unified_analysis get the analysis-total $ in the result.
    _in_tok = engine.total_input_tokens
    _out_tok = engine.total_output_tokens
    _cost = 0.0
    try:
        from db import compute_cost_usd
        _cache_create = engine.cache_creation_tokens
        _cache_read = engine.cache_read_tokens
        # Bedrock returns prompt_tokens INCLUDING cache hits, so the
        # non-cached portion is what we charge at full rate. Subtract
        # cache splits to avoid double-counting.
        _non_cached_in = max(0, _in_tok - _cache_create - _cache_read)
        _cost = compute_cost_usd(
            engine.model, _non_cached_in, _out_tok,
            cache_read_tokens=_cache_read,
            cache_creation_tokens=_cache_create,
        )
        if _cache_read or _cache_create:
            # Audit so we can see prompt-cache hit rate per session.
            print(
                f"[unified] cache: read={_cache_read} create={_cache_create} "
                f"non_cached_in={_non_cached_in}",
                flush=True,
            )
    except Exception as _cost_err:
        print(f"[unified] cost compute failed: {_cost_err}", flush=True)
        _cost = 0.0

    # ── 2026-06-11 observability: log the agentic reasoning call to
    # llm_decisions so the ANALYSIS and PLANNING stages are queryable by
    # task_type (model, tokens, ok, latency). Before this, the engine's
    # per-round reasoning calls wrote only cost rows (→ `costs` table) +
    # pipeline_log — NOT llm_decisions — so `task_type='planning'` had
    # ZERO rows and analysis reasoning was indistinguishable from the
    # quick_llm helper rows. One summary row per run (not per round) to
    # keep the write cheap. Best-effort — never breaks the call.
    _log_unified_decision(
        task_type=task_type, model=engine.model,
        ok=True, error="",
        in_tok=_in_tok, out_tok=_out_tok,
        rounds=engine.total_rounds, latency_ms=int(duration * 1000),
        session_id=session_id, tenant_id=tenant_id,
    )
    return UnifiedResult(
        ok=True, analysis=final_text, has_changes=_has_changes,
        rounds=engine.total_rounds, tool_calls=engine.total_tool_calls,
        code_exposure=engine._code_exposure,
        duration_seconds=round(duration, 1),
        compactions=engine.compaction_count, collapses=engine.collapse_count,
        input_tokens=_in_tok, output_tokens=_out_tok, cost_usd=round(_cost, 4),
        model=engine.model,
    )
