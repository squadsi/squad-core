"""
v2/brain_config.py — All tunables for the brain/classify layer.

Everything that was a hardcoded magic number in the PR-1..PR-6
migration now lives here as an env-var-backed constant so operators
can tune the behavior WITHOUT a code change.

Naming convention: SQ_BRAIN_* for brain/routing, SQ_GATE_* for
gate validators. Defaults are documented alongside the reasoning
so you don't have to re-derive them from git blame.
"""
from __future__ import annotations

import os


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "")
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


# ═══════════════════════════════════════════════════════════════════
# LLM call mechanics — token budget, retries
# ═══════════════════════════════════════════════════════════════════
#
# All brain calls run through AWS Bedrock. There is no Moonshot /
# OpenAI / Ollama / Anthropic-direct codepath; if you find one,
# delete it (see memory: feedback_bedrock_only).
#
# NO REQUEST TIMEOUT. Founder rule (see memory:
# feedback_no_pipeline_timeouts) — users must never see
# "Execution timed out". Heartbeats already keep the customer
# informed while a slow Bedrock model thinks. The previous
# 45s/120s caps killed slow-but-correct spec_generation calls
# and surfaced as identical "please try again" failures (2026-05-05
# customer incident: three Bedrock models in a row hit the cap).
# Do NOT reintroduce a request_timeout / per-provider timeout.

# litellm native retry count. We keep this at 0 because the
# classify() / decide() flow already has its own escalation-tier
# retry logic and we don't want litellm's silent exponential-backoff
# loop on top of that (which was what burned 244s on the very
# first live probe). Do NOT raise this without thinking carefully
# about interaction with our own retry.
BRAIN_NUM_RETRIES = 0

# Max output tokens per classify call. Classifiers return a tight
# JSON object with ~5-10 fields — 400 tokens is ample. Raise only
# if a specific classifier needs more structured output fields.
BRAIN_MAX_TOKENS = 400


# ═══════════════════════════════════════════════════════════════════
# Confidence thresholds — when to trust, when to escalate, when to
# fall back
# ═══════════════════════════════════════════════════════════════════

# brain.decide() escalates to the "escalation" task_type (GLM-5-Turbo)
# whenever the primary's response confidence is below this floor
# OR the primary call outright failed. 0.6 is lenient — a two-candidate
# answer (~0.65 confidence) passes without escalating because both
# candidates are already propagated to the orchestrator.
BRAIN_ESCALATION_THRESHOLD = 0.6

# Minimum confidence at which _handle_new_message will stash a brain
# hint on the session. Below this we ignore the hint and let the
# legacy classifier run. 0.5 is the 50/50 point — below it, trusting
# the hint is pure gamble.
BRAIN_HINT_ACCEPT_FLOOR = 0.5

# Confidence floor for gates.pick_execution_repo. Below this the
# caller falls back to executing on ALL repos (clone too much, not
# the wrong one). 0.6 = slightly above 50/50, reflects that the
# penalty for a wrong pick is "clone + execute on wrong repo =
# wasted 30-60s" while the penalty for fallback is "clone a few
# extra repos = +10s".
GATE_PICK_REPO_FLOOR = 0.6

# Confidence floor for gates.analysis_has_changes_for_project. Below
# this we ASSUME the project needs changes (fail open). Asymmetric
# cost: false-skip wastes the whole user request; false-execute
# wastes ~30s on a no-op run.
GATE_NO_CHANGES_FLOOR = 0.6

# Confidence floor for gates.order_projects_for_execution. Below
# this we fall back to input order and an empty backend set (so the
# backend-failure fail-stop logic is skipped). Better to execute
# in the wrong order than silently drop projects.
GATE_CROSS_PROJECT_FLOOR = 0.6


# ═══════════════════════════════════════════════════════════════════
# Prompt-building limits — token budget shaping
# ═══════════════════════════════════════════════════════════════════

# Truncate analysis text before sending to GATE 1. 8000 chars
# = ~2000 tokens which is ample for the "is this real analysis?"
# classification; raising it costs money without adding accuracy.
GATE_ANALYSIS_MAX_TEXT = 8000

# Truncate the message text brain.decide() sees. Decisions should
# care about the intent not the full wall of text.
BRAIN_MESSAGE_MAX_CHARS = 1500

# How many projects the brain prompt lists. Workspaces with more
# than ~15 projects hit token-cost issues on every brain call;
# trimming is a cost-control knob.
BRAIN_PROJECTS_LIST_MAX = 15

# How many prior history entries (the last N messages) to include
# in the brain prompt. 8 is enough for a follow-up detection
# without ballooning input tokens.
BRAIN_HISTORY_MAX_MESSAGES = 8

# Per-history-entry character cap. Together with MAX_MESSAGES this
# bounds the history block to ~1600 chars worst case.
BRAIN_HISTORY_ENTRY_CHARS = 200


# ═══════════════════════════════════════════════════════════════════
# History lookup — how far back to search for follow-up context
# ═══════════════════════════════════════════════════════════════════

# When a new message arrives with no active session, we look at the
# phone's most recent CLOSED session within this window. Messages
# outside the window are considered "not a follow-up" and classified
# as a fresh task.
BRAIN_HISTORY_WINDOW_MINUTES = _env_int("SQ_BRAIN_HISTORY_WINDOW_MINUTES", 60)


# ═══════════════════════════════════════════════════════════════════
# Audit log truncation — bounds on llm_decisions row size
# ═══════════════════════════════════════════════════════════════════

# Max length of prompt_preview stored in llm_decisions. 4000 chars
# is enough to reconstruct a decision's context during a cost audit.
BRAIN_LOG_PROMPT_MAX = _env_int("SQ_BRAIN_LOG_PROMPT_MAX", 4000)

# Max length of response_raw stored in llm_decisions.
BRAIN_LOG_RESPONSE_MAX = _env_int("SQ_BRAIN_LOG_RESPONSE_MAX", 8000)


__all__ = [
    "BRAIN_NUM_RETRIES",
    "BRAIN_MAX_TOKENS",
    "BRAIN_ESCALATION_THRESHOLD",
    "BRAIN_HINT_ACCEPT_FLOOR",
    "GATE_PICK_REPO_FLOOR",
    "GATE_NO_CHANGES_FLOOR",
    "GATE_CROSS_PROJECT_FLOOR",
    "GATE_ANALYSIS_MAX_TEXT",
    "BRAIN_MESSAGE_MAX_CHARS",
    "BRAIN_PROJECTS_LIST_MAX",
    "BRAIN_HISTORY_MAX_MESSAGES",
    "BRAIN_HISTORY_ENTRY_CHARS",
    "BRAIN_HISTORY_WINDOW_MINUTES",
    "BRAIN_LOG_PROMPT_MAX",
    "BRAIN_LOG_RESPONSE_MAX",
]
