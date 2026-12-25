"""
v2/orchestration/spec_orchestrator.py — spec-first message orchestrator.

Phase A of the spec-first cutover (see MEMORY project_spec_architecture).
Replaces V1 (session_orchestrator.py) and V2 (session_orchestrator_v2.py)
as the DEFAULT entry point for new user messages. The legacy dispatchers
remain in the codebase and can be re-enabled by setting
LEGACY_ORCHESTRATORS=true in EB env — they still handle child sessions
spawned by the spec's execution stage.

What this orchestrator owns:
  - Top-level /message dispatch for NEW user requests
  - Spec generation via v2/agents/spec_generator.py
  - Approval UX — per-todo [Approve] [Revise] buttons + global
    [Approve All] [Cancel]
  - Bridge from spec → feature/user_stories/sprint entities + v2_sprint
    row, so the existing _execute_sprint loop in V2 can run the work
  - Revise-one-todo: re-runs spec generator scoped to that todo's
    feedback, leaves all other todos' state alone
  - Cancel: closes spec + session

What this orchestrator does NOT own (Phase B+):
  - Spec-based recovery on restart (today: orphan specs stay visible
    in admin but no auto-resume)
  - Per-milestone granular approve (approve todo 3 but skip its
    milestone in project X)
  - Historical v1/v2 session migration

Session state machine while in spec flow:
    intake
      → spec_generating  (LLM call in flight)
      → spec_pending_approval  (rendered approval to user)
      → executing  (bridged to sprint executor)
      → completed | failed | partial_success | cancelled

Spec state mirrors session state through v2.spec.update_spec() calls.
The spec is the DURABLE state (survives restart); the session row is
the conversation handle.
"""
from __future__ import annotations

import asyncio
import contextlib
import json as _j
import os
import time
from typing import Any, Optional

import db as _db
from identity.no_projects import for_session as _no_projects  # Phase 7 / 23
from observability.log_privacy import text_meta, text_tag
from observability.logging import get_logger as _get_logger
from security import superadmin_deploy as _sa_deploy
from v2 import memory_wiring as _mw  # Phase 8 memory hooks
from v2 import plan_handoff as _plan_handoff  # request-only ✅ → an approver starts the plan
from v2 import request_anchor as _request_anchor
from v2 import request_contradiction as _rcx  # fix #5c: «extend» + «brand new» -> ONE question first
from v2 import request_scope as _rscope
from v2 import request_status as _request_status
from v2 import route_target as _rt  # routefix: route-ask-unregistered (owner 2026-11-10)
from v2 import session_isolation as _iso
from v2.contracts.persist_ids import analysis_extras as _analysis_extras
from v2.contracts.persist_ids import analysis_with_extras as _analysis_with_extras

from . import approve_direct as _ad  # 2026-10-21 approve click = confirmation
from . import discovery_outage as _dout
from . import manual_steps as _manual  # 2026-10-21 non-code steps never execute
from . import planner_park as _pp
from . import session_manager
from . import session_ux as _sux  # 2026-10-20 dup-session / approve-ack hooks
from .action_dispatch import current_button_action, current_target_session_id

_log = _get_logger("squadcode.spec_orchestrator")

# ─────────────────────────────────────────────────────────────────────
# scope_class → behavior bridge (2026-07-09)
# ─────────────────────────────────────────────────────────────────────
# brain's entity-scope axis (bug / task / feature / …) is persisted on
# session.data at task-creation (see `_handle_new_message`). The strong
# BUG-localization bias in discovery + spec_gen only fires when scope is
# "bug" AND confidence clears this floor — a CONSERVATIVE gate so a
# low-confidence guess never forces single-project (which could
# under-scope a genuine cross-project bug). Env-tunable.
_SCOPE_BUG_BIAS_CONF_FLOOR = 0.6


# Confidence stamped on a scope that was forced to "bug" by a CONCRETE
# failure signal (a reproducible symptom in the message). Sits at/above
# _SCOPE_BUG_BIAS_CONF_FLOOR so the bug-bias + diagnosis gates open — a
# gift-wrapped reproduction is a STRONGER bug classification than any
# keyword. Kept as a named constant (not a magic 0.75) so it's obvious
# this is a deliberate floor-clearing value, not a tuned guess.
_SCOPE_SIGNAL_BUG_CONF = 0.8


def _detect_failure_signal(text: str) -> tuple[bool, dict]:
    """Deterministic failure-signal detector on a customer message.

    Reuses the diagnosis module's pure-regex `extract_signal_deterministic`
    (endpoint / method+path / quoted error / status / expected-vs-actual /
    pasted payload) and the reproduce-verify gate's OWN `signal_is_verifiable`
    predicate, so "is this a reproducible bug report?" is decided by the
    SAME rule the probe uses downstream — no drift between "we said it's
    verifiable" and "the gate can build a probe".

    A concrete symptom = an INPUT anchor (endpoint / payload / expected+
    actual) AND an observable FAILURE (error string / http status / stated
    actual). That is a STRONGER bug signal than any keyword: the customer
    pasted a reproduction. Returns `(is_bug_signal, signal_dict)`; on no
    concrete signal → `(False, {})` and today's behaviour is untouched.

    Pure + deterministic (no LLM, no network). Never raises."""
    try:
        from v2.agents.diagnosis.signal import extract_signal_deterministic
        from v2.reproduce_verify import signal_is_verifiable

        sig = extract_signal_deterministic(text or "")
        sig_dict = sig.to_dict()
        # `signal_is_verifiable` = the exact gate the reproduce-verify probe
        # applies: input anchor AND observable failure. If it's verifiable,
        # it's a reproducible bug report by construction.
        return bool(signal_is_verifiable(sig_dict)), sig_dict
    except Exception as _sig_err:  # noqa: BLE001
        _log.warning(
            "scope_class.signal_detect_failed",
            error=f"{type(_sig_err).__name__}: {str(_sig_err)[:160]}",
        )
        return False, {}


def _classify_and_persist_scope(sid: str, text: str, session: dict) -> None:
    """Compute the entity scope (bug / task / feature / …) for a fresh
    task and persist it on session.data, mutating `session` in place.

    Reconnects brain's `scope_class` axis to pipeline behavior: the label
    was computed but never branched the pipeline. brain.decide() isn't
    wired into this path, so scope is derived deterministically from the
    message via the always-available heuristic (same enum brain uses).

    SIGNAL OVERRIDE (2026-07-10): a keyword heuristic is fragile — a
    perfect bug report (`POST /v1/coupon/MC26` + pasted `"No Details"`
    response + payload) classified as "unknown" (no bug word) or even
    "feature" (the word "create"/"add" wins), so the whole diagnosis +
    reproduce-verify chain was skipped for a gift-wrapped reproduction
    (coupon incident spec_e6ced29d). When the message carries a CONCRETE,
    reproducible failure signal (see `_detect_failure_signal`), we FORCE
    scope="bug" at a floor-clearing confidence REGARDLESS of the keyword
    result, and persist `discovery_failure_signal` right here at message
    arrival so it survives resends/continuations and feeds the
    reproduce-verify gate a real probe (not `probe_none`). This ADDS a
    stronger trigger; it never loosens the conservative bug-bias.

    Persisted under `discovery_`-prefixed keys so it rides the existing
    `discovery_*` session→spec_gen channel with zero call-site changes,
    AND is readable from the session dict in `_run_discovery_phase`.
    Best-effort: any failure leaves scope unset → the pipeline behaves
    exactly as before (no bias).
    """
    try:
        from v2.orchestration.message_classifier import (
            infer_scope_class_heuristic,
        )
        scope_class = infer_scope_class_heuristic(text) or "unknown"
        # A deterministic keyword hit is a real signal → modest
        # confidence; "unknown" (no keyword fired) → 0.0 so the
        # downstream bug-bias gate never trips on a non-signal.
        scope_conf = 0.0 if scope_class == "unknown" else 0.75
        scope_source = "heuristic"

        # ── Signal override (stronger than the keyword) ─────────────────
        # A concrete reproducible symptom IS the bug classification. Detect
        # it deterministically and, when present, force scope="bug" above
        # the floor + persist the failure signal now (so the gate can build
        # a probe even if the keyword heuristic said "unknown"/"feature").
        _is_bug_signal, _sig_dict = _detect_failure_signal(text)
        if scope_class != "bug" and not _is_bug_signal and _mw.symptom_forces_bug(text):  # «لا يعرض»…
            scope_class, scope_conf, scope_source = "bug", _SCOPE_SIGNAL_BUG_CONF, "symptom"
        _scope_data = {
            "discovery_scope_class": scope_class,
            "discovery_scope_confidence": scope_conf,
            "discovery_scope_source": scope_source,
        }
        if _is_bug_signal:
            scope_class = "bug"
            scope_conf = _SCOPE_SIGNAL_BUG_CONF
            scope_source = "signal"
            _scope_data.update({
                "discovery_scope_class": scope_class,
                "discovery_scope_confidence": scope_conf,
                "discovery_scope_source": scope_source,
                # The symptom anchor the reproduce-verify gate needs. Persist
                # it at arrival so it's not lost if diagnosis is skipped or
                # the task continues on a path that doesn't re-extract.
                "discovery_failure_signal": _sig_dict,
            })

        session_manager.update(sid, data=_scope_data)
        session["data"] = {**(session.get("data") or {}), **_scope_data}
        _log.info(
            "scope_class.classified",
            sid=sid[:12],
            scope_class=scope_class,
            confidence=scope_conf,
            source=scope_source,
        )
    except Exception as _sc_err:  # noqa: BLE001
        _log.warning(
            "scope_class.classify_failed",
            sid=sid[:12],
            error=f"{type(_sc_err).__name__}: {str(_sc_err)[:160]}",
        )


def _effective_bug_scope(session: dict | None) -> str:
    """Return "bug" ONLY when session.data carries scope_class=="bug"
    with confidence at/above the floor; otherwise "" (no bias).

    Reads the values persisted by `_handle_new_message`
    (`discovery_scope_class` / `discovery_scope_confidence`). Never
    raises — a bad/absent value degrades to "" (today's behavior, no
    constraint). Keeping the gate in one place means discovery and
    spec_gen apply the SAME bias under the SAME condition.
    """
    try:
        data = (session or {}).get("data") or {}
        if isinstance(data, str):
            data = _j.loads(data)
        sc = str((data or {}).get("discovery_scope_class") or "").strip().lower()
        if sc != "bug":
            return ""
        conf = float((data or {}).get("discovery_scope_confidence") or 0.0)
        if conf < _SCOPE_BUG_BIAS_CONF_FLOOR:
            return ""
        return "bug"
    except Exception as _ebs_err:  # noqa: BLE001
        _log.warning(
            "scope_class.effective_read_failed",
            error=f"{type(_ebs_err).__name__}: {str(_ebs_err)[:120]}",
        )
        return ""


def _capture_live_baseline(session: dict, sid: str, proj_list: list) -> None:
    """P3 (live-verify): probe the LIVE symptom URL NOW — pre-fix — and persist
    the observation as `discovery_live_baseline`, so a later post-deploy check
    can tell whether the deployed behaviour ACTUALLY changed (the SCORM class:
    "merged + tests green" ≠ "the URL stopped returning the SPA shell").

    SHADOW/measure only — this captures a baseline, it does NOT gate anything.
    (default off ⇒ no-op). Probes only the workspace's
    OWN registered domains via the SSRF-guarded live_probe. Best-effort: any
    failure, no signal, or no UNAMBIGUOUS target ⇒ silent no-op (today's
    behaviour). Runs on a worker thread (see the caller) — the probe blocks."""
    try:
        from v2.live_verify import capture_baseline, live_verify_enabled
        if not live_verify_enabled():
            return
        data = (session.get("data") or {}) if isinstance(session, dict) else {}
        signal = data.get("discovery_failure_signal") or {}
        if not signal:
            return
        domains = [u for p in (proj_list or [])
                   for u in ((p or {}).get("domain_urls") or []) if u]
        if not domains:
            return
        obs = capture_baseline(signal=signal, allowed_domains=domains)
        if obs is None:
            return
        _base = {"discovery_live_baseline": obs.as_dict()}
        session_manager.update(sid, data=_base)
        session["data"] = {**(session.get("data") or {}), **_base}
        _log.info("live_verify.baseline_captured", sid=sid[:12], url=obs.url,
                  ok=obs.ok, cls=obs.classification, status=obs.status)
    except Exception as _blb_err:  # noqa: BLE001
        _log.warning("live_verify.baseline_capture_failed", sid=sid[:12],
                     error=f"{type(_blb_err).__name__}: {str(_blb_err)[:160]}")


# ─────────────────────────────────────────────────────────────────────
# Per-button action_ids the spec flow introduces
# ─────────────────────────────────────────────────────────────────────
# Reuses: approve_analysis (= approve all todos), cancel_task, revise_analysis
# Adds:   approve_todo  — button's `value` is "<spec_id>:<todo_id>"
#         revise_todo   — same value shape
# action_dispatch.py is extended to recognise approve_todo / revise_todo
# as button actions. They don't map to ApprovalResult the same way as
# the existing three — their semantics are per-todo, handled by the
# spec orchestrator directly.
APPROVE_TODO_ACTION = "approve_todo"
REVISE_TODO_ACTION = "revise_todo"


# ─────────────────────────────────────────────────────────────────────
# Parked approval gates — the user is being asked for input and the
# pipeline is otherwise idle. A fresh-task message arriving on one of
# these states must NOT be silently consumed as approval input — it
# triggers the "Continue or Cancel?" prompt instead. Recovery sweep
# uses the same set to decide which long-idle sessions deserve the
# 6h reminder prompt.
# ─────────────────────────────────────────────────────────────────────
PARKED_GATE_STATES: frozenset[str] = frozenset({
    "spec_pending_approval",
    "spec_pending_confirmation",
    "spec_todos_pending_approval",
    "spec_todos_pending_confirmation",
    "spec_plans_pending_approval",
    "spec_plans_pending_confirmation",
    "spec_awaiting_preview_approval",
})


# ─────────────────────────────────────────────────────────────────────
# All states a spec-flow session can be in (any of these → routed to
# this orchestrator, not legacy V1). Superset of PARKED_GATE_STATES.
# Single source of truth for `_is_spec_session` — replaces the inline
# 4-state list that was missing the analyses/plans gate states (only
# worked because `data.spec_id` was checked first).
# ─────────────────────────────────────────────────────────────────────
SPEC_FLOW_STATES: frozenset[str] = frozenset({
    "spec_generating",
    _pp.SPEC_AWAITING_PLANNER_ANSWER,
    # /feature collaborative-design state. In SPEC_FLOW_STATES so refine
    # replies route to _route_session, but DELIBERATELY NOT in _WORK_STATES
    # (it's interactive — replies must be processed, not "busy"-rejected).
    "feature_designing", "project_kickoff", "project_review",  # + Projects kickoff / review
    "spec_pending_approval",
    "spec_pending_confirmation",
    "spec_todos_pending_approval",
    "spec_todos_pending_confirmation",
    "spec_plans_pending_approval",
    "spec_plans_pending_confirmation",
    "spec_awaiting_preview_approval",
    "waiting_for_continue_or_new",
})

# Active-session DB lookup deadline. Stage 1's V2_DISPATCH_TIMEOUT (50s)
# caps the whole handler; this is the inner cap for the single SELECT.
_ACTIVE_LOOKUP_TIMEOUT_S = float(os.getenv("ACTIVE_LOOKUP_TIMEOUT_S", "5"))

# Heartbeat schedule for spec generation. Sonnet 4.5 on a long Arabic
# UI-rebuild prompt was clocked at 30s (prod, 2026-04-26). Without
# heartbeats the user sees the Stage 2 ack and 30s of silence. The
# beats fire from `_progress_heartbeat` while generate_spec runs in a
# worker thread (via asyncio.to_thread) so the event loop is free.
# Each tuple is (absolute_seconds, i18n_key). After the last entry,
# the heartbeat continues firing `progress_still_working` every
# `_PROGRESS_KEEPALIVE_SECONDS` so the user is never silent for >30s
# regardless of how long the LLM takes. Beats stop firing as soon as
# the work returns and the heartbeat task is cancelled.
# Bug #98: pre-fix beats stopped at 40s. Sonnet 4.6 cold-start on a
# complex spec runs 60-90s; from 40s to the first 30s keepalive at 70s
# the user saw nothing. Extended the explicit sequence so the user
# always gets a clear status pulse even on slow LLM days.
_PROGRESS_HEARTBEATS: tuple[tuple[float, str], ...] = (
    (10.0, "progress_reading_code"),
    (25.0, "progress_drafting_plan"),
    (40.0, "progress_almost_ready"),
)   # then v2/progress_keepalive: 30/60/120/180 s backoff with stage + elapsed (2026-12-22)
_PROGRESS_KEEPALIVE_SECONDS = float(os.getenv("PROGRESS_KEEPALIVE_S", "30"))


def _classify_spec_gen_error(err_text: str) -> str:
    """Map a raw spec_gen error string to a localization key.

    The spec_orchestrator's failure path used to ship a single generic
    "Could not generate the spec, please try again" to the customer
    regardless of WHY the call failed. That left customers retrying the
    same prompt against the same wall over and over (2026-05-05 incident:
    customer hit 3 different model failures in a row, all surfaced as
    the same useless message).

    This classifier maps known failure shapes to actionable, customer-
    visible messages so the next attempt has a chance of succeeding.
    Unknown errors fall through to the original generic message.
    """
    s = (err_text or "").lower()
    if not s:
        return "error_spec_failed"
    # Connection/wall-clock timeouts. Brain layer no longer imposes
    # request_timeout (memory: feedback_no_pipeline_timeouts), but
    # litellm still surfaces upstream Bedrock/network timeouts.
    if "timeout" in s or "timed out" in s:
        return "error_spec_timeout"
    # Rate limits / throttling — and transient upstream outages.
    # 2026-05-07: customer hit Bedrock 503 across the discovery model
    # → fell through to generic "couldn't analyze" with no actionable
    # retry hint. Buckets `error_spec_busy` whose message already says
    # "the AI is busy, please retry in a moment" — same UX is correct
    # for transient upstream unavailability.
    if (
        "ratelimit" in s
        or "rate limit" in s
        or "throttl" in s
        or "429" in s
        or "too many requests" in s
        or "serviceunavailable" in s
        or "service unavailable" in s
        or "503" in s
        or "unable to process" in s
        or "bedrockexception" in s
        or "internalservererror" in s
        or "internal server error" in s
        or "fallback chain" in s  # discovery's exhausted-chain message
    ):
        return "error_spec_busy"
    # Model identity / access issues — operator-side config problem.
    if (
        "accessdenied" in s
        or "provided model identifier is invalid" in s
        or "could not be found" in s
        or "is not supported" in s
        or "you don't have access to the model" in s
    ):
        return "error_spec_model_config"
    # Schema-validation failures from spec_generator's _validate_spec_json.
    if (
        "spec schema invalid" in s
        or "edit_project_ids" in s
        or "unknown project" in s
        or "no valid" in s
        or "validation" in s
    ):
        return "error_spec_schema_invalid"
    # Bug-gate hard-reject: spec_gen detected a bug report but couldn't
    # produce a concrete fix todo even after a corrective re-prompt.
    # Customer needs to point us at the file / page / feature.
    if "bug_detected_no_fix_todo" in s:
        return "error_spec_bug_unclear"
    # 2026-05-23 (Example clar_5e38cfa23d8c2604) — spec_gen produced
    # a valid spec but confidence was below threshold even after the
    # corrective retry. The model usually has a specific clarifying
    # question in `reasoning` (e.g. "do transcript timestamps exist
    # per paragraph?"). Treat this as a clarification request, NOT a
    # failure — the customer needs to answer one question, not
    # "send a shorter version" of an already-clear request.
    if "low_confidence_after_retry" in s:
        return "error_spec_needs_clarification"
    # 2026-06-05 — Phase 8 contracts gate: spec_gen rejected a multi-
    # project spec that ships without contracts (cross-todo API
    # boundary undefined). Customer needs to clarify how the projects
    # talk to each other — same shape as `error_spec_needs_clarification`
    # (one specific clarifying question), just sourced from the gate
    # rather than from confidence.
    if "missing_contracts_multi_project" in s:
        return "error_spec_needs_clarification"
    # 2026-06-06 — Phase 8 contracts hard-validate (chain-walk variant).
    # spec_gen validator returned False because a multi-project spec
    # shipped without contracts, AND every model in the chain failed
    # to emit them after corrective re-prompts. Customer needs to know
    # we're working on it but couldn't auto-detect the cross-project
    # endpoints — same UX shape as needs_clarification, just sourced
    # from the validator rather than the gate or confidence path.
    if "multi_project_requires_contracts" in s:
        return "error_spec_needs_clarification"
    # Parser failures — model returned text but JSON wouldn't decode,
    # or response was empty.
    if (
        "unparseable" in s
        or "unparsable" in s
        or "empty or unparseable" in s
        or "parse_error" in s
        or "json" in s and "decode" in s
    ):
        return "error_spec_unparseable"
    return "error_spec_failed"


# ── Customer-safe sanitizer for grounded discovery questions ─────────
#
# Discovery's `report.questions[].text` is LLM-generated and CAN leak
# code-ish references that violate feedback_acceptance_check_customer_facing
# (no DevTools / file paths / line numbers / SQL / CLI in customer text).
# This sanitizer is the last line of defence before the question lands
# in a Slack DM or WhatsApp bubble. A question that fails any rule is
# DROPPED, not redacted — a half-stripped sentence reads worse than no
# question at all, and discovery has more questions to fall back on.
import re as _re

_FORBIDDEN_QUESTION_PATTERNS = (
    # File paths with extensions (src/foo.ts, path/file.cs)
    _re.compile(r"[\w./-]*\w/[\w./-]+\.\w{1,5}\b"),
    # Bare extensions referencing common code files
    _re.compile(r"\b[\w-]+\.(ts|tsx|js|jsx|py|cs|java|go|rb|php|cpp|h|sql)\b"),
    # Line:column refs (file.ts:42:5 or just :42)
    _re.compile(r":\d+:\d+\b"),
    # SQL keywords in uppercase (DML/DDL)
    _re.compile(r"\b(SELECT|UPDATE|INSERT|DELETE|CREATE TABLE|ALTER TABLE|DROP)\b"),
    # CLI / DevTools mentions
    _re.compile(r"\b(DevTools|console\.log|stack trace|stdout|stderr)\b", _re.IGNORECASE),
    # Backtick code snippets — `someVar`, `MyClass.method()`
    _re.compile(r"`[^`]+`"),
    # 2026-09-28 (founder: a NON-TECHNICAL customer was asked about AWS/Bedrock
    # config + project ids). Cloud / infrastructure / internal-config terms the
    # customer cannot answer — these belong to the agent (self-serve) or the
    # OPERATOR, never a customer clarification.
    _re.compile(
        r"\b(AWS|Bedrock|IAM|CloudWatch|Elastic\s*Beanstalk|EBS|S3|RDS|EC2|VPC|"
        r"inference\s*profile|model\s*access|access\s*key|API\s*key|secret\s*key|"
        r"credentials?|environment\s*variable|env\s*var|deployment\s*config|"
        r"production\s*(?:env|environment)|migration\s*file|database\s*(?:column|table|schema))\b",
        _re.IGNORECASE),
    # Internal project identifiers — proj_<hex>
    _re.compile(r"\bproj_[0-9a-fA-F]{6,}\b"),
    # A bare API route / code path (/word/word …) with no file extension
    _re.compile(r"(?:^|\s)/[a-zA-Z][\w-]*(?:/[\w:{}-]+)+"),
    # 2026-09-29 (#557/#560 RECURRENCE): the planner asked a NON-TECHNICAL
    # customer to SHARE backend logs and about ALB/CloudFront/nginx/SSE-buffering.
    # Both are self-serve diagnostics / operator-owned infra, never a customer
    # clarification. (CloudWatch bare is covered by the AWS set above; here we add
    # the log-family + edge-topology tokens.) Mirrors clarification_guard's
    # `asks_user_to_self_serve_diagnostic` for the discovery-side emit path.
    # Logs / log group / stack traces — self-serve diagnostic. Tight enough that
    # a product decision ("log errors to CloudWatch or Sentry?") is untouched.
    _re.compile(
        r"\b(?:back-?end|server|application|app|access|error)\s+logs?\b"
        r"|\bcheck\s+(?:the\s+)?logs?\b|\blog\s+group\b|\bcloud\s*watch\s+logs?\b"
        r"|\b(?:share|send|provide|attach|paste|upload|pull|forward)\b[^?\n]{0,40}\blogs?\b"
        r"|\bstack\s*traces?\b|\btraceback\b",
        _re.IGNORECASE),
    # Infra / edge topology the customer can't answer — ALB/CloudFront/CDN/nginx/
    # reverse-proxy/gateway/load-balancer/SSE/X-Accel-Buffering/"layer in front of".
    _re.compile(
        r"\b(?:alb|elb|nlb|cloud\s*front|cloudfront|nginx|apache|haproxy|traefik|"
        r"envoy|api\s*gateway|load\s*balancer|reverse\s*prox(?:y|ies)|cdn|"
        r"content\s+delivery\s+network|x-?accel-?buffering|ingress|waf|"
        r"server-?sent\s+events?|sse)\b"
        r"|\blayer\s+in\s+front\s+of\b"
        r"|\b(?:proxy|buffer(?:s|ing)?)\b[^?\n]{0,40}\b(?:stream(?:ing)?|response|request|connection)\b",
        _re.IGNORECASE),
)


# Pattern set for sentinel_reason — same idea as _customer_safe_question
# above but tuned to validator-output leaks. The 2026-05-23-late incident:
# spec_generator's _validate_spec_json emits strings like
# "spec_edit_project_without_todo: project(s) proj_9bc6d575eefd are
# marked role=edit (advertised to the customer as affected) but NO todo
# targets them in edit_project_ids. ...". Pre-Bug-1b that text never
# reached customers (sentinel had no `error` field); after Bug-1b it
# does. Sanitize before send: if the text matches any tech-leak
# pattern, drop the sentinel path and route to the existing localized
# `error_spec_schema_invalid` / `_classify_spec_gen_error` fallback.
_SENTINEL_TECH_LEAK_PATTERNS = (
    _re.compile(r"\bproj_[0-9a-fA-F]+\b"),
    _re.compile(r"\bspec_[a-z_]+:"),            # spec_edit_project_without_todo:
    _re.compile(r"\b[A-Z][A-Z_]{3,}_(FAILED|REQUIRED|INVALID|MISSING)\b"),  # URL_PROJECT_COVERAGE_FAILED
    _re.compile(r"\b[A-Z]+(?:_[A-Z]+){2,}\b"),  # generic ALL_CAPS_WITH_UNDERSCORES (3+ segments) — BUG_DETECTED_NO_FIX_TODO
    _re.compile(r"\brole\s*=\s*\w+"),
    _re.compile(r"\bedit_project_ids\b"),
    _re.compile(r"\breference_project_ids\b"),
    _re.compile(r"\btodo_type\b"),
    _re.compile(r"\bscope_hint\b"),
    _re.compile(r"\bacceptance_criteria\b"),
    _re.compile(r"\bper_project_analysis\b"),
    _re.compile(r"\bschema\s+invalid\b", _re.IGNORECASE),
    _re.compile(r"`[^`]+`"),                    # backticked code
    _re.compile(r"[\w./-]*\w/[\w./-]+\.\w{1,5}\b"),  # file paths
)


def _sentinel_reason_is_customer_safe(text: str) -> bool:
    """True when the sentinel reason is plain prose with no internal
    leaks. False = use the localized classifier fallback instead.

    Matches the spirit of [[feedback_acceptance_check_customer_facing]]:
    no project IDs, no validator-code prefixes, no internal field
    names, no file paths, no backticked code. The model's own
    Arabic/English clarifying question (the low-confidence path)
    sails through; the validator's raw error strings get sanitized."""
    if not text or not text.strip():
        return False
    for rx in _SENTINEL_TECH_LEAK_PATTERNS:
        if rx.search(text):
            return False
    return True


def _customer_safe_question(text: str) -> str:
    """Return `text` if it's safe to show to a customer, else "".

    Customer-safe = no file paths, no line numbers, no SQL keywords,
    no DevTools/CLI references, no backticked code, length 6..300.
    The 6-char floor drops trivial outputs like "yes?". The 300 cap
    matches the same UX bound the cold gate uses.
    """
    s = (text or "").strip()
    if not s or len(s) < 6 or len(s) > 300:
        return ""
    for rx in _FORBIDDEN_QUESTION_PATTERNS:
        if rx.search(s):
            return ""
    return s


def _localize(key: str, lang: str, fallback: str = "") -> str:
    """Look up a localized string by (key, lang). Falls back to en, then
    to `fallback` arg, then to empty. Module-level so multiple async
    tasks can share without method-binding.

    Bug #99: pre-fix an empty fallback (default "") could result in an
    EMPTY MESSAGE being sent to the user when both the lang and en
    buckets were missing the key. Now we substitute a generic '...'
    in that final fallthrough so the user never sees a blank bubble.
    """
    try:
        from i18n.strings import STRINGS as _S
        bucket = _S.get(key) or {}
        result = bucket.get(lang or "en") or bucket.get("en") or fallback
    except Exception:
        result = fallback
    if not result:
        # Final non-empty fallback so wa_send doesn't ship a blank bubble.
        return "..."
    return result


def _revise_failure_message(result: dict, parsed: dict,
                            gen_err: str, user_lang: str) -> str:
    """Customer-facing message when a REVISION could not produce an
    actionable spec — parity with the new-message failure path so the user
    sees the REAL reason instead of a flat "Revision failed".

    2026-07-22 incident: a SCORM revise walked all 4 spec-gen models; each
    picked a DIFFERENT target repo (Backend v1 vs Student Portal), so every
    attempt fell below the confidence floor → needs_clarification. The revise
    path swallowed that into "Revision failed. Reply with clearer feedback",
    hiding the one thing the user could act on: say which repo / what to
    change. Surface it honestly."""
    result = result or {}
    parsed = parsed or {}
    gen_err = (gen_err or "")
    sentinel_reason = str(parsed.get("error") or "").strip()
    # Input too ambiguous to spec: models disagreed / low confidence / the
    # force-work validator found nothing actionable. Ask for the missing bit.
    if (result.get("needs_clarification") or result.get("exhausted")
            or "low_confidence" in gen_err.lower()
            or sentinel_reason == "spec_request_no_todos"):
        return _localize(
            "revise_needs_clarification", user_lang,
            "🤔 I couldn't pin down a confident revision from that — it "
            "wasn't clear exactly what to change or which app/repo it "
            "belongs in. Tell me specifically what to build or fix and "
            "WHERE, and I'll revise. (❌ Cancel to keep the spec as-is.)",
        )
    # A clean, customer-safe validator reason → show it verbatim.
    if sentinel_reason and _sentinel_reason_is_customer_safe(sentinel_reason):
        prefix = _localize(
            "spec_failed_prefix", user_lang,
            "⚠️ I couldn't apply the revision. Reason:",
        )
        return f"{prefix}\n\n{sentinel_reason}"
    # Otherwise a classified, localized message (timeout / schema / throttle…).
    return _localize(
        _classify_spec_gen_error(gen_err), user_lang,
        "Revision failed. Reply with clearer feedback and I’ll try again.",
    )


# Bare approval/rejection tokens — used when there's NO active session
# to detect "orphaned approvals" so we don't feed `✅` to the spec
# generator as if it were a fresh task. List is intentionally narrow:
# only EXACT matches (after lowercase + strip) trigger the orphan
# response; anything longer goes through normal spec generation.
# Bug #116: pre-fix the list included 📝 (memo). But 📝 is the REVISE
# verb in the UI — a bare 📝 with a digit IS valid input that opens a
# revise window. Treating it as orphan blocked legitimate revise input.
# Removed.
_ORPHAN_APPROVAL_EMOJI_PREFIXES = (
    "✅",      # ✅
    "❌",      # ❌
    "👍",     # bug #113: consistent literal form
    "👎",     # bug #113
)

# The glyphs that MEAN "revise" in the UI (the button emoji + Slack shortcodes
# + variants). When the whole feedback is just these, the user hasn't typed a
# note yet — see _open_confirmation_window (2026-07-22 incident).
_REVISE_TRIGGER_GLYPHS = ("📝", "✏️", "✏", "\U0001f58a", "\U0001f58b",
                          ":memo:", ":pencil:", ":pencil2:", ":lower_left_ballpoint_pen:")


def _strip_revise_glyphs(feedback: str) -> str:
    """Remove bare revise-trigger glyphs from feedback. A feedback of ONLY the
    trigger (e.g. '📝') collapses to '' so the caller waits for the real note;
    real text with a leading emoji ('📝 add newpanel') keeps the words. Pure."""
    s = (feedback or "").strip()
    if not s:
        return ""
    for g in _REVISE_TRIGGER_GLYPHS:
        s = s.replace(g, " ")
    # Variation selectors / zero-width joiners left dangling → drop them.
    s = s.replace("️", "").replace("‍", "")
    return s.strip()
# Bug #101: pre-fix this list missed Persian / Chinese / German /
# Portuguese. SUPPORTED_LANGS includes those — users in those languages
# typing a bare approval word weren't flagged as orphan, so they got
# the nonsense "spec generator received a checkmark" output.
_ORPHAN_APPROVAL_WORDS = frozenset({
    "ok", "okay", "yes", "no", "y", "n",
    "approve", "approved", "approuv",
    "cancel", "stop", "abort",
    "revise", "review",
    # Arabic
    "موافق", "وافق", "اعتمد",
    "إلغاء", "الغاء",
    "تعديل", "تغيير",
    # Persian (fa)
    "تایید", "تأیید", "لغو", "ویرایش",
    # Turkish
    "onayla", "iptal", "değiştir",
    # Spanish
    "aprobar", "cancelar", "revisar",
    # French
    "approuver", "annuler",
    # German
    "zustimmen", "abbrechen", "überarbeiten",
    # Portuguese
    "aprovar", "cancelar", "revisar",
    # Chinese (zh)
    "同意", "取消", "修改",
})


def _is_orphan_approval_token(text: str) -> bool:
    """True if `text` is a bare approval/rejection token with no real
    task content. Used in `handle_message` to short-circuit before
    sending nonsense to the spec generator when there's no active
    session.

    Conservative: long messages with embedded emojis (e.g. "✅ ship it
    and also fix the login button") are NOT orphan approvals — they
    contain real task content and should reach the spec generator."""
    if not text:
        return False
    s = text.strip()
    if not s:
        return False
    # Pure emoji prefix with no other content (≤ 4 chars: emoji + maybe
    # a digit, e.g. "✅ 1" or "❌"). Anything longer probably has real
    # content alongside the emoji.
    if s[0] in _ORPHAN_APPROVAL_EMOJI_PREFIXES and len(s) <= 6:
        return True
    # Pure approval/rejection word (case-insensitive exact match).
    return s.lower() in _ORPHAN_APPROVAL_WORDS


def _is_cancel_phrase(text: str) -> bool:
    """A cancel phrase ("cancel please", "وقف من فضلك", "cancel — just a test")
    with nothing open must not become a NEW task / clarification (2026-10-31
    web chat). Fails closed (False) so a broken import never eats a request."""
    try:
        from v2.orchestration.text_intents import is_cancel_intent  # noqa: PLC0415
        return is_cancel_intent(text)
    except Exception:  # noqa: BLE001
        return False


_SINGLE_WORD_NOISE_MAXLEN = 15  # catches filler ("waiting","hello"); a long
# bare token (e.g. "NullReferenceException") is a real signal → normal path


def _is_single_word_noise(text: str) -> bool:
    """True for a SHORT one-word fresh message that is NOT a reply to an
    open prompt — e.g. "waiting", "hi", "ok?", "hello". Such messages must
    NEVER open a spec session (founder standing rule: ignore single-word
    messages unless they reply to an open message). This is only consulted
    on the fresh-message path (after the active-session reply + orphan
    guards), so reaching it already means "not a reply to an open message".

    Excludes real one-token tasks: links / emails / paths / code refs
    (Squad's flow builds from a pasted URL) and long tokens (ids, error
    codes). Multi-word input is never noise here."""
    s = (text or "").strip()
    if not s or any(ws in s for ws in (" ", "\n", "\t", "\r")):
        return False  # empty or multi-word → not single-word noise
    if len(s) > _SINGLE_WORD_NOISE_MAXLEN:
        return False
    low = s.lower()
    if any(tok in low for tok in (
            "http", "www.", "@", "/", "\\", ".com", ".io", ".net",
            ".org", ".co", ".dev", ".app")):
        return False  # link / email / path — a real task even as one token
    core = s.strip("?!.,؟…")
    if not core:
        return False
    # letters only (Latin or Arabic) → a bare word; anything with digits or
    # symbols is likely an identifier/code and should reach the normal path.
    return all(c.isalpha() or ("؀" <= c <= "ۿ") for c in core)


def _opener_is_nontechnical(phone: str, tenant_id: str) -> bool:
    """True when the opener's role is non-technical → they approve the
    plain-language WHAT-brief instead of the technical card (LEGIBLE_
    APPROVAL_TIERED_AUTONOMY_PLAN 2026-08-17). Owner 2026-10-20: ONLY role
    tech_support / explicit override → brief; else (incl. unknown) technical."""
    try:
        # per-user override → role tech_support only — v2/audience.py
        from v2.audience import is_technical
        return not is_technical(phone, tenant_id)
    except Exception as _e:
        _log.debug("opener_role_lookup_failed", error=str(_e)[:120])
        return False


def _looks_like_approval_grammar(text: str) -> bool:
    """True only when the text looks like gate-control input.

    Important: do NOT classify every short message as approval grammar.
    Users often send short fresh tasks like "fix css", "login bug", or
    "add logo". The old `len(s) <= 8` rule trapped those messages inside
    the approval parser and blocked the continue/new-task prompt.
    """
    if not text:
        return True
    s = text.strip()
    if not s:
        return True

    import re as _re

    # Emoji prefixes that are explicitly used by the approval UI.
    if s[0] in ("✅", "❌", "\U0001f4dd", "\U0001f44d", "\U0001f44e"):
        return True

    # Numeric point selections only: "1", "1,3", "1-3".
    # Do not treat arbitrary short prose as gate input.
    if _re.fullmatch(r"\d+(?:\s*(?:,|-)\s*\d+)*", s):
        return True

    lower = s.lower().strip()
    first_word = lower.split(maxsplit=1)[0] if lower else ""

    _KEYWORDS = {
        # English
        "approve", "approved", "confirm", "yes", "y", "ok", "okay",
        "revise", "review", "edit", "change",
        "cancel", "stop", "abort", "back", "no", "n",
        # Arabic
        "موافق", "وافق", "اعتمد", "نعم", "تمام", "اوكي",
        "إلغاء", "الغاء", "لا", "رجوع",
        "تعديل", "غير", "تغيير",
        # Turkish
        "onayla", "onay", "evet", "tamam", "iptal", "hayır", "hayir", "değiştir",
        # Spanish / French / German / Portuguese
        "aprobar", "approuver", "aprovar", "cancelar", "annuler",
        "revisar", "reviser", "überarbeiten", "zustimmen", "abbrechen",
        # Chinese
        "同意", "取消", "修改",
    }

    return first_word in _KEYWORDS


def _coerce_todos_to_discovery_projects(
    parsed: dict,
    discovery_affected: list[str],
    *,
    sid: str,
    projects: Optional[dict] = None,
) -> int:
    """Snap todos[*].edit_project_ids back into the atlas-grounded
    affected set. spec_gen has a documented blind spot: even with the
    discovery report in-prompt, it sometimes routes work to the wrong
    project when the customer names a UI surface ambiguously (e.g.
    "supervision dashboard" — owned by Student Portal's supervision-v2
    module, but spec_gen historically picked Admin Panel because
    "dashboard" smells admin-y). Atlas is the only source of ground
    truth for which project owns which module. When discovery emitted
    a non-empty affected_project_ids set, treat it as authoritative
    and rewrite any out-of-set edit_project_ids. NEVER widens — if
    discovery saw the code and the LLM did not, the LLM is wrong.

    Fix #5 (2026-05-16) — when we coerce a todo's project, we also
    PREPEND a hint to the description that tells the downstream
    analyzer + executor the original wording named the WRONG project.
    Without this, fused-scope wording like "In the Admin Panel, build
    the supervision dashboard" survives even after edit_project_ids
    flip to Student Portal — the analyzer reads the description and
    searches Admin Panel for the surface that doesn't exist there.

    `projects` is the {pid: {name, ...}} dict from the orchestrator.
    Optional — when omitted, the hint uses the project_id instead of
    a human name. The hint is appended before the original description
    so customer-visible spec approval messages still show the original
    wording (renderer reads description); the analyzer prompt assembly
    reads the WHOLE description including the hint.

    Returns the number of todos that were coerced (0 if all clean).
    """
    if not discovery_affected:
        return 0
    affected_set = set(discovery_affected)
    todos_in = parsed.get("todos") or []
    coerced = 0
    projects = projects or {}
    for t in todos_in:
        if not isinstance(t, dict):
            continue
        # SHAPE-AGNOSTIC read/write (2026-09-07 hunt): after validation a todo
        # carries `project_ids` + `data.edit_project_ids`, not the raw key, so
        # this gate read None and coerced NOTHING — the atlas-routing correction
        # was dead at both post-validation call sites.
        from v2.contracts.rebind import set_todo_edit_ids, todo_edit_ids  # noqa: PLC0415
        eids = [str(x).strip() for x in (todo_edit_ids(t) or []) if str(x).strip()]
        in_set = [x for x in eids if x in affected_set]
        out_set = [x for x in eids if x not in affected_set]
        if not out_set:
            continue
        set_todo_edit_ids(t, in_set if in_set else list(discovery_affected))

        # Build the atlas-routing hint. Names beat IDs in prose; fall
        # back to IDs when the projects dict isn't populated.
        def _name(pid: str) -> str:
            p = projects.get(pid) or {}
            return (p.get("name") or pid).strip() or pid

        _correct_names = [_name(p) for p in (todo_edit_ids(t) or [])]
        _wrong_names = [_name(p) for p in out_set]
        _hint = (
            f"[ATLAS-ROUTING NOTE] The original wording named "
            f"{', '.join(_wrong_names)} but atlas-grounded discovery "
            f"confirmed this module lives in "
            f"{', '.join(_correct_names)}. Ignore any mention of "
            f"{', '.join(_wrong_names)} as a misnomer — implement in "
            f"{', '.join(_correct_names)} only.\n\n"
        )
        # Idempotent — never stack the hint on retry.
        _desc = str(t.get("description") or "")
        if "[ATLAS-ROUTING NOTE]" not in _desc:
            t["description"] = _hint + _desc

        coerced += 1
        _log.warning(
            "spec_gen.project_ids_coerced",
            sid=sid[:12],
            todo_title=str(t.get("title", ""))[:80],
            rejected=out_set[:5],
            kept=(todo_edit_ids(t) or [])[:5],
            discovery=discovery_affected[:5],
        )
    if coerced:
        print(
            f"[spec_gen] atlas-coerced project_ids on {coerced} todo(s) "
            f"for sid={sid[:12]} — LLM strayed from discovery's "
            f"affected_project_ids={discovery_affected}",
            flush=True,
        )
    return coerced


async def _requirements_note(spec: dict, todos: list, *, prior: Optional[dict] = None, feedback: str = "",
                             lang: str = "en") -> str:
    """The request's checklist vs this plan (v2/requirements_coverage.py): extracted at the first plan, carried over
    and re-checked at every revision; an item the plan dropped goes back into its best step. → the plan-card line
    ('' = nothing to say). Never raises (pytest #14853 run 5: a revision silently dropped @final + the docstring)."""
    try:
        from v2 import requirements_coverage as _rqc  # noqa: PLC0415
        return await asyncio.to_thread(
            lambda: _rqc.on_plan(spec, todos, prior=prior, feedback=feedback, lang=lang))
    except Exception as e:  # noqa: BLE001
        _log.warning("requirements.card_note_failed", error=type(e).__name__)
        return ""


def legacy_orchestrators_enabled() -> bool:
    """DEPRECATED — always returns False as of 2026-04-28.

    The founder mandate (2026-04-28): only spec / todo / milestone are
    canonical units. Legacy orchestrators (session_orchestrator V1,
    session_orchestrator_v2, sprint_orchestrator, task_spec) and their
    backing tables (v2_task_specs, v2_sprints, features, user_stories,
    bugs, tasks) are FORBIDDEN write paths.

    Setting LEGACY_ORCHESTRATORS=true is intentionally ignored — there
    is no rollback hatch. Bringing legacy back requires reverting this
    function in code.
    """
    return False


class SpecOrchestrator:
    """Top-level orchestrator for the spec-first flow."""

    def __init__(self, wa_send_func):
        # wa_send signature mirrors V1/V2: (phone, text, channel, chat_id)
        self.wa_send = wa_send_func
        # Per-phone throttle for the fast parked-gate "message received"
        # ack (see _ack_reply_received). { phone -> monotonic ts }.
        self._ack_sent_at: dict[str, float] = {}

    # ═════════════════════════════════════════════════════════════════
    # Public entry point — called from main._handle_v2_message
    # ═════════════════════════════════════════════════════════════════

    async def handle_message(
        self, phone: str, text: str, channel: str, chat_id: str,
        tenant_id: str, workspace_id: str,
    ) -> Optional[str]:
        """Route an inbound message through the spec flow.

        Return contract (shared with V1/V2):
          None → not mine; caller should try the legacy path
          ""   → handled, reply already sent via wa_send, no extra reply
          str  → send this text as the reply
        """
        if not tenant_id:  # W1/S3: no tenant → no v2 session (fail closed, logged)
            from security.v2_tenant_scope import log_missing_tenant
            log_missing_tenant("spec_orchestrator.handle_message", phone)
            return ""
        # ── Approval-reply fast path (2026-05-15) ──────────────────
        # If the message is `approve <ref>` / `deny <ref> [reason]`
        # AND the sender is on the approver list for this tenant,
        # intercept BEFORE the normal spec flow. This is the unlock
        # mechanism for sessions parked in state='awaiting_approval'.
        try:
            from v2.approval_reply_handler import try_handle_approval_reply
            _approval_reply = await try_handle_approval_reply(
                phone=phone, text=text, channel=channel,
                chat_id=chat_id, tenant_id=tenant_id,
                wa_send_func=self.wa_send, orch=self,
            )
            if _approval_reply is not None:
                # Reply handled (or rejected) — short-circuit. The
                # handler already sent its confirmation/error reply
                # so we return "" per the contract.
                return _approval_reply
        except Exception as _ar_err:
            # Never let an approval-reply bug break the normal flow.
            print(f"[spec] approval-reply handler failed (non-fatal): {_ar_err}", flush=True)

        # Set billing context so every LLM call from this entry attributes to
        # the right tenant. spec_id/stage are filled in by inner pipeline code
        # (spec_pipeline._analyze_todo etc.) via cost.context.update().
        from cost import context as _cost_ctx
        from observability.metrics import routing_decision_total
        _cost_token = _cost_ctx.set_context(tenant_id=tenant_id)
        try:
            result = await self._handle_message_inner(
                phone, text, channel, chat_id, tenant_id, workspace_id,
                routing_decision_total,
            )
            # ── Auto-approve clock bookkeeping ─────────────────────────
            # After every message, if the session ended up parked at a
            # gate we know how to auto-approve, arm the timer. If it
            # moved past the gate (user clicked something), drop any
            # stale clock. This is the SINGLE chokepoint for clock
            # state — every gate transition flows through here.
            try:
                self._sync_auto_approve_clock(phone, tenant_id)
            except Exception as _aa_err:
                # Never block the user reply on clock bookkeeping.
                print(f"[spec] auto-approve sync failed (non-fatal): {_aa_err}", flush=True)
            return result
        finally:
            _cost_ctx.reset(_cost_token)

    async def handle_build_from_analysis(
        self, *, phone: str, text: str, channel: str, chat_id: str,
        tenant_id: str, workspace_id: str, prefetched_discovery: dict,
    ) -> str:
        """Start a spec from a saved analysis (/build AN-XXXX).

        Runs the SAME pipeline as a normal new message — spec-gen →
        persist → approval card → approve → execute → PR — but seeds the
        saved discovery so the discovery phase is skipped (no re-
        investigation). Returns "" (the report/card is sent via wa_send),
        matching the new-message contract. Sets billing context like
        `handle_message` so LLM calls attribute to the tenant.
        """
        from cost import context as _cost_ctx
        _cost_token = _cost_ctx.set_context(tenant_id=tenant_id)
        try:
            return await self._handle_new_message(
                phone, text, channel, chat_id, tenant_id, workspace_id,
                prefetched_discovery=prefetched_discovery,
            )
        finally:
            _cost_ctx.reset(_cost_token)

    def _sync_auto_approve_clock(self, phone: str, tenant_id: str) -> None:
        """Idempotent: arm the auto-approve timer if the session is now
        parked at a known gate, disarm otherwise. Reads the current
        active session by phone+tenant — same lookup the orchestrator
        used a moment ago, so we don't double-charge the DB."""
        try:
            sess = session_manager.get_active_session(phone, tenant_id)
        except Exception:
            return
        if not sess:
            return
        sid = sess.get("id")
        state = sess.get("state") or ""
        if not sid:
            return
        from . import auto_approve
        if state in auto_approve.ARMED_GATES:
            auto_approve.arm(sid, state)
        else:
            # Session moved past the gate — clear any stale clock so
            # the sweep doesn't fire on a now-invalid state.
            auto_approve.disarm(sid, reason="state_advanced")

    async def synthetic_approve(
        self, *,
        session: dict,
        reason: str = "auto_approve",
        window_seconds: int = 0,
    ) -> bool:
        """Run the equivalent of "user clicked approve all" against a
        parked session. Called by auto_approve.fire() when the per-
        tenant window elapses without manual input.

        Routes through the existing _open_confirmation_window() so the
        7-second buffer + every downstream side-effect (audit, plans
        generation, slack reply) fires identically to a human click.

        Returns True on success.
        """
        sid = session.get("id")
        state = session.get("state") or ""
        if not sid or state not in PARKED_GATE_STATES:
            return False
        try:
            self._open_confirmation_window(
                session,
                action="approve",
                scope="all",
                points=[],
                feedback="",
            )
            print(
                f"[spec] synthetic_approve sid={sid[:12]} gate={state} "
                f"reason={reason} window={window_seconds}s",
                flush=True,
            )
            return True
        except Exception as e:
            print(f"[spec] synthetic_approve failed sid={sid[:12]}: {e}", flush=True)
            return False

    @staticmethod
    def _spec_gen_in_flight(session: dict) -> bool:
        """True when a repair-loop spec-gen is running for this session
        (state=spec_generating) and hasn't gone stale.

        De-duplicates concurrent inbound messages while the P4c worker loop
        runs: a second message must not enqueue a 2nd loop or be mis-routed
        as a reply to a spec that doesn't exist yet. A *stale* generating
        state (worker crashed; older than SQ_SPEC_GENERATING_TTL_SEC,
        default 300s) returns False so the customer is never locked out —
        zombie-sweep / force-cancel also recover these.
        """
        if (session.get("state") or "") != "spec_generating":
            return False
        import datetime as _dt
        import os as _os
        import time as _time
        try:
            ttl = float(_os.getenv("SQ_SPEC_GENERATING_TTL_SEC", "300") or 300)
        except Exception:
            ttl = 300.0
        _upd = session.get("updated_at")
        try:
            if isinstance(_upd, (int, float)):
                age = _time.time() - float(_upd)
            elif isinstance(_upd, _dt.datetime):
                _now = (_dt.datetime.now(_upd.tzinfo)
                        if _upd.tzinfo else _dt.datetime.utcnow())
                age = (_now - _upd).total_seconds()
            else:
                return True  # unknown timestamp shape → assume in-flight
            return age < ttl
        except Exception:
            return True

    async def _handle_message_inner(
        self, phone: str, text: str, channel: str, chat_id: str,
        tenant_id: str, workspace_id: str, routing_decision_total,
    ) -> Optional[str]:
        text = (text or "").strip()
        if not text:
            routing_decision_total.labels(decision="empty_text", result="not_found").inc()
            return None

        # ── Graph-ops commands (pause / resume / skip / redo) ──────
        # Run BEFORE approval-gate parsing so users can pause a
        # running spec at any time, including while the pipeline is
        # mid-flight. Each command is a single line and applies to
        # the user's currently-active session.
        _graph_reply = await self._maybe_handle_graph_command(
            phone=phone, text=text, tenant_id=tenant_id,
        )
        if _graph_reply is not None:
            routing_decision_total.labels(
                decision="graph_command", result="routed",
            ).inc()
            return _graph_reply

        # Button-click target — explicit session_id from a Slack/WhatsApp
        # button payload. _resolve_target_session encapsulates lookup +
        # cross-user / cross-tenant gates + audit log. Returns either:
        #   - (session, "")         → routable
        #   - (None,    reply_str)  → handled (denial / not found / error)
        _target_sid = current_target_session_id()
        # `current_target_session_id()` is also used by legacy per-todo
        # buttons where the value is "<spec_id>:<todo_id>". That is NOT a
        # session id. Do not run the cross-session resolver for those values,
        # otherwise valid approve_todo/revise_todo clicks are silently eaten.
        if _target_sid and ":" not in str(_target_sid):
            _target_sess, _denial = await self._resolve_target_session(
                _target_sid, phone, tenant_id,
            )
            if _target_sess is not None:
                _pre = await _sux.pre_route(self, _target_sess, text, phone, tenant_id, workspace_id,
                                            channel, chat_id, clicked=True)
                if _pre is not None:
                    return _pre
                routing_decision_total.labels(decision="button_target", result="routed").inc()
                return await self._route_session(
                    _target_sess, text, tenant_id, workspace_id,
                    channel, chat_id,
                )
            if _denial is not None:
                # _resolve_target_session already logged + audited.
                return _denial

        # Active session for this phone? Bounded inner timeout so a stuck
        # Postgres can't burn the whole 25s outer dispatch budget here.
        session = None
        try:
            async with asyncio.timeout(_ACTIVE_LOOKUP_TIMEOUT_S):
                session = session_manager.get_active_session(phone, tenant_id)
        except (asyncio.TimeoutError, TimeoutError):
            routing_decision_total.labels(decision="active_session", result="active_lookup_timeout").inc()
            _log.warning(
                "routing.active_lookup_timeout",
                phone_suffix=(phone or "")[-6:],
                timeout=_ACTIVE_LOOKUP_TIMEOUT_S,
            )
            # Fall through to fresh-message path — at worst we create a
            # duplicate session, which is recoverable. Better than blocking.
        except Exception as _ae:
            routing_decision_total.labels(decision="active_session", result="db_error").inc()
            _log.error(
                "routing.active_lookup_failed",
                phone_suffix=(phone or "")[-6:],
                error=str(_ae),
            )

        if session is not None and __import__("v2.intake_recovery", fromlist=["_"]).should_restart(session, phone, text):
            # the open intake died (infra error) or this is the same request again with nobody working on it:
            # start over — never «adding this to the same request» to a dead intake (pytest #14853 run 2)
            __import__("v2.intake_recovery", fromlist=["_"]).close_for_restart(session)
            session = None
        if session is None:
            _iso.note_isolated(phone, tenant_id)   # thread-scoped-routing measure (log only)
        elif _rscope.intake_running(session):   # joins, no 2nd discovery
            return await _rscope.join_inflight(self, session, text, channel, chat_id)
        if session and self._is_spec_session(session):
            # ── In-flight guard (P4c race) ──────────────────────────────
            # A repair-loop spec-gen is running in the worker for this
            # session. A concurrent inbound must NOT enqueue a 2nd loop or
            # get mis-routed as a reply to a not-yet-existent spec. Ack once
            # and drop. A stale generating state falls through (see
            # _spec_gen_in_flight) so the customer is never locked out.
            # Scoped to the repair path so the legacy
            # in-request flow is byte-for-byte unchanged.
            _repair_on = False
            try:
                from v2.validators import repair_enabled as _re
                _repair_on = _re()
            except Exception:
                _repair_on = False
            if _repair_on and self._spec_gen_in_flight(session):
                routing_decision_total.labels(
                    decision="active_session", result="spec_gen_in_flight",
                ).inc()
                _log.info(
                    "routing.spec_gen_in_flight_dedup",
                    session_id=str(session.get("id", ""))[:16],
                )
                _lang = session_manager.reply_lang(
                    phone, tenant_id, session=session,
                )
                _rscope.note_followup(session, text)   # in-thread while drafting → one combined re-run
                # ── Cancel mid-draft must INTERRUPT, not be swallowed ──
                # 2026-06-27: a customer's "cancel" hit this in-flight guard
                # and got the "still drafting" ack + dropped, so the spec
                # kept generating and the heartbeats looked stuck. A cancel
                # word here closes the session `cancelled` — the in-flight
                # walk's check_cancelled poll then halts it at the next
                # model boundary, and closing stops the drafting heartbeat.
                _is_cancel_msg = False
                try:
                    from v2.orchestration.text_intents import (
                        _is_cancel as _is_cancel_word,
                    )
                    _is_cancel_msg = _is_cancel_word(text)
                except Exception:
                    _is_cancel_msg = (text or "").strip().lower() in {
                        "cancel", "stop", "abort", "quit",
                        "إلغاء", "الغاء", "إلغ", "توقف", "كنسل",
                    }
                if _is_cancel_msg:
                    try:
                        from v2.orchestration import session_manager as _sm_cancel
                        _sm_cancel.close(session["id"], "cancelled")
                    except Exception:
                        pass
                    try:
                        from v2 import cancellation as _canc
                        _canc.invalidate_cache(session["id"])
                    except Exception:
                        pass
                    _log.info(
                        "routing.cancel_during_drafting",
                        session_id=str(session.get("id", ""))[:16],
                    )
                    await self.wa_send(
                        phone,
                        _localize(
                            "spec_cancelled_drafting", _lang,
                            "🛑 Cancelled — I stopped drafting. Send a new "
                            "request whenever you're ready.",
                        ),
                        channel, chat_id,
                    )
                    return ""
                await self.wa_send(
                    phone,
                    _localize(
                        "spec_still_drafting", _lang,
                        "⏳ Still drafting your plan — I'll send it here shortly.",
                    ),
                    channel, chat_id,
                )
                return ""
            routing_decision_total.labels(decision="active_session", result="routed").inc()
            _log.info(
                "routing.active_session",
                phone_suffix=(phone or "")[-6:],
                session_id=str(session.get("id", ""))[:16],
                state=session.get("state", ""),
            )
            _pre = await _sux.pre_route(self, session, text, phone, tenant_id, workspace_id, channel, chat_id)
            if _pre is not None:
                return _pre
            return await self._route_session(
                session, text, tenant_id, workspace_id, channel, chat_id,
            )

        # ── Clarification gate — pending answer? ──────────────────────
        # A pending 'awaiting_clarification' session ⇒ this message is its
        # answer — routed BEFORE the orphan guard (so bare "yes"/"cancel"
        # don't false-positive) and NOT gated on clarification_gate: the
        # grounded/repair path opens these ungated, so we read them back
        # ungated too. See tests/test_clarify_answer_ungated.py.
        try:
            from clarification import gate as _cgate
            from clarification import state as _cstate
            _ClarAbandon, _ClarAsk, _ClarProceed = (
                _cgate.Abandon, _cgate.Ask, _cgate.Proceed)
            _clar_eval_answer = _cgate.evaluate_answer
            _clar_format, _clar_enabled = (
                _cgate.format_question_message, _cgate.is_enabled)
            _clar_pending = _cstate.get_pending_clarification
            _clar_transition = _cstate.transition_to_spec_gen
        except Exception:
            _ClarAsk = _ClarProceed = _ClarAbandon = _clar_enabled = _clar_pending = _clar_eval_answer = None  # type: ignore

        pending = _clar_pending(phone, tenant_id) if _clar_pending else None
        _rg_text = _mw.repeat_guard_answer(pending, text, inherit=_request_anchor.inherit_from,
                                           transition=_clar_transition) if _clar_pending else None
        text, pending = (_rg_text, None) if _rg_text is not None else (text, pending)
        # routefix: an answer to the ONE target question (button / number / name /
        # "Connect <repo>") — never re-scored into more questions.
        _rta = await _rt.on_answer(pending, text, tenant_id) if pending else None
        if _rta is not None and _rta[0] == "reply":
            return _rta[1]
        text, pending = (_rta[1], None) if _rta is not None else (text, pending)
        if pending and _clar_eval_answer:
            decision = await _clar_eval_answer(
                session=pending, answer_text=text, tenant_id=tenant_id,
            )
            if _ClarAbandon and isinstance(decision, _ClarAbandon):
                # Cancel-intent reply (founder 2026-07-03): close the
                # clarification and SAY SO — silence here read as
                # "Cancel did nothing".
                session_manager.close(pending["id"], "cancelled")
                _lang = "ar" if any("؀" <= c <= "ۿ" for c in text) else "en"
                return _localize(
                    "clarify_cancelled", _lang,
                    "👍 Cancelled — nothing was started. Send a new "
                    "request whenever you're ready.",
                )
            if isinstance(decision, _ClarAsk):
                # More questions — send and return
                _lang = "ar" if any("؀" <= c <= "ۿ" for c in text) else "en"
                return _clar_format(decision, language=_lang)
            if isinstance(decision, _ClarProceed):
                __import__("v2.thread_followup", fromlist=["_"]).mark_cleared(pending)  # → fresh path, ORIGINAL msg
                _request_anchor.inherit_from(pending)
                _clar_transition(pending["id"])
                text = decision.text
                routing_decision_total.labels(
                    decision="clarification", result="cleared",
                ).inc()
                # fall through to fresh-message handling below

        # ── Thread follow-up: a reply in the thread of a request that finished
        # with PR(s) continues THAT request (same open PR) / 👍 for thanks — v2/thread_followup.py.
        from v2 import thread_followup as _tfu
        _fu_reply = await _tfu.maybe_route(self, phone=phone, text=text, channel=channel, chat_id=chat_id,
                                           tenant_id=tenant_id, workspace_id=workspace_id)
        if _fu_reply is not None:
            return _fu_reply
        # ── Orphaned approval guard: bare ✅/❌/"cancel", NO active session → say nothing to approve (no fake task).
        if _is_orphan_approval_token(text) or _is_cancel_phrase(text):
            _lang_orphan = session_manager.reply_lang(phone, tenant_id)
            _orphan_msg = _localize(
                _iso.orphan_key(phone, tenant_id), _lang_orphan,
                "ℹ️ No active task to approve or cancel. "
                "Send a new request when you're ready.",
            )
            routing_decision_total.labels(
                decision="orphan_approval", result="rejected",
            ).inc()
            _log.info(
                "routing.orphan_approval",
                phone_suffix=(phone or "")[-6:],
                **text_meta(text),
            )
            return _orphan_msg

        # ── Single-word noise guard (fresh message) ───────────────────
        # A bare one-word message that ISN'T a reply to an open prompt
        # ("waiting", "hi", "ok?") must NOT open a full spec session —
        # spec_generator would invent a task from noise, burning a Sonnet
        # call + a zombie-prone session (founder standing rule, repeated).
        # Reaching here means no active session AND not an approval token,
        # so a lone word is noise: nudge cheaply, never spec-gen.
        if _is_single_word_noise(text):
            _lang_noise = session_manager.reply_lang(phone, tenant_id)
            routing_decision_total.labels(
                decision="single_word_noise", result="ignored",
            ).inc()
            _log.info(
                "routing.single_word_noise",
                phone_suffix=(phone or "")[-6:],
                **text_meta(text),
            )
            return _localize(
                "single_word_noise_nudge", _lang_noise,
                "ℹ️ Tell me what you'd like me to build or fix and I'll "
                "get started.",
            )

        # ── Clarification gate — fresh message ────────────────────────
        # When enabled and confidence < threshold, ask questions BEFORE
        # spec generation. This keeps spec_generator's expensive Sonnet
        # call from running on under-specified input.
        #
        # 2026-05-23 (Example clar_5abca1f48e113120) — the cold gate
        # runs purely on the user's raw text (heuristic score +
        # generate_questions LLM call with NO workspace context). It
        # cheerfully asked the Example customer "do transcripts
        # auto-scroll?" — a question Atlas / the lesson-page component
        # inventory could have answered without bothering the customer.
        # When discovery is enabled, it now handles clarification
        # itself with grounded questions (see _emit_grounded_clarification
        # in _run_discovery_phase). Bypass the cold gate to avoid
        # asking ungrounded questions on top of the grounded ones.
        if not self._discovery_enabled():
            try:
                if _clar_enabled and _clar_enabled(tenant_id):
                    from clarification.gate import (
                        evaluate_fresh_message as _clar_eval_fresh,
                    )
                    gate_decision = await _clar_eval_fresh(
                        text=text, tenant_id=tenant_id, phone=phone,
                        workspace_id=workspace_id, channel=channel, chat_id=chat_id,
                    )
                    if isinstance(gate_decision, _ClarAsk):
                        routing_decision_total.labels(
                            decision="clarification", result="asked",
                        ).inc()
                        _lang = "ar" if any("؀" <= c <= "ۿ" for c in text) else "en"
                        return _clar_format(gate_decision, language=_lang)
                    # Proceed: gate said the text is clear enough — fall through
            except Exception as _clar_err:
                _log.warning(
                    "routing.clarification_gate_failed",
                    phone_suffix=(phone or "")[-6:],
                    error=str(_clar_err)[:200],
                )
                # On any error inside the gate, proceed without clarification
                # rather than block the user.

        # Fresh message — start a new spec session.
        routing_decision_total.labels(
            decision="fresh_message", result="routed",
        ).inc()
        _log.info(
            "routing.fresh_message",
            phone_suffix=(phone or "")[-6:],
            **text_meta(text),
        )
        from v2.pipeline_log import task_received
        task_received(phone=phone, text=text, channel=channel)

        # ── Spec library: suggest a reusable template (week 6 MVP) ──
        # Search the tenant's library for a template whose text is
        # similar to this fresh message. Logged but NOT blocking —
        # for MVP we surface the suggestion as one extra line on
        # the spec generation flow rather than requiring "reuse"
        # acknowledgement. Future: hold the user behind a y/n gate.
        try:
            from v2.spec_library import (
                format_match_suggestion,
                search_for_intake,
            )
            _matches = search_for_intake(
                user_message=text, tenant_id=tenant_id, limit=3,
            )
            if _matches:
                _hint = format_match_suggestion(_matches)
                _log.info(
                    "routing.spec_library_match",
                    phone_suffix=(phone or "")[-6:],
                    top_template=_matches[0].template_id,
                    top_score=round(_matches[0].score, 3),
                    n_matches=len(_matches), suggested=False,
                )
        except Exception as _libe:
            _log.warning(
                "routing.spec_library_search_failed",
                phone_suffix=(phone or "")[-6:],
                error=str(_libe)[:200],
            )

        return await self._handle_new_message(
            phone, text, channel, chat_id, tenant_id, workspace_id,
        )

    async def _progress_heartbeat(
        self, phone: str, channel: str, chat_id: str, lang: str,
    ) -> None:
        """Fire localized progress messages while a long-running step runs.

        Two phases:
          1. Initial beats from `_PROGRESS_HEARTBEATS` (default 10s/25s/40s).
          2. Continuous keepalive — `progress_still_working` every
             `_PROGRESS_KEEPALIVE_SECONDS` until the task is cancelled.

        Phase 2 ensures the user is never silent for >30s regardless of
        how long the LLM takes, so they always know the agent is alive.
        Cancellable — caller cancels this task as soon as the work
        returns so we don't fire stale beats on top of the real reply.

        Each beat is a fire-and-forget send. We don't await the wa_send
        because a slow Slack/WhatsApp response shouldn't delay the next
        beat. Any send failure is logged at debug.
        """
        _log.info(
            "progress_heartbeat.started",
            phone_suffix=(phone or "")[-6:],
            channel=channel,
            lang=lang,
        )
        try:
            _last = 0.0
            # Phase 1 — initial beats with specific messages.
            for absolute_s, key in _PROGRESS_HEARTBEATS:
                await asyncio.sleep(max(0.0, absolute_s - _last))
                _last = absolute_s
                msg = _localize(key, lang)
                if not msg:
                    _log.warning(
                        "progress_heartbeat.no_localized_string",
                        key=key, lang=lang,
                    )
                    continue
                # AWAIT the send (don't fire-and-forget) so we know
                # whether it actually delivered. Heartbeats are short
                # messages — wa_send chunks fast. The whole heartbeat
                # task is cancellable; an awaiting send doesn't block
                # the cancel.
                try:
                    await self.wa_send(phone, msg, channel, chat_id)
                    _log.info(
                        "progress_heartbeat.beat_sent",
                        key=key,
                        phone_suffix=(phone or "")[-6:],
                        elapsed_s=absolute_s,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as _se:
                    _log.warning(
                        "progress_heartbeat.send_failed",
                        key=key,
                        phone_suffix=(phone or "")[-6:],
                        error=str(_se),
                    )
            # Phase 2 — keepalive until cancelled (2026-12-22, pytest #14853 trial: "Still on
            # it…" every 30 s for 15 min): backoff 30/60/120/180 s, each ping names the stage
            # + elapsed minutes, an identical ping is never repeated.
            from v2 import progress_keepalive as _pk  # noqa: PLC0415
            _prev_msg = ""
            for _gap in _pk.delays():
                await asyncio.sleep(_gap)
                _last += _gap
                keepalive_msg = _pk.message(lang, _last)
                if keepalive_msg == _prev_msg:
                    continue
                _prev_msg = keepalive_msg
                try:
                    await self.wa_send(phone, keepalive_msg, channel, chat_id)
                    _log.info(
                        "progress_heartbeat.keepalive_sent",
                        phone_suffix=(phone or "")[-6:],
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as _se:
                    _log.warning(
                        "progress_heartbeat.keepalive_send_failed",
                        phone_suffix=(phone or "")[-6:],
                        error=str(_se),
                    )
        except asyncio.CancelledError:
            # Normal exit — work returned before the next beat.
            _log.info(
                "progress_heartbeat.cancelled",
                phone_suffix=(phone or "")[-6:],
            )
            raise
        except Exception as _hbe:
            _log.error(
                "progress_heartbeat.crashed",
                phone_suffix=(phone or "")[-6:],
                error=str(_hbe),
            )
            raise

    async def _maybe_handle_graph_command(
        self, *, phone: str, text: str, tenant_id: str,
    ) -> Optional[str]:
        """Detect graph-ops commands and route them to graph_ops.

        Recognised commands (case-insensitive, ASCII fold):
          pause                    → pause(session)
          resume / unpause / continue → resume(session)
          skip <N>                 → skip(todo at point N)
          redo <N> [feedback...]   → rerun_analysis(todo at point N)
          status                   → session_status snapshot

        N is 1-indexed (matching the spec's todo enumeration).

        Returns the reply text to send the user, or None if the
        message wasn't a graph command (caller continues normal
        routing).
        """
        if not text:
            return None
        t = text.strip().lower()

        # Single-token commands
        if t in {"pause", "hold", "wait"}:
            return await self._exec_graph_pause(phone, tenant_id)
        if t in {"resume", "unpause", "continue", "go"}:
            return await self._exec_graph_resume(phone, tenant_id)
        if t == "status":
            return await self._exec_graph_status(phone, tenant_id)

        # `skip N` / `redo N [feedback...]`
        import re as _re
        m_skip = _re.match(r"^skip\s+(\d+)\s*$", t)
        if m_skip:
            return await self._exec_graph_skip(
                phone, tenant_id, point=int(m_skip.group(1)),
            )
        m_redo = _re.match(r"^(?:redo|rerun)\s+(\d+)\s*(.*)$", t)
        if m_redo:
            return await self._exec_graph_rerun(
                phone, tenant_id,
                point=int(m_redo.group(1)),
                feedback=m_redo.group(2).strip(),
            )

        return None

    # --- graph-op executors (each looks up the user's active session) ---

    async def _exec_graph_pause(self, phone: str, tenant_id: str) -> str:
        sess = self._active_session_for(phone, tenant_id)
        if not sess:
            return "No active spec to pause. Send a fresh task to start one."
        from . import graph_ops as _go
        return _go.pause(sess["id"], actor="user", actor_id=phone).message

    async def _exec_graph_resume(self, phone: str, tenant_id: str) -> str:
        sess = self._active_session_for(phone, tenant_id)
        if not sess:
            return "No paused spec to resume."
        from . import graph_ops as _go
        return _go.resume(sess["id"], actor="user", actor_id=phone).message

    async def _exec_graph_status(self, phone: str, tenant_id: str) -> str:
        sess = self._active_session_for(phone, tenant_id)
        if not sess:
            return "No active spec right now."
        from . import graph_ops as _go
        s = _go.session_status(sess["id"])
        lines = [
            f"State: *{s['session'].get('state', '?')}*"
            + (" — paused" if s["is_paused"] else ""),
        ]
        for i, t in enumerate(s["todos"], 1):
            mark = {
                "completed": "✅", "failed": "❌", "skipped": "⏭",
                "executing": "▶️", "pending": "⏳",
            }.get(t["status"], "•")
            lines.append(f"  {i}. {mark} {t['description']}")
        return "\n".join(lines) if lines else "Empty session."

    async def _exec_graph_skip(self, phone: str, tenant_id: str, *, point: int) -> str:
        sess = self._active_session_for(phone, tenant_id)
        if not sess:
            return "No active spec — nothing to skip."
        todo_id = self._point_to_todo_id(sess, point)
        if not todo_id:
            return f"No todo at position {point} on the current spec."
        from . import graph_ops as _go
        return _go.skip(todo_id, actor="user", actor_id=phone).message

    async def _exec_graph_rerun(
        self, phone: str, tenant_id: str, *,
        point: int, feedback: str,
    ) -> str:
        sess = self._active_session_for(phone, tenant_id)
        if not sess:
            return "No active spec — nothing to rerun."
        todo_id = self._point_to_todo_id(sess, point)
        if not todo_id:
            return f"No todo at position {point} on the current spec."
        from . import graph_ops as _go
        return _go.rerun_analysis(
            todo_id, feedback=feedback,
            actor="user", actor_id=phone,
        ).message

    # --- helpers ---

    def _active_session_for(self, phone: str, tenant_id: str) -> Optional[dict]:
        try:
            return session_manager.get_active_session(phone, tenant_id)
        except Exception:
            return None

    def _point_to_todo_id(self, session: dict, point: int) -> str:
        """Translate a 1-indexed point number into the todo's id, using
        the spec's todo ordering (same as user_intent.parse_user_intent)."""
        try:
            spec_id = (session.get("data") or {}).get("spec_id") or ""
            if not spec_id:
                return ""
            from v2.spec import list_todos_for_spec
            todos = list_todos_for_spec(spec_id) or []
            if 1 <= point <= len(todos):
                return todos[point - 1].get("id") or ""
        except Exception:
            pass
        return ""

    async def _resolve_target_session(
        self, target_sid: str, clicker_phone: str, clicker_tenant_id: str,
    ) -> tuple[Optional[dict], Optional[str]]:
        """Look up a button-click target session and run the auth gates.

        Returns `(session, None)` if the click should proceed, or
        `(None, reply)` if the orchestrator should respond with `reply`
        (silent rejection or visible message).

        Auth chain — fail-closed at every step:
          1. session must exist
          2. session.tenant_id must equal clicker_tenant_id (unless platform
             super-admin per security.v2_tenant_scope.is_chat_super_admin)
          3. _can_act_on_session must allow (session phone / owner OF THAT
             tenant / platform super-admin) — W1/S2: owner is never global

        Every cross-user action (allow OR deny) is audit-logged via the
        existing audit/logger.py infrastructure. Denials are silent
        (return null reply) so an attacker probing session_ids can't
        confirm whether a given id exists.
        """
        from observability.metrics import routing_decision_total

        try:
            from audit.logger import log as _audit_log
        except Exception:
            _audit_log = None

        _target_sess = self._get_session(target_sid)
        if _target_sess is None:
            routing_decision_total.labels(
                decision="button_target", result="not_found",
            ).inc()
            _log.info(
                "routing.button_target_not_found",
                target_sid=str(target_sid)[:16],
                phone_suffix=(clicker_phone or "")[-6:],
            )
            # Silent — don't tell an attacker whether the id exists.
            return None, ""

        # Tenant scoping (Sec-B, W1/S2). Only a PLATFORM super-admin
        # (SQ_SUPER_ADMIN_EMAILS) crosses tenants — a tenant owner no longer
        # does, and an empty tenant on either side no longer skips the check.
        from security.v2_tenant_scope import is_chat_super_admin
        clicker_role = self._resolve_role(clicker_phone)
        sess_tenant = _target_sess.get("tenant_id") or ""
        if (sess_tenant != (clicker_tenant_id or "")
                and not is_chat_super_admin(clicker_phone)):
            routing_decision_total.labels(
                decision="button_target", result="denied_tenant_mismatch",
            ).inc()
            _log.warning(
                "routing.button_denied_tenant",
                target_sid=str(target_sid)[:16],
                phone_suffix=(clicker_phone or "")[-6:],
                clicker_tenant=clicker_tenant_id[:16],
                session_tenant=sess_tenant[:16],
            )
            if _audit_log:
                try:
                    _audit_log(
                        action="cross_tenant_session_action",
                        actor=clicker_phone,
                        target=target_sid,
                        details={"clicker_tenant": clicker_tenant_id,
                                 "session_tenant": sess_tenant,
                                 "result": "denied"},
                        status="denied",
                    )
                except Exception:
                    pass
            return None, ""  # silent

        if not self._can_act_on_session(_target_sess, clicker_phone, clicker_tenant_id):
            routing_decision_total.labels(
                decision="button_target", result="denied_cross_user",
            ).inc()
            _log.warning(
                "routing.button_denied_cross_user",
                target_sid=str(target_sid)[:16],
                phone_suffix=(clicker_phone or "")[-6:],
                clicker_role=clicker_role,
            )
            if _audit_log:
                try:
                    _audit_log(
                        action="cross_user_session_action",
                        actor=clicker_phone,
                        target=target_sid,
                        details={"clicker_role": clicker_role,
                                 "session_owner_suffix": (_target_sess.get("phone") or "")[-6:],
                                 "result": "denied"},
                        status="denied",
                    )
                except Exception:
                    pass
            return None, ""  # silent — same as not found

        # Allowed. If the clicker isn't the session owner, audit the
        # legitimate cross-user action (super_admin / owner using their
        # escape hatch).
        if (_target_sess.get("phone") or "") != (clicker_phone or ""):
            if _audit_log:
                try:
                    _audit_log(
                        action="cross_user_session_action",
                        actor=clicker_phone,
                        target=target_sid,
                        details={"clicker_role": clicker_role,
                                 "session_owner_suffix": (_target_sess.get("phone") or "")[-6:],
                                 "result": "allowed"},
                        status="success",
                    )
                except Exception:
                    pass
            _log.info(
                "routing.button_target_allowed_cross_user",
                target_sid=str(target_sid)[:16],
                phone_suffix=(clicker_phone or "")[-6:],
                clicker_role=clicker_role,
            )
        else:
            _log.info(
                "routing.button_target_owner",
                target_sid=str(target_sid)[:16],
                phone_suffix=(clicker_phone or "")[-6:],
            )
        return _target_sess, None

    # ═════════════════════════════════════════════════════════════════
    # New message → generate spec → show approval
    # ═════════════════════════════════════════════════════════════════

    async def _handle_new_message(
        self, phone: str, text: str, channel: str, chat_id: str,
        tenant_id: str, workspace_id: str,
        prefetched_discovery: Optional[dict] = None,
    ) -> str:
        # 1. Create the session (state: intake).
        session = session_manager.create_session(
            phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
            channel=channel, chat_id=chat_id,
        )
        sid = session["id"]
        if _rscope.intake_running(session):   # an open intake of this thread: a follow-up, not a 2nd run
            return await _rscope.join_inflight(self, session, text, channel, chat_id)
        session_manager.add_message(sid, "user", text)
        _sa_deploy.stamp_intake_requester(session, phone=phone, channel=channel)  # write-once requester

        # Seed the persisted `[lang:xx]` tag on the fresh session (the
        # detector only writes it when a session ALREADY exists, so the
        # FIRST message otherwise has no cross-process language signal).
        session_manager.seed_session_lang_tag(sid, phone, text)   # /build has no detector run

        # Scope classification (2026-07-09) — persist brain's entity-scope
        # axis on session.data so discovery + spec_gen can branch on it.
        # Mutates `session` in place. See `_classify_and_persist_scope`.
        _classify_and_persist_scope(sid, text, session)
        _pa_reply = await _mw.run_prior_attempts_step(  # Phase 8 HARD repeat step (card / stop+ask)
            self, sid=sid, session=session, text=text, phone=phone, channel=channel, chat_id=chat_id,
            tenant_id=tenant_id, workspace_id=workspace_id, session_manager=session_manager)
        if _pa_reply is not None:
            return _pa_reply
        if await _rcx.ask(self, text=text, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id,
                          workspace_id=workspace_id, lang=session_manager.reply_lang(phone, tenant_id)):
            _rt._close_origin(sid, "superseded_by_extend_or_new_question")
            return ""
        if await __import__("v2.external_services.intake", fromlist=["_"]).ask(self, text=text, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id, workspace_id=workspace_id, lang=session_manager.reply_lang(phone, tenant_id)):  # sq-external: a named service found in code, never described -> ONE question
            _rt._close_origin(sid, "superseded_by_external_service_question")
            return ""
        if await __import__("v2.business_rules.io", fromlist=["_"]).ask(self, session_id=sid, text=text, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id, workspace_id=workspace_id, lang=session_manager.reply_lang(phone, tenant_id)):  # fix C: rules before planning; ONE open business decision -> ONE question
            _rt._close_origin(sid, "superseded_by_business_rule_question")
            return ""

        # ── Verbatim-spec contract (2026-07-12, spec_9c73c977) ──────────
        # When the customer PASTES literal code (≥2 explicit C# property
        # declarations), those identifiers+types are a LOCKED contract —
        # Squad may not rename them (isActive→active etc. broke the trainee
        # fields delivery). Extracted deterministically, persisted as
        # discovery_verbatim_identifiers so the planner injects it as law
        # and the post-exec check re-executes on any miss. Best-effort.
        try:
            from v2.verbatim_spec import (  # noqa: PLC0415
                extract_verbatim_identifiers,
            )
            _vb = extract_verbatim_identifiers(text)
            if _vb:
                session_manager.update(
                    sid, data={"discovery_verbatim_identifiers": _vb})
                _sd = session.setdefault("data", {})
                if isinstance(_sd, dict):
                    _sd["discovery_verbatim_identifiers"] = _vb
                _log.info("verbatim_spec.extracted", sid=sid[:12],
                          count=len(_vb),
                          names=[v["name"] for v in _vb][:8])
        except Exception as _vb_err:  # noqa: BLE001
            _log.warning("verbatim_spec.extract_failed", sid=sid[:12],
                         error=f"{type(_vb_err).__name__}: {str(_vb_err)[:120]}")

        # ── /build AN-XXXX path (2026-06-14) ────────────────────────────
        # When a saved analysis is replayed, its discovery_* keys are
        # passed in here. Seed them onto the fresh session so spec-gen's
        # `discovery=` filter (keys startswith "discovery_") picks them up,
        # and mark `discovery_prefetched` so the discovery phase below is
        # SKIPPED (no re-investigation). prefetched_discovery=None (the
        # default, every normal message) leaves behavior exactly as before.
        if prefetched_discovery:
            _seed = dict(prefetched_discovery)
            _seed["discovery_prefetched"] = True
            _seed["discovery_in_flight"] = False
            session_manager.update(sid, data=_seed)
            _fresh_seed = session_manager.get_session_by_id(sid)
            if _fresh_seed:
                session = _fresh_seed

        # 2. Resolve workspace projects.
        projects = self._get_user_projects(phone, tenant_id)
        if not projects:
            session_manager.close(sid, "failed")
            return _no_projects(phone, tenant_id)  # Phase 7 / 23: the real reason

        # 2.5 Detect language up front — used by Discovery and spec_generator below ("en" on a cache miss).
        _user_lang = session_manager.reply_lang(phone, tenant_id)
        if _empty := await __import__("v2.empty_repo", fromlist=["gate"]).gate(projects, text, tenant_id, _user_lang):
            session_manager.close(sid, "failed")   # a repo with no commit: tell the requester now (v2/empty_repo)
            return _empty

        # 2.7 Discovery phase (Slice 7): if enabled, a read-only Discovery pass first (named files, findings, a
        # proposed plan, clarifying questions) parks the session in STATE_AWAITING_DIALOGUE; spec generation runs
        # ONLY after the customer replies (`_handle_dialogue_reply`).
        #
        # Gated by SQ_DISCOVERY_ENABLED so we can roll back instantly
        # if the new flow misbehaves on prod. Skipped entirely when a
        # saved analysis was replayed (/build AN-XXXX) — its discovery is
        # already seeded above, so re-running would waste an LLM pass and
        # could drift from the analysis the customer approved.
        if self._discovery_enabled() and not prefetched_discovery:
            _discovery_handled = await self._run_discovery_phase(
                session=session, sid=sid,
                text=text, phone=phone, channel=channel, chat_id=chat_id,
                projects=projects, language=_user_lang,
                tenant_id=tenant_id, workspace_id=workspace_id,
            )
            if _discovery_handled:
                # Discovery sent the report and parked the session.
                # Return empty string so the dispatcher knows we
                # handled it silently (no double-reply).
                return ""

            # ── 2026-05-27 stale-session fix ────────────────────────
            # `_run_discovery_phase` writes its findings via
            # `session_manager.update(sid, data={...})`, which goes to
            # the DB but does NOT mutate the local `session` dict
            # threaded down from line 1328. Without this reload, every
            # downstream backstop (inventory-contradiction, duplicate-
            # work, routing-contradiction) AND the shadow validator
            # reads from an empty `session.get("data")` and silently
            # skips. Verified on spec_8bf2ecf81dcd4bde (S-QGQJ9T):
            # discovery DB row had affected=[V1, MainApp] but the
            # local session.data was {} when the orchestrator hit the
            # routing backstop guard `if _disc_affected and ...:`,
            # so the backstop never ran — frontend got dropped with
            # no regen attempt.
            _fresh = session_manager.get_session_by_id(sid)
            if _fresh:
                session = _fresh

        # ── 2.9 Repair-first fork (P4c, 2026-06-18) ─────────────────────
        # Discovery is done and its discovery_* keys are on the session.
        # When spec-repair is on, hand spec generation to the worker
        # (run_spec_gen → handle_spec_gen_job) so the validator↔LLM repair
        # loop can run multiple attempts without being killed by
        # V2_DISPATCH_TIMEOUT. The worker reads the same session (discovery
        # data + phone/channel) and either ships the approval card or asks
        # ONE grounded question — a raw validator string never reaches the
        # customer. Ack here so the user isn't left in silence while the
        # loop runs out-of-band; return "" so the dispatcher stays silent.
        #
        # Flag OFF (default) → fall straight through to the legacy
        # in-request path below, byte-for-byte unchanged. If the enqueue
        # itself raises, we also fall through (degrade to legacy, never drop
        # the message).
        try:
            from v2.validators import repair_enabled as _repair_enabled
            if _repair_enabled():
                # Mark in-flight BEFORE the enqueue await so a near-
                # simultaneous second message hits the in-flight guard
                # instead of enqueuing a duplicate loop. Setting it after the
                # await leaves a window where the session still reads its
                # pre-spec_generating state. The worker re-sets it on pickup
                # (idempotent); if the enqueue below fails we fall through to
                # the legacy path, which also runs in spec_generating.
                session_manager.update(sid, state="spec_generating")
                from job_queue.enqueue import enqueue_spec_gen
                await enqueue_spec_gen(sid, text, tenant_id)
                from v2 import progress_i18n as _progress  # noqa: PLC0415 — epic: the project's language
                _ack = _localize("spec_processing_ack", _progress.lang_for(phone=phone, fallback=_user_lang),
                                 "✅ Got it — drafting your plan now. I'll send it here "
                                 "shortly.")
                await self.wa_send(phone, _ack, channel, chat_id)
                _log.info("spec_repair.enqueued", sid=sid[:12])
                return ""
        except Exception as _enq_err:
            # Degrade to the legacy in-request path — never drop the task.
            _log.warning("spec_repair.enqueue_failed",
                         sid=sid[:12], error=str(_enq_err))

        # 3. Run spec generator on Sonnet-if-canary-else-default path.
        # The spec generator (Sonnet 4.5) measures 20-35s on long Arabic
        # UI-rebuild prompts. The Stage 2 ack from main.py already told
        # the user "received — processing"; we don't fire a duplicate
        # here. Instead we run generate_spec in a worker thread so the
        # event loop stays free, and a heartbeat task sends localized
        # progress messages every 10s / 25s / 40s. This way the user
        # never sits in silence.
        session_manager.update(sid, state="spec_generating")

        from v2.pipeline_log import spec_result, stage_done, stage_failed, stage_start
        stage_start("SPEC_GENERATION", session_id=sid[:12], projects=len(projects))

        try:
            from v2.agents.spec_generator import generate_spec
            from v2.spec import persist_spec_bundle
        except Exception as _imp_err:
            session_manager.close(sid, "failed")
            return f"Spec flow unavailable ({_imp_err}). Set LEGACY_ORCHESTRATORS=true to roll back."

        _requester_role = self._resolve_role(phone)
        proj_list = [
            {
                "id": pid,
                "name": (p or {}).get("name", pid),
                "repos": (p or {}).get("repos", {}),
                "domain_urls": list((p or {}).get("domain_urls") or []),
            }
            for pid, p in projects.items()
        ]

        # Detect the user's language so the spec (intent, todos,
        # acceptance criteria, reasoning) comes back natively in
        # Arabic / Turkish / etc. instead of English. As of
        # 2026-04-22 `text` arrives in the user's ORIGINAL language
        # (ingress translator removed — Sonnet 4.5 handles
        # multilingual natively). `_user_lang` comes from the
        # detection pass in main.py and is cached per phone.
        _user_lang = session_manager.reply_lang(phone, tenant_id)

        # Heartbeat task — fires progress beats while generate_spec runs
        # in the worker thread. Phase 1: 10s/25s/40s named beats. Phase 2:
        # continuous "still working" every 30s. Cancelled in the finally
        # below as soon as the spec returns so we don't fire stale beats
        # on top of the actual approval message.
        _hb_task = asyncio.create_task(
            self._progress_heartbeat(phone, channel, chat_id, _user_lang)
        )
        # Inject the atlas-grounded discovery report into the spec_gen
        # prompt when one is available. Discovery now runs as silent
        # internal grounding (see _run_discovery_phase) instead of as
        # a customer-facing gate; its findings + proposed plan + cited
        # files arrive here on session.data and steer spec_gen toward
        # the right files / project / language. Same enrichment shape
        # `_handle_dialogue_reply` used to apply post-confirm — kept
        # identical so spec quality doesn't regress when the customer
        # surface is removed.
        _disc_data = (session.get("data") or {})
        _disc_raw = (_disc_data.get("discovery_report_raw") or "").strip()
        _disc_warnings = (_disc_data.get("discovery_validator_warnings") or "").strip()
        _disc_affected = [
            str(p).strip() for p in (_disc_data.get("discovery_affected_project_ids") or [])
            if str(p).strip()
        ]
        if _disc_raw:
            spec_gen_message = (
                f"TASK:\n{text}\n\n"
                f"DISCOVERY_REPORT (atlas-grounded internal investigation — "
                f"use these findings; do NOT contradict them; the "
                f"affected_project_ids and findings[].file are "
                f"authoritative):\n{_disc_raw[:6000]}\n"
            )
            # Authoritative project-routing constraint. The raw report
            # already contains this, but the LLM has historically
            # ignored it (2026-05-15 incident: discovery routed "supervision
            # dashboard" to Student Portal, spec_gen still emitted
            # edit_project_ids=Admin Panel). Restate it as a hard rule
            # OUTSIDE the report body so the model cannot miss it, and
            # use the structured list (not free-form prose) so there is
            # no ambiguity.
            if _disc_affected:
                spec_gen_message += (
                    f"\nAUTHORITATIVE_AFFECTED_PROJECT_IDS "
                    f"(set by atlas-grounded discovery — every todo's "
                    f"`edit_project_ids` MUST be a subset of this list; "
                    f"do NOT route work to any other project):\n"
                    f"{_j.dumps(_disc_affected)}\n"
                )
            if _disc_warnings:
                spec_gen_message += (
                    f"\nNOTE: discovery had warnings — {_disc_warnings[:400]}\n"
                )
            # Current-state inventory — spec_gen MUST gap-diff todos
            # against it instead of treating the feature as greenfield.
            _disc_inv = _disc_data.get("discovery_component_inventory") or []
            if isinstance(_disc_inv, list) and _disc_inv:
                _inv_lines = [
                    f"  - [{_c.get('status', '?')}] {_c.get('component', '')}"
                    + (f" — {_c.get('notes', '')}" if _c.get("notes") else "")
                    for _c in _disc_inv if isinstance(_c, dict) and _c.get("component")
                ]
                if _inv_lines:
                    spec_gen_message += (
                        "\nCURRENT_STATE_INVENTORY (discovery's verdict on each "
                        "piece of the requested feature — GAP-DIFF your todos "
                        "against this: complete → NO todo, partial → COMPLETE "
                        "todo, broken → FIX todo, missing → CREATE todo. Never "
                        "emit a todo that re-creates code marked complete or "
                        "partial):\n"
                        + "\n".join(_inv_lines) + "\n"
                    )
        else:
            spec_gen_message = text

        # ── PR2a: discovery low-confidence signal (internal only) ────
        # When discovery RAN but could not firmly ground the request
        # (thin/empty findings, low empirical confidence), tell spec_gen
        # to stay conservative instead of fabricating a from-scratch
        # multi-todo build (the failure mode that produced 9 todos
        # against the wrong project from empty discovery).
        #
        # This NEVER messages the customer and NEVER blocks the flow —
        # spec_gen still runs and still returns a spec
        # (feedback_atlas_is_internal_grounding). It only shapes the
        # generator's behavior. Absent `discovery_confidence` means
        # discovery was disabled / didn't run — blind spec_gen is the
        # intended fallback there, so no signal is added.
        _disc_conf = _disc_data.get("discovery_confidence")
        if _disc_conf is not None:
            _disc_low = (
                float(_disc_conf) < 0.5
                or _disc_data.get("discovery_findings_count") == 0
            )
            if _disc_low:
                spec_gen_message += (
                    f"\n⚠ DISCOVERY GROUNDING IS LOW (confidence "
                    f"{float(_disc_conf):.2f}). Discovery could not firmly "
                    f"locate the code this request touches — its findings "
                    f"are thin or empty. DO NOT fabricate a from-scratch, "
                    f"multi-todo build. If the discovery report does not "
                    f"name concrete EXISTING files/projects for a piece of "
                    f"work, do not invent models/endpoints/components for "
                    f"it. Prefer a single todo that investigates and "
                    f"implements against the real codebase, or the "
                    f"smallest spec the evidence actually supports. A "
                    f"clean-looking wrong spec is worse than a small "
                    f"honest one.\n"
                )
                _log.warning(
                    "discovery.low_confidence_spec_gen",
                    sid=sid[:12],
                    confidence=float(_disc_conf),
                    findings=_disc_data.get("discovery_findings_count"),
                )

        # Lessons / spec library / workspace memory: built inside generate_spec
        # (v2/memory_wiring.apply_spec_gen_hints) for BOTH paths since Phase 8.

        # Live-log evidence (2026-08-10 activation): if diagnosis pulled the
        # project's connected server logs, inject the dominant error signals so
        # the generator localises the REAL runtime failure (the SCORM-class
        # payoff) instead of guessing — was captured to session but never read.
        try:
            _ll_sigs = (session.get("data") or {}).get("discovery_live_log_signals") or []
            if _ll_sigs:
                from v2.live_logs.diagnose import format_signals_block
                _llb = format_signals_block(_ll_sigs)
                if _llb:
                    spec_gen_message += "\n\n" + _llb + "\n"
        except Exception as _lle:  # noqa: BLE001
            _log.debug("live_log evidence inject skipped: %s", str(_lle)[:160])

        result: dict = {}
        # Watchdog (2026-05-27, observability-only): every 30s while
        # generate_spec is in the worker thread, log a server-side
        # heartbeat. Without this, a hang inside generate_spec leaves
        # NO log trace for minutes (session a788f9af: 17-min silence
        # between progress_heartbeat.started and user cancel). The
        # watchdog never modifies the LLM call, never cancels it,
        # never sends to the customer — purely a server log so ops can
        # see the spec_gen thread is still alive.
        async def _spec_gen_watchdog(_sid: str) -> None:
            _t0 = time.monotonic()
            try:
                while True:
                    await asyncio.sleep(30)
                    _log.info(
                        "spec_gen.in_flight",
                        session_id=_sid[:16],
                        elapsed_s=round(time.monotonic() - _t0, 1),
                    )
            except asyncio.CancelledError:
                # Normal path — to_thread completed and we cancelled
                # this. Swallow so the cancel doesn't bubble.
                raise

        _watchdog = asyncio.create_task(
            _spec_gen_watchdog(sid), name=f"spec_gen_watchdog_{sid[:8]}",
        )
        try:
            # Run synchronous spec generator in a thread so the event
            # loop stays free for heartbeat sends.
            # 2026-06-06 (B) — pass discovery data so spec_gen can
            # surface the structured API-boundaries hint at the TOP
            # of the user prompt (instead of relying on the model to
            # read it out of section-14a prose 700 lines down).
            _disc_for_gen = {
                k: v for k, v in (session.get("data") or {}).items()
                if k.startswith("discovery_")
            }
            result = await asyncio.to_thread(
                generate_spec,
                message=spec_gen_message,
                projects=proj_list,
                history=[],
                user_role=_requester_role,
                session_id=sid,
                phone=phone,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                user_language=_user_lang,
                discovery=_disc_for_gen or None,
            )
        except asyncio.CancelledError:
            stage_failed("SPEC_GENERATION", error="dispatch_timeout — cancelled by outer deadline")
            # Outer dispatch_timeout fired (main.py V2_DISPATCH_TIMEOUT).
            # The to_thread call gets cancelled; tell the user explicitly
            # so they're not left in the dark, then re-raise so the
            # outer handler logs it cleanly.
            _log.warning(
                "spec_gen.dispatch_cancelled",
                session_id=sid[:16],
                phone_suffix=(phone or "")[-6:],
            )
            try:
                _msg = _localize(
                    "error_spec_timeout", _user_lang,
                    "⏱️ This is taking longer than usual. Still trying — "
                    "if no result in a minute, send a shorter version.",
                )
                asyncio.create_task(self.wa_send(phone, _msg, channel, chat_id))
            except Exception:
                pass
            session_manager.close(sid, "failed")
            raise
        except Exception as _gx:
            stage_failed("SPEC_GENERATION", error=str(_gx))
            # Any other exception in spec gen — log + tell the user.
            _log.error(
                "spec_gen.crashed",
                session_id=sid[:16],
                phone_suffix=(phone or "")[-6:],
                error=str(_gx),
            )
            _irec = __import__("v2.intake_recovery", fromlist=["_"])
            if _irec.is_infra_error(_gx) and _irec.retry_on() and _irec.live_for_phone(phone):
                # pytest #14853 run 2: a DB restart is no failed request — main._intake_infra_retry tells the user it
                # is saved and runs it again with backoff (closing may itself fail while the DB is down); a background
                # caller (no live /message handler) keeps the old «try again» message below
                with contextlib.suppress(Exception):
                    session_manager.close(sid, "failed")
                raise
            # ── 2026-06-04 persist the failure cause ────────────────
            # Pre-fix this branch logged via structlog + pipeline_log
            # but never wrote to session.data, so when a customer
            # asked "why did my spec fail?" the answer was nowhere
            # in the DB. Persist BOTH the raw exception type+message
            # AND the i18n-classified error key so the admin lifecycle
            # page can render it without going to logs.
            try:
                _err_str = f"{type(_gx).__name__}: {str(_gx)[:300]}"
                _err_classified = _classify_spec_gen_error(_err_str)
                session_manager.update(sid, data={
                    "spec_gen_error": _err_str,
                    "spec_gen_error_classified": _err_classified,
                    "spec_gen_failed_at": __import__("datetime").datetime.now(
                        __import__("datetime").timezone.utc,
                    ).isoformat(),
                })
            except Exception as _persist_err:
                # Persistence failure must NOT block the customer
                # message — we still want them to see something.
                print(
                    f"[spec_orchestrator] failed to persist "
                    f"spec_gen_error to session: {_persist_err}",
                    flush=True,
                )
            try:
                # Use the classified key so the customer sees the
                # most actionable message (e.g. "AI is busy, retry
                # in a moment" for transient errors vs the generic
                # "send a shorter version" only when we truly don't
                # know what went wrong).
                _classified_key = "error_spec_failed"
                try:
                    _classified_key = _classify_spec_gen_error(str(_gx))
                except Exception:
                    pass
                _msg = _localize(
                    _classified_key, _user_lang,
                    "⚠️ Could not generate the spec. Please try again.",
                )
                asyncio.create_task(self.wa_send(phone, _msg, channel, chat_id))
            except Exception:
                pass
            session_manager.close(sid, "failed")
            return ""  # already notified — don't double-message
        finally:
            _hb_task.cancel()
            try:
                await _hb_task
            except (asyncio.CancelledError, Exception):
                pass
            # Cancel the observability watchdog — generate_spec returned
            # (or raised), so the 30s "in_flight" beats are no longer
            # useful. Pair the cancel with await to drain cleanly.
            _watchdog.cancel()
            try:
                await _watchdog
            except (asyncio.CancelledError, Exception):
                pass

        parsed = result.get("parsed") or {}

        # ── External-grounding research (knowledge-bound features) ──
        # Flag-gated (SQ_EXTERNAL_RESEARCH) + SHADOW-first. Env-checked BEFORE any
        # import so the default (off) is a literal no-op. Fire-and-forget so it
        # NEVER delays the customer's spec; run_research_shadow never raises and
        # only persists + logs in shadow (zero customer-message change). Total.
        try:
            if os.getenv("SQ_EXTERNAL_RESEARCH", "off").strip().lower() != "off":
                from v2.research.emit import run_research_shadow  # noqa: PLC0415
                _rh: list = []
                for _p in proj_list:
                    _rh += [str(u) for u in ((_p or {}).get("domain_urls") or [])]
                asyncio.create_task(run_research_shadow(
                    tenant_id=tenant_id, spec_ref=(parsed.get("ref_code") or sid),
                    request_text=text, draft=parsed, repo_hosts=_rh))
        except Exception:
            pass

        # ── Post-spec_gen backstops (shadow validator, inventory-
        # contradiction, duplicate-work + deterministic drop, routing-
        # contradiction). Extracted to `_apply_post_specgen_backstops`
        # so the post-discovery handler gets identical protection.
        # Returns (result, parsed) which may have been replaced by a
        # forced regenerate — rebind both.
        result, parsed = await self._apply_post_specgen_backstops(
            result=result, parsed=parsed, sid=sid,
            disc_data=_disc_data, disc_affected=_disc_affected,
            spec_gen_message=spec_gen_message,
            proj_list=proj_list,
            requester_role=_requester_role,
            phone=phone, tenant_id=tenant_id,
            workspace_id=workspace_id,
            user_language=_user_lang,
        )

        # HARD coverage gate (2026-06-17): refuse to ship a spec that
        # under-covers the scope discovery found. See _enforce_coverage_gate.
        result = self._enforce_coverage_gate(
            result=result, parsed=parsed, disc_data=_disc_data, sid=sid,
        )

        # SHADOW (2026-07-25): does the plan cover the customer's LITERAL ask?
        # The gate above checks discovery-INVENTORY coverage; it can pass while
        # the plan drifts from what was actually asked (spec_03240438: a
        # ticket-status bug became "settings api routes", frontend shipped
        # nothing). Measure request-vs-todos coverage; log-only until FP known.
        if result.get("ok"):
            self._shadow_intent_coverage(
                spec_gen_message=spec_gen_message, parsed=parsed,
                sid=sid, tenant_id=tenant_id,
                spec_id=(result.get("spec_id") or parsed.get("spec_id") or ""),
            )

        gen_err = "" if result.get("ok") else (result.get("error") or "unknown")
        if result.get("ok"):
            stage_done(
                "SPEC_GENERATION",
                model=result.get("model", ""),
                latency_ms=result.get("latency_ms", 0),
                in_tokens=result.get("in_tokens", 0),
                out_tokens=result.get("out_tokens", 0),
                scope=parsed.get("scope_hint", "?"),
                todos=len(parsed.get("todos") or []),
            )
        else:
            stage_failed("SPEC_GENERATION", error=gen_err, model=result.get("model", ""))
        # Notify on generator-reported failure (LLM error / parse error /
        # validation reject) — same surface as raised exception above.
        if not result.get("ok"):
            # ── Phase 2b: ambiguity escalation ──────────────────────────
            # spec_gen HALTED because the INPUT is unspeccable (the
            # spec_generation ambiguity gate in brain — chain_walker's
            # needs_clarification), NOT because the model failed. ASK the
            # user: open a grounded clarification session (reusing
            # discovery's own questions when present, else a localized
            # fallback) instead of a generic "couldn't build" error or a
            # dead empty spec. INERT unless spec-ambiguity-floor>0, so
            # this branch never fires in prod until enabled + watched.
            if result.get("needs_clarification"):
                # routefix point 5: the open target question, not another model.
                if await _rt.ask_if_open(self, sid, text, phone, channel, chat_id, tenant_id, workspace_id):
                    session_manager.close(sid, "cancelled")
                    return ""
                _amb_qs = list((_disc_data or {}).get("discovery_questions") or [])
                if not _amb_qs:
                    _amb_qs = [_localize(
                        "clarify_no_specific_change", _user_lang,
                        "🤔 I couldn't pin down a specific change to make from "
                        "that. Could you tell me what to build or fix, and where?",
                    )]
                _amb_emitted = False
                try:
                    _amb_emitted = await self._emit_grounded_clarification(
                        phone=phone, channel=channel, chat_id=chat_id,
                        tenant_id=tenant_id, workspace_id=workspace_id,
                        language=_user_lang, original_text=text,
                        questions=_amb_qs,
                        discovery_confidence=float(
                            (result.get("parsed") or {}).get("confidence") or 0.0
                        ),
                    )
                except Exception as _amb_err:
                    _log.warning(
                        "spec_gen.ambiguity_clarify_failed",
                        session_id=sid[:16], error=str(_amb_err)[:160],
                    )
                if _amb_emitted:
                    session_manager.close(sid, "failed")
                    return ""  # parked on a clarification session
                # Emit failed → fall through to the normal failure notice.
            # Surface the actionable reason (sentinel reason from the
            # spec_gen Python validator) when present. Fix-loud only
            # helps if the customer can SEE what to fix. Pull from
            # parsed.error first (sentinel format), fall back to
            # gen_err (raw LLM/parse error).
            sentinel_reason = ""
            try:
                sentinel_reason = ((parsed or {}).get("error") or "").strip()
            except Exception:
                pass
            display_reason = sentinel_reason or gen_err
            _log.warning(
                "spec_gen.returned_not_ok",
                session_id=sid[:16],
                phone_suffix=(phone or "")[-6:],
                error=(display_reason or "")[:200],
            )
            try:
                # 2026-05-23-late (post-Bug-1b correction): some spec_gen
                # paths pass the validator's raw error string (with
                # project IDs, validator keys, internal field names)
                # into _sentinel_spec(error=...). Showing those to the
                # customer violates [[feedback_acceptance_check_customer_facing]].
                # Run the reason through the sanitizer: if it's plain
                # prose (the low-confidence model question path), use
                # it; otherwise route to the localized classifier
                # message (which has clean prose for every bucket).
                if result.get("exhausted"):
                    # Phase 3b — Ch12 escalation: every model in the
                    # spec_generation chain was tried and all failed (real
                    # model/infra failures — NOT input-ambiguity, which is
                    # handled above, and NOT user-cancel). Be honest about
                    # the multi-model attempt + offer a concrete next step
                    # instead of a flat "try again".
                    _att_n = int(result.get("attempts") or 0)
                    _msg = _localize(
                        "error_spec_chain_exhausted", _user_lang,
                        f"⚠️ I tried {_att_n} different models and still couldn't "
                        "produce a confident spec for this — that's a Squad-side problem, "
                        "not your request. Nothing was changed, and it's logged "
                        "for review.",
                    )
                elif sentinel_reason and _sentinel_reason_is_customer_safe(sentinel_reason):
                    # Clean reason — use it. Pick prefix based on whether
                    # this is a clarification request vs a "couldn't build"
                    # failure (Example Bug 1c routing).
                    _prefix_key = (
                        "error_spec_needs_clarification"
                        if "low_confidence" in (gen_err or "").lower()
                        else "spec_failed_prefix"
                    )
                    prefix = _localize(
                        _prefix_key, _user_lang,
                        "⚠️ I couldn't build the spec. Reason:",
                    )
                    _msg = f"{prefix}\n\n{sentinel_reason}"
                elif sentinel_reason:
                    # Tech-leak detected — log the unsanitized reason
                    # for ops, send the customer the localized classifier
                    # message instead. The classifier knows the right
                    # bucket from gen_err (`schema invalid` →
                    # error_spec_schema_invalid, etc.).
                    _log.warning(
                        "spec_gen.sentinel_reason_sanitized",
                        session_id=sid[:16],
                        unsanitized_reason=sentinel_reason[:300],
                    )
                    _err_key = _classify_spec_gen_error(gen_err)
                    _msg = _localize(
                        _err_key, _user_lang,
                        "⚠️ Could not generate the spec. Please try again.",
                    )
                else:
                    # Classify gen_err so the customer sees an actionable
                    # message instead of the same generic "try again" for
                    # every failure mode (timeout vs unparseable vs
                    # schema-invalid vs throttled vs config issue).
                    _err_key = _classify_spec_gen_error(gen_err)
                    _msg = _localize(
                        _err_key, _user_lang,
                        "⚠️ Could not generate the spec. Please try again.",
                    )
                asyncio.create_task(self.wa_send(phone, _msg, channel, chat_id))
            except Exception:
                pass
            session_manager.close(sid, "failed")
            return ""  # already notified

        # Atlas-grounded project_ids enforcement (fix #4 + #5) — see
        # `_coerce_todos_to_discovery_projects` docstring.
        _coerce_todos_to_discovery_projects(parsed, _disc_affected, sid=sid, projects=projects)

        analysis_blob = {
            "intent": parsed.get("intent", ""),
            "per_project_analysis": parsed.get("per_project_analysis", {}),
            "reasoning": parsed.get("reasoning", ""),
            "confidence": parsed.get("confidence", 0.0),
            "llm_scope_hint": parsed.get("scope_hint", "unknown"),
            # Acceptance criteria the spec PROMISED but no todo covers —
            # persisted so the gap is QUERYABLE after the fact
            # (/api/admin/experiment/acceptance-gaps). Verified miss: the
            # dropped "attendance" criterion on spec_cd3272bbcd0c465b.
            # Measurement substrate: measure the FP rate (an orphaned
            # criterion may be satisfied by existing code) before flipping
            # any enforcing gate. Z1 (2026-07-21) adds the criterion→todo
            # map — coverage_honesty verifies it at finalize vs todo states.
            "acceptance_coverage_gaps": parsed.get("coverage_warnings") or [],
            "acceptance_coverage": parsed.get("acceptance_criteria_structured") or [],
            **_analysis_extras(parsed),   # dag + degraded marker: no specs column holds them (2026-09-06 audit)
        }

        # (The duplicate "Understanding your request..." ack was removed
        # in 8d8a6ff — Stage 2 already covers the "we got it" surface and
        # heartbeats cover the wait. Nothing to await here.)

        bundle = persist_spec_bundle(
            session_id=sid,
            user_message=text,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            phone=phone,
            channel=channel,
            analysis=analysis_blob,
            acceptance_criteria=parsed.get("acceptance_criteria", []),
            todos=parsed.get("todos", []),
            contracts=parsed.get("contracts", []),
            generator_model=result.get("model", ""),
            generator_provider=result.get("provider", ""),
            generator_tokens_in=int(result.get("in_tokens", 0) or 0),
            generator_tokens_out=int(result.get("out_tokens", 0) or 0),
            generator_latency_ms=int(result.get("latency_ms", 0) or 0),
            generator_error=gen_err,
        )
        if not bundle:
            session_manager.close(sid, "failed")
            return "Could not persist spec. Try again in a moment."

        spec = bundle["spec"]
        todos = bundle["todos"]
        spec_result(
            spec_id=spec["id"],
            intent=parsed.get("intent", ""),
            scope=parsed.get("scope_hint", "?"),
            todo_count=len(todos),
            todos=todos,
        )
        session_manager.update(sid, state="spec_pending_approval",
                               data={"spec_id": spec["id"]})

        # Human supervision (P2, shadow): spec ready for approval = the
        # assignment moment for tech_support openers. Pick + persist +
        # log only; fail-open, never raises. HUMAN_SUPERVISION_PLAN.md.
        from v2.supervision_wiring import assign_for_spec
        assign_for_spec(spec["id"], phone, tenant_id)
        # (Estimate shadow moved to persist_spec_bundle — 2026-07-22: this
        # site covered one of three approval transitions; 0 events in 7 days.)

        # 4. Render approval message. Projects dict is passed so the UI
        #    resolves project_ids into human names (the 2026-04-20
        #    complaint was that raw `proj_0a132aa24ec9` was displayed).
        if await _manual.close_if_all_manual(spec=spec, todos=todos, sid=sid, phone=phone, channel=channel, chat_id=chat_id, wa_send=self.wa_send, projects=projects, tenant_id=tenant_id):
            return ""
        from .spec_approval_ui import format_spec_approval_message
        _rq_note = await _requirements_note(spec, todos, lang=_user_lang)
        msg = format_spec_approval_message(
            spec, todos, session_id=sid, projects=projects,
            nontechnical=_opener_is_nontechnical(phone, tenant_id),
        )
        if _rq_note:
            msg = __import__("v2.requirements_coverage", fromlist=["_"]).place_note(msg, _rq_note)

        # ── 2026-06-02 low-confidence banner (renamed 2026-06-04) ──
        # spec_generator's bug-report bypass sets `low_atlas_grounding`
        # when it shipped a sub-threshold spec on a bug-report-shaped
        # message. The trigger is the model's self-rated confidence
        # falling below the gate; the CAUSE can be Atlas links still
        # backfilling OR the model just hedging on an unfamiliar code
        # area — we can't tell from here, so the banner now asks the
        # customer to verify the project + file picks instead of
        # asserting a specific cause. Founder rule
        # feedback_bug_reports_are_fixes: bug reports must produce a
        # spec, never a "clarify" loop.
        if result.get("low_atlas_grounding"):
            _banner = _localize(
                "low_atlas_grounding_banner", _user_lang,
                "⚠️ I'm not fully sure about which project and files "
                "this fix belongs in. The spec below is my best read "
                "of your bug report — please double-check the project "
                "+ files I picked before approving.",
            )
            msg = f"{_banner}\n\n{msg}"
        try:
            await self.wa_send(phone, msg, channel, chat_id)
            session_manager.mark_delivered(sid)
        except Exception as _send_err:
            print(f"[spec] approval send failed: {_send_err}", flush=True)
            return "Failed to send the spec. Reply 'retry' to regenerate."

        # Spec approval gate — always wait for the user to confirm.
        # pipeline-autoflow controls whether analyses→plans→execution
        # auto-chain after approval (no extra "approve analyses" / "approve
        # plans" prompts), NOT whether to skip the spec-level approval.
        # The user must ALWAYS read and approve the spec before work starts.
        return ""  # park here — _route_session handles the approval reply

    # ═════════════════════════════════════════════════════════════════
    # Discovery dialogue (Slice 7)
    # ═════════════════════════════════════════════════════════════════
    #
    # Discovery is the read-only pre-spec phase: agent reads the
    # customer's actual codebase, surfaces a grounded plan + open
    # questions, and parks the session in `spec_awaiting_dialogue`.
    # Spec generation runs ONLY after the customer's reply, with the
    # discovery report + their reply combined as context.
    #
    # The whole phase is guarded by SQ_DISCOVERY_ENABLED so we can
    # roll back instantly. Default flipped to ON (2026-06-18): canary-
    # verified and live in prod (SQ_DISCOVERY_ENABLED=true). Durable
    # default so the routing/coverage guardrails that depend on discovery
    # survive an env reset. Set the env var to "false" to roll back.

    def _discovery_enabled(self) -> bool:
        """Single switch for the entire discovery flow."""
        return os.getenv("SQ_DISCOVERY_ENABLED", "true").strip().lower() in {
            "1", "true", "yes", "on",
        }

    async def _run_discovery_phase(
        self,
        *,
        session: dict,
        sid: str,
        text: str,
        phone: str,
        channel: str,
        chat_id: str,
        projects: dict,
        language: str,
        tenant_id: str = "",
        workspace_id: str = "",
    ) -> bool:
        """Execute the Discovery phase. Returns True if discovery
        handled this message (sent a report, parked the session);
        False if discovery short-circuited (couldn't run / produced
        no actionable output) and the caller should fall through to
        the existing spec_gen flow."""
        try:
            from v2.agents.discovery import DiscoveryAgent
        except Exception as e:  # noqa: BLE001
            _log.warning("discovery.import_failed", error=str(e)[:200])
            return False
        await _request_status.mark(sid, _request_status.UNDERSTANDING)  # 🔍 on the customer's msg
        # ── Pre-discovery atlas freshness (2026-05-27): the atlas_freshness
        # gate already runs at spec_pipeline_v2 before TODO EXECUTION, but that's downstream of discovery.
        # Discovery reads atlas to build its component_inventory; if
        # atlas hasn't re-indexed a recently-merged PR, discovery
        # builds INVENTORY ON STALE DATA — marking the just-completed
        # work as `missing` → spec_gen creates todos that re-build it.
        # (Root cause of the 2026-05-27 CRM-spec duplicate-work
        # incident, beyond what the duplicate-work backstop catches.)
        #
        # Run the same gate here, BEFORE discovery, so the inventory
        # is grounded on fresh atlas. The downstream call in
        # spec_pipeline_v2 then hits the per-session cache and
        # returns instantly. Fail-open: never block discovery on a
        # gate crash — better stale inventory than no spec at all.
        try:
            from v2.atlas_freshness import (  # noqa: PLC0415
                ensure_projects_fresh,
            )
            from v2.atlas_freshness import (
                is_enabled as _atlas_freshness_enabled,
            )
            if _atlas_freshness_enabled() and projects:
                _disc_fresh = await ensure_projects_fresh(
                    project_ids=list(projects.keys()),
                    all_projects=projects,
                    session=session,
                    wa_send=self.wa_send,
                )
                _log.info(
                    "discovery.atlas_freshness_gate",
                    sid=sid[:12],
                    projects=len(projects),
                    results=_disc_fresh,
                )
        except Exception as _afg_err:  # noqa: BLE001
            _log.warning(
                "discovery.atlas_freshness_gate_failed",
                sid=sid[:12],
                error=f"{type(_afg_err).__name__}: {str(_afg_err)[:200]}",
            )

        # 2026-12-22 (pytest #14853 trial: planned on 42/317 indexed files): a large repo's
        # FIRST index finishes (or reaches 90 %) before discovery; the customer sees the count.
        from v2 import first_index_gate as _fig  # noqa: PLC0415
        await _fig.wait_for_first_index(projects, lambda m: self.wa_send(phone, m, channel, chat_id), lang=language)
        # Build the project list in the shape DiscoveryAgent expects.
        # tenant_id + workspace_id are now carried (Phase 5) so the
        # agent can build atlas tools alongside per-project local tools.
        proj_list = [
            {
                "id": pid,
                "name": (p or {}).get("name", pid),
                "repos": (p or {}).get("repos", {}),
                "domain_urls": list((p or {}).get("domain_urls") or []),
                "tenant_id": (p or {}).get("tenant_id", "") or "",
                "workspace_id": (p or {}).get("workspace_id", "") or "",
            }
            for pid, p in projects.items()
        ]

        # P3 (live-verify): baseline the live symptom pre-fix (no-op unless
        # live-verify on). Offloaded; best-effort — never blocks discovery.
        try:
            await asyncio.to_thread(_capture_live_baseline, session, sid, proj_list)
        except Exception as _clb:  # noqa: BLE001
            _log.debug("live_verify.baseline_offload_failed", error=type(_clb).__name__)

        # Heartbeat sender — closes over phone/channel/chat_id so the
        # agent doesn't need to know about WhatsApp internals.
        async def _send_heartbeat(beat: str) -> None:
            try:
                await self.wa_send(phone, beat, channel, chat_id)
            except Exception as _hb_err:
                _log.warning(
                    "discovery.heartbeat_send_failed",
                    error=str(_hb_err)[:120],
                )

        # Pull github token (used by some read tools that hit the
        # GitHub API). Same path as analyzer / executor — tenant_id
        # scoped so each tenant's GitHub App installation token is
        # used (not the global PAT, which can be missing or scoped to
        # a different account → "Repository not found" on private
        # repos). Previous code imported `agent.tokens` which didn't
        # exist — discovery has been running on an empty token since
        # the dead import landed, silently degrading any tool that
        # required auth.
        try:
            from identity.github_token import get_github_token
            github_token = (
                get_github_token(tenant_id) if tenant_id
                else (get_github_token() or "")  # noqa: empty-tenant-token
            )
            github_token = github_token or ""
        except Exception:
            github_token = ""

        # Resolve caller identity for the prompt. The model needs to
        # know who is asking — owner vs feature_enabler vs reviewer
        # changes how aggressive the proposal can be, and the name
        # makes follow-up messaging less robotic.
        _user_name = ""
        _user_role = ""
        try:
            from identity.resolver import get_user as _gu
            _u = _gu(phone) or {}
            _user_name = _u.get("name", "") or ""
            _user_role = (_u.get("role") or "").lower()
        except Exception:
            pass

        # The new package's DiscoveryAgent enforces workspace
        # boundaries via the tool gateway + the report validator —
        # tenant_id / workspace_id aren't constructor args anymore
        # because the gateway operates on the project list directly.
        # `caller` is the human-readable identity for the system
        # prompt's caller line.
        _caller = ""
        if _user_name and _user_role:
            _caller = f"{_user_name} ({_user_role})"
        elif _user_name:
            _caller = _user_name

        # Bug-localization bias — pass scope_class only when it's a
        # confidence-gated "bug" (see `_effective_bug_scope`). For every
        # other scope ("", feature, task, unknown, low-confidence bug) we
        # pass "" so discovery keeps today's broad multi-project behavior.
        _bug_scope = _effective_bug_scope(session)
        agent = DiscoveryAgent(
            message=text,
            projects=proj_list,
            language=language,
            send_heartbeat=_send_heartbeat,
            github_token=github_token,
            caller=_caller,
            scope_class=_bug_scope,
        )
        if _bug_scope == "bug":
            _log.info("discovery.bug_localization_bias", sid=sid[:12])

        # Mark in-flight on session.data only — DO NOT change session
        # state. Discovery is internal grounding for spec_gen; the
        # customer-facing flow is unchanged (message → spec → todos →
        # milestones for approval). The prior render-to-user + park-
        # in-spec_awaiting_dialogue design (commit 56ebbdb) violated
        # `feedback_acceptance_check_customer_facing.md` (file paths,
        # raw SQL, line numbers shown to customers) and added a
        # confirmation round-trip the customer never asked for.
        # Atlas was wired in to make spec_gen smarter, not to add a
        # wall in front of it.
        session_manager.update(
            sid,
            data={
                "discovery_in_flight": True,
                "discovery_message": text,
                "discovery_started_at": time.time(),
            },
        )

        # Wall-clock bound (2026-07-05 audit): a hung provider on discovery
        # must NOT park the session in `intake` for hours — that's the #1
        # zombie class, and `intake` was invisible to the stale sweep. On
        # timeout, degrade to spec-gen (which re-grounds against atlas anyway)
        # rather than hang. Env-tunable, default 7 min.
        try:
            report = await asyncio.wait_for(
                __import__("v2.followup_pr_reads", fromlist=["_"]).scoped(agent.run(), session, list(projects or {}), sid=sid, where="discovery"),  # F2
                timeout=int(os.getenv("DISCOVERY_TIMEOUT_S", "420")),
            )
        except asyncio.TimeoutError:
            _log.warning("discovery.timeout", sid=sid[:12])
            session_manager.update(sid, data={"discovery_in_flight": False})
            return False  # advance to spec-gen with no discovery (tolerated)

        # Single exit path: persist whatever discovery produced on
        # session.data and return False so the caller advances to the
        # existing spec_gen path. Never wa_send the report. Never park
        # the session waiting for a customer reply. The data shape is
        # preserved (discovery_report_raw / discovery_summary / etc.)
        # so the existing main-path enrichment block at line ~1115+
        # picks it up unchanged.
        grounded = bool(
            (report.findings and len(report.findings) > 0)
            or (report.plan and len(report.plan) > 0)
            or report.summary
        )
        if not report.ok:
            if grounded:
                _log.warning(
                    "discovery.partial_report_internal",
                    sid=sid[:12], error=report.error[:200],
                    findings=len(report.findings),
                    plan_steps=len(report.plan),
                )
            else:
                _log.warning(
                    "discovery.empty_report",
                    sid=sid[:12], error=report.error[:200],
                )
        if _dout.is_provider_outage(report):  # 2026-10-20: every model failed for provider reasons
            return await _dout.handle_provider_outage(self, sid, text, phone, channel, chat_id, report)
        # Persist the structured affected_project_ids set alongside the
        # raw report. spec_gen uses this as an AUTHORITATIVE constraint
        # on todos[*].edit_project_ids (2026-05-16 fix #4) — atlas-grounded
        # discovery knows which projects actually own the change; the
        # spec-generator LLM does not (and historically routed
        # "supervision dashboard" to Admin Panel when atlas correctly
        # placed it in Student Portal supervision-v2). Sorted for stable
        # JSONB-merge behavior (deep-merge replaces lists wholesale).
        _affected_sorted = sorted(report.affected_project_ids or set())
        # 2026-05-23: persist the ACTUAL question text (not just count)
        # so the grounded-clarification branch below can re-use them and
        # ops can audit what discovery asked. Sanitized — see
        # _customer_safe_question for the rules.
        _disc_questions_text = [
            q for q in (
                _customer_safe_question(getattr(qq, "text", "") or "")
                for qq in (report.questions or [])
            ) if q
        ]
        from v2.validators.coverage_graph import ensure_inventory_ids as _ensure_inventory_ids  # noqa: PLC0415
        session_manager.update(
            sid,
            data={
                "discovery_in_flight": False,
                "discovery_report_raw": report.raw_text or "",
                "discovery_summary": report.summary or "",
                "discovery_affected_project_ids": _affected_sorted,
                "discovery_plan_count": len(report.plan or []),
                "discovery_questions_count": len(report.questions or []),
                "discovery_questions": _disc_questions_text,
                "discovery_findings_count": len(report.findings or []),
                # Per-piece current-state verdicts — spec_gen gap-diffs
                # its todos against these (the desired-minus-current
                # spec model). `evidence` (the files proving each verdict)
                # is persisted too — no longer dropped: the coverage
                # validator uses it to deterministically credit an
                # uncovered gap whose files are subsumed by a covered
                # sibling todo on the SAME code path (guarded by token
                # affinity + status compatibility). The glossary hint
                # already reads these evidence basenames. Each item gets a
                # system-owned id (inv_001 …) that spec-gen `covers` and the
                # coverage gate key on (2026-09-15, coverage_graph).
                "discovery_component_inventory": _ensure_inventory_ids([
                    {"component": c.component, "status": c.status,
                     "notes": c.notes, "evidence": list(c.evidence or []),
                     "project_id": getattr(c, "project_id", "") or ""}
                    for c in (report.component_inventory or [])
                ]),
                # Empirical confidence (report_validator computes it from
                # what the agent actually read). spec_gen reads this as
                # an INTERNAL low-grounding signal — see PR2a in the
                # spec-gen context block. Never customer-facing.
                "discovery_confidence": round(float(report.confidence or 0.0), 2),
                "discovery_finished_at": time.time(),
                "discovery_validator_warnings": (report.error or "")[:400],
            },
        )

        if await _rt.after_discovery(self, sid=sid, report=report, text=text, projects=projects, phone=phone,
                                     channel=channel, chat_id=chat_id, tenant_id=tenant_id, workspace_id=workspace_id):
            return True  # routefix: parked on the ONE target question (explicit name pins; see v2/route_target.py)
        # ── 2026-05-23 (clar_5abca1f4 incident): only surface questions
        # discovery itself grounded; never the cold pre-discovery gate.
        _needs_clar = self._discovery_under_grounded(report)
        _no_gap = self._request_has_no_actionable_gap(report)
        # Build the question set: prefer discovery's own grounded questions;
        # for the no-gap case with none, a grounded fallback (2026-06-22).
        _clar_questions = list(_disc_questions_text)
        # 2026-10-15 (Example clar_8aa9d500: "in the control panel, trainer card,
        # ADD a new English-name field" → asked "which page/screen/diploma?"): an
        # UNDER-GROUNDED report on an ADDITIVE request is EXPECTED — discovery
        # cannot localise a field/endpoint/page that does NOT EXIST YET. Asking
        # the customer to "point me at the page" is exactly backwards for a
        # net-new build; the net-new scaffold path (#610-#612) builds it. So never
        # SYNTHESISE the "locate it" fallback for an additive request — let it flow
        # to spec_gen. (Discovery's OWN grounded questions, if any, still surface;
        # the no-gap "which existing one?" case is untouched.)
        _is_additive = _dout.is_additive_todo(text)
        if not _clar_questions and not _dout.suppress_clarify(report, sid) and (  # LLM-call failure ≠ localisation miss
            _no_gap or (_needs_clar and not _is_additive)
        ):
            # ── WIRED graphify grounding ──────────
            # Before falling back to the canned "فينك تحددلي الصفحة؟", localize the
            # request in the project's code graph (deterministic AST, file:line). A
            # pilot grounded 3/3 of the exact failures this fallback masks. BOUNDED:
            # runs ONLY here, on the already-ungrounded path — it can only RESCUE a
            # canned-ask case, never harm a grounded one. Any failure (no graphify
            # CLI yet, build timeout, no hit) → the canned fallback fires unchanged.
            _gfy = await self._graphify_localize(text, projects)
            _gq = ""
            if _gfy.get("grounded"):
                # filter-safe check BEFORE use: the grounded reply must survive
                # _emit_grounded_clarification's drop (file-path pattern / 300 cap),
                # else the ungrounded path would proceed BLIND to spec_gen (the
                # 2026-09-29 regression). If it wouldn't survive → canned fallback.
                _cand = self._graphify_grounded_question(
                    _gfy.get("hits") or [], self._user_lang_for(phone))
                if _customer_safe_question(_cand):
                    _gq = _cand
            if _gq:
                _clar_questions = [_gq]
                _log.info("graphify.grounded_clarification", sid=sid[:12],
                          n_hits=len(_gfy.get("hits") or []), terms=(_gfy.get("terms") or [])[:6])
            else:
                if _gfy.get("grounded"):  # shadow mode, or unsafe question → log, don't use
                    _log.info("graphify.grounded_shadow", sid=sid[:12],
                              mode="on", n_hits=len(_gfy.get("hits") or []))
                _clar_questions = self._fallback_clarification_questions(
                    report, self._user_lang_for(phone),
                )
        # 2026-07-03 (founder: "ليش صاير يسأل كتير"): an all-complete
        # inventory alone is NOT a reason to interrogate the customer —
        # bug reports legitimately map onto existing components (clar_89b
        # asked about the Tamara return-page FIX at confidence 0.85).
        # Ask only when the report is ALSO weak; a confident all-complete
        # proceeds to spec_gen, whose duplicate-guard (#79) answers
        # "already built, pending merge" honestly when that's the truth.
        _weak = float(getattr(report, "confidence", 0.0) or 0.0) < 0.7
        if (_needs_clar or (_no_gap and _weak) or self._has_material_open_questions(_clar_questions)) and _clar_questions:
            _emitted = await self._emit_grounded_clarification(
                phone=phone, channel=channel, chat_id=chat_id,
                tenant_id=tenant_id, workspace_id=workspace_id,
                language=self._user_lang_for(phone),
                original_text=_rscope.with_followups(sid, text),
                questions=_clar_questions,
                discovery_confidence=float(report.confidence or 0.0),
            )
            if _emitted:
                # The clarification session OWNS this conversation now —
                # the origin intake session must not linger as a second
                # open session in the panel (2026-07-02 evening: a Stripe
                # task left 426129e0 + clar_525… both visible; only the
                # ambiguity path closed its origin, this path didn't).
                try:
                    session_manager.close(sid, "cancelled")
                    _rscope.cancel_open_specs(sid, "superseded_by_clarification")
                    print(f"[clarify] origin session {sid[:12]} superseded "
                          f"by its clarification session", flush=True)
                except Exception as _sc_err:  # noqa: BLE001
                    print(f"[clarify] origin close failed (non-fatal): "
                          f"{_sc_err}", flush=True)
                return True  # parked — orchestrator will return "" to dispatcher

        # ── Bug-diagnosis pass (2026-07-09) ─────────────────────────────
        # For a confidence-gated scope=bug, LOCALIZE the defect (root
        # cause + minimal fix target) from the customer's failure signal
        # BEFORE spec_gen builds. Persists `discovery_root_cause` on the
        # session so spec_gen frames the minimal fix at that location
        # instead of over-scoping to a rebuild (coupon incident 8a50d8f7).
        # Best-effort + gated: no signal / low confidence / non-bug →
        # emits nothing → the pipeline is byte-for-byte unchanged.
        await self._run_bug_diagnosis(
            sid=sid, text=text, session=session, proj_list=proj_list,
            tenant_id=tenant_id, github_token=github_token,
            discovery_summary=report.summary or "",
        )

        # Otherwise fall through to spec_gen. Even an empty report is
        # acceptable — spec_gen runs blind in that case (same as the
        # SQ_DISCOVERY_ENABLED=false code path).
        return False

    async def _run_bug_diagnosis(
        self,
        *,
        sid: str,
        text: str,
        session: dict,
        proj_list: list[dict],
        tenant_id: str,
        github_token: str,
        discovery_summary: str,
    ) -> None:
        """Thin call site for the bug-diagnosis pass. All the logic lives
        in `v2/agents/diagnosis`; this just gates, invokes, and persists
        the result onto `session.data` under `discovery_root_cause` so it
        rides the existing session→spec_gen channel with no call-site
        churn. Never raises — any failure leaves no root_cause (no bias)."""
        try:
            from v2.agents.diagnosis import diagnose, root_cause_gate_open
            _data = session.get("data") or {}
            if not root_cause_gate_open(_data):
                return
            # Capture the extracted FailureSignal via the mutable sink so
            # the finalize reproduce-verify gate can anchor a red→green
            # test on the EXACT symptom (endpoint/error/expected) without
            # re-running extraction. Present even when rc is None.
            _signal_sink: list = []
            _concl_sink: list = []   # no-defect finding prose (2026-10-21)
            rc = await __import__("v2.followup_pr_reads", fromlist=["_"]).scoped(diagnose(  # F2: same-PR follow-up → diagnosis reads the PR head
                message=text,
                projects=proj_list,
                session_data=_data,
                github_token=github_token,
                tenant_id=tenant_id,
                discovery_summary=discovery_summary,
                signal_out=_signal_sink,
                conclusion_out=_concl_sink,
            ), session, [p.get("id") or "" for p in proj_list or []], sid=sid, where="diagnosis")
            # Persist the symptom anchor independently of the root_cause
            # (a signal can be actionable even when static localization
            # stayed low-confidence). Rides the same session→spec channel.
            if _signal_sink:
                try:
                    _sig_dict = _signal_sink[0].to_dict()
                    if _signal_sink[0].is_actionable():
                        session_manager.update(
                            sid, data={"discovery_failure_signal": _sig_dict})
                        session["data"] = {
                            **(session.get("data") or {}),
                            "discovery_failure_signal": _sig_dict,
                        }
                except Exception as _sig_err:  # noqa: BLE001
                    _log.debug(
                        "diagnosis.signal_persist_failed",
                        sid=sid[:12],
                        error=f"{type(_sig_err).__name__}",
                    )
            # ACTIVE (P3, live-logs): pull the connected project's LIVE logs
            # around the failure and attach the dominant error signals, gated by
            # live-logs. These signals are now READ back into spec-gen (see
            # format_signals_block injection above) so the fix localises the REAL
            # runtime failure — the exact server-log signal ("Session not found")
            # that had to be read by hand for SCORM. Offloaded; never blocks.
            try:
                from v2.live_logs.diagnose import pull_log_signals  # noqa: PLC0415
                from v2.live_logs.resolve import live_logs_enabled  # noqa: PLC0415
                if live_logs_enabled() and _signal_sink:
                    import time as _t_ll  # noqa: PLC0415
                    _ll = await asyncio.to_thread(
                        pull_log_signals, projects=proj_list,
                        signal=_signal_sink[0].to_dict(),
                        now_ms=int(_t_ll.time() * 1000))
                    if _ll:
                        _log.info("live_logs.diagnosis_signals", sid=sid[:12],
                                  projects=len(_ll),
                                  total=sum(len(o["signals"]) for o in _ll))
                        session_manager.update(
                            sid, data={"discovery_live_log_signals": _ll})
                        session["data"] = {**(session.get("data") or {}),
                                           "discovery_live_log_signals": _ll}
            except Exception as _ll_err:  # noqa: BLE001
                _log.debug("live_logs.diagnosis_shadow_failed",
                           error=f"{type(_ll_err).__name__}")
            if rc is None:
                from v2.orchestration.spec_gen_reject import persist_diagnosis_conclusion  # noqa: PLC0415
                persist_diagnosis_conclusion(session_manager, sid, session, _concl_sink)
                return
            _rc_dict = rc.to_dict()
            _diag = {
                "discovery_root_cause": _rc_dict,
                # Extension-point marker for a later "actually run it"
                # layer — "static" today (localized, not reproduced).
                "discovery_root_cause_source": rc.source,
            }
            session_manager.update(sid, data=_diag)
            session["data"] = {**(session.get("data") or {}), **_diag}
            _log.info(
                "diagnosis.persisted",
                sid=sid[:12],
                file=str(_rc_dict.get("file") or "")[:200],
                line=_rc_dict.get("line"),
                confidence=_rc_dict.get("confidence"),
            )
        except Exception as _diag_err:  # noqa: BLE001
            _log.warning(
                "diagnosis.orchestrator_hook_failed",
                sid=sid[:12],
                error=f"{type(_diag_err).__name__}: {str(_diag_err)[:200]}",
            )

    @staticmethod
    def _has_material_open_questions(questions) -> bool:
        """2026-09-27 (founder: "ليه ما بعت الاسئلة"): a CONFIDENT discovery
        report can still carry genuinely blocking product-fork questions that
        spec_gen then silently GUESSES on — building on an unconfirmed assumption
        and failing a milestone downstream (spec_ff0173…: 3 grounded questions at
        confidence 1.0, scope unknown → the "alert on payment/renewal failure"
        milestone looped empty 22× → stall-failed, and the Stripe core shipped on
        an unconfirmed platform-vs-per-academy account guess). The pre-2026-07-03
        bet ("spec_gen will surface it from THAT layer") only holds when spec_gen
        is UNSURE; a confident-but-wrong guess never trips its low-confidence gate.

        So ALSO ask when discovery grounded MULTIPLE (>=2) material forks. ONE
        incidental question on a confident report still stays internal — preserves
        the 2026-07-03 "ليش صاير يسأل كتير" fix. Only sanitized, non-empty
        questions count. Pure.."""
        return len([q for q in (questions or []) if q and str(q).strip()]) >= 2

    def _discovery_under_grounded(self, report) -> bool:
        """True when discovery's report doesn't have enough grounding to
        feed spec_gen reliably. Conservative: only flag when the model's
        OWN confidence is below 0.7 AND there's nothing concrete (no
        findings, no plan steps) for spec_gen to lean on. A high-
        confidence report with one open clarification stays internal —
        spec_gen will either succeed or hit its own low-confidence gate
        (per Bug 1c) and surface a grounded question from THAT layer."""
        try:
            conf = float(getattr(report, "confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        has_findings = bool(getattr(report, "findings", None))
        has_plan = bool(getattr(report, "plan", None))
        if conf < 0.7 and not has_findings and not has_plan:
            return True
        # Explicit failure with no grounding: discovery raised internally
        # but persisted partial state. Don't blindly proceed to spec_gen.
        if getattr(report, "error", "") and not has_findings and not has_plan:
            return True
        return False

    def _request_has_no_actionable_gap(self, report) -> bool:
        """True when discovery fully grounded the request but found NOTHING
        actionable — every inventoried component is already `complete` and
        there is no plan, so spec_gen is GUARANTEED to emit 0 todos. Catches
        the 2026-06-22 'canceled' class: a bare/ambiguous request that maps
        only to already-implemented concepts. Without this, spec_gen burns
        the full model chain (~8 min / 4 reasoning attempts) just to confirm
        there is nothing to build, then returns an empty spec.

        Deliberately STRICT (all-complete AND no-plan) to avoid false-positive
        bails on real work — a single missing/partial/broken piece, or any
        plan step, means there IS a todo to generate, so we proceed.
        Kill switch: SQ_ACTIONABILITY_BAIL=off.
        """
        if os.getenv("SQ_ACTIONABILITY_BAIL", "on").strip().lower() == "off":
            return False
        inv = list(getattr(report, "component_inventory", None) or [])
        if not inv:
            return False
        if (getattr(report, "plan", None) or []):
            return False
        return all(getattr(c, "status", "") == "complete" for c in inv)

    def _fallback_clarification_questions(self, report, language: str) -> list[str]:
        """A grounded fallback question for two "discovery asked nothing" cases:

        * no-actionable-gap — every inventoried component is already complete;
          ask which one the customer means (grounded in the surfaced names).
        * under-grounded / empty — discovery produced no findings/plan at all
          (2026-09-29, Aya's cert bug): the request is usually CLEAR, discovery
          just couldn't localise it in the code, so ask the customer to point
          at the page/flow rather than "describe what to build".

        Grounded in what discovery surfaced — never a cold pre-discovery prompt."""
        names = [
            getattr(c, "component", "") or ""
            for c in (getattr(report, "component_inventory", None) or [])
        ]
        names = [n for n in names if n][:4]
        _ungrounded = not (
            getattr(report, "findings", None) or getattr(report, "plan", None)
        )
        if _ungrounded and not names and _dout.suppress_clarify(report):
            return []  # 2026-10-20: the LLM/provider CALL failed — the request was clear
        if language == "ar":
            joined = "، ".join(names)
            if names:
                return [f"طلبك بيطابق أشياء موجودة فعلاً ({joined})، وما لقيت تغيير محدّد أعمله. شو بدك بالضبط — وعلى أي وحدة منهن؟"]
            if _ungrounded:
                return ["فهمت طلبك بس ما قدرت أحدّد بالكود بالضبط وين المشكلة/التغيير المطلوب. فينك تحددلي الصفحة أو الشاشة، وخطوات تظهر فيها المشكلة (مثال: أي دبلوم أو دورة)؟"]
            return ["ما قدرت أحدّد شو التغيير المطلوب. ممكن توصّف شو بدك نبني أو نصلّح، ووين؟"]
        joined = ", ".join(names)
        if names:
            return [f"Your request maps to things that already exist ({joined}), and I couldn't find a specific change to make. What would you like me to do — and to which one?"]
        if _ungrounded:
            return ["I understood your request but couldn't pinpoint exactly where in the code this happens. Could you point me at the page/screen and the steps that trigger it (e.g. which diploma or course)?"]
        return ["I couldn't tell what change you'd like from that. Could you describe what to build or fix, and where?"]

    def _grounding_call_llm(self):
        """Async wrapper over the sync brain call — turns the (Arabic) request into
        English code-search terms for graphify. Returns the parsed {terms:[...]} dict
        (or {} on failure → graphify_discovery falls back to the request's own tokens)."""
        async def _c(system: str, user: str):
            import asyncio  # noqa: PLC0415

            def _run():
                # model resolution (DB-backed) + the LLM call both off the event loop
                from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
                from v2.brain import _llm_structured_call  # noqa: PLC0415
                _m, _ = _get_litellm_model("validation")
                return _llm_structured_call(
                    system_prompt=system, user_prompt=user,
                    task_type="metadata", max_tokens=model_out_limit(_m),
                )
            r = await asyncio.to_thread(_run)
            return (r or {}).get("parsed") or {}
        return _c

    def _resolve_cloned_repo_paths(self, projects: dict) -> list:
        """SYNC (run via to_thread): local paths of ALREADY-CLONED repos only — never
        clone inline on a chat turn (fable R4: cloning + building on the live turn can
        block for minutes). If a repo isn't warm yet, skip it → canned fallback."""
        from identity.github_token import get_github_token  # noqa: PLC0415
        from v2.graph_store import graphs_for  # noqa: PLC0415 — stored graphs first (2026-10-29)
        from workspace.local_repo import get_manager  # noqa: PLC0415
        paths = graphs_for(list(projects or {}))
        for pid, p in (projects or {}).items():
            repos = (p or {}).get("repos") or {}
            if not repos:
                continue
            _tid = (p or {}).get("tenant_id", "") or ""
            try:
                _tok = get_github_token(_tid) if _tid else (get_github_token() or "")  # noqa: empty-tenant-token
                mgr = get_manager(pid, repos, _tok, tenant_id=_tid)
            except Exception as _me:  # noqa: BLE001
                _log.debug("graphify_mgr_skip", pid=str(pid)[:12], error=type(_me).__name__)
                continue
            for alias in repos:
                try:
                    if not mgr.is_cloned(alias):
                        continue  # never clone inline on a chat turn
                    # _get_repo_path is a PURE local path — no pull/fetch/reset (fable R4:
                    # ensure_repo pulls when stale → git network ops with a 900s deadline
                    # on the live turn). Stored graphs (v2/graph_store) come first anyway.
                    rp = mgr._get_repo_path(alias)
                    if rp and os.path.isdir(str(rp)):
                        paths.append(str(rp))
                except Exception as _re:  # noqa: BLE001
                    _log.debug("graphify_repo_skip", alias=str(alias)[:40], error=type(_re).__name__)
                    continue
        return paths

    async def _graphify_localize(self, text: str, projects: dict) -> dict:
        """Best-effort: localize `text` across the routed projects' ALREADY-CLONED
        repos via graphify. Everything blocking (repo resolution, graph build, graph
        load) runs OFF the event loop, under an overall time budget. Never raises → {}
        on any failure/timeout (caller falls to the canned clarification)."""
        try:
            import asyncio  # noqa: PLC0415

            from v2.graphify_discovery import ground_request  # noqa: PLC0415
            repo_paths = await asyncio.to_thread(self._resolve_cloned_repo_paths, projects)
            if not repo_paths:
                return {}
            budget = float(os.getenv("SQ_GRAPHIFY_TOTAL_BUDGET_S", "120") or "120")
            return await asyncio.wait_for(
                ground_request(repo_paths, text, call_llm=self._grounding_call_llm()),
                timeout=budget,
            )
        except asyncio.TimeoutError:
            _log.warning("graphify_localize_timeout")
            return {}
        except Exception as _e:  # noqa: BLE001
            _log.debug("graphify_localize_skipped", error=type(_e).__name__)
            return {}

    def _graphify_grounded_question(self, hits, language: str) -> str:
        """A GROUNDED clarification naming the SYMBOLS + file basenames graphify found
        (NOT full paths — those trip _customer_safe_question's file-path filter and get
        dropped; fable R2). ≤299 chars so it survives the emit cap. Confirm-or-correct."""
        import os as _os  # noqa: PLC0415
        import re as _re  # noqa: PLC0415
        names = []
        for h in (hits or [])[:4]:
            if not isinstance(h, dict):
                continue
            # last identifier segment of the symbol + the file STEM (no extension, no
            # slash) — a basename WITH an extension (.ts/.cs/.py) trips the customer-
            # safe-question file pattern and drops the whole reply (fable R2 empirical).
            sym = str(h.get("symbol") or "").strip().split("/")[-1].split(".")[-1]
            stem = _os.path.basename(str(h.get("file") or "")).split(".")[0].strip()
            label = sym or stem
            if sym and stem and stem.lower() not in sym.lower():
                label = f"{sym} ({stem})"
            # defence in depth: strip anything but word/space/()/- so no label can
            # reintroduce a path/extension token (the wiring also guards the whole
            # question with _customer_safe_question → unsafe ⇒ canned, never blind).
            label = _re.sub(r"[^\w\s()\-]", "", label).strip()
            if label:
                names.append(label)
        listing = "، ".join(names[:4]) if language == "ar" else ", ".join(names[:4])
        if not listing:
            listing = "—"
        if language == "ar":
            return (f"فهمت طلبك — غالبًا المقصود: {listing}. هاد المكان الصح؟ "
                    "لو أيوة بكمّل، لو لأ قوللي وين بالضبط.")[:299]
        return (f"I think this maps to: {listing}. Is that the right spot? "
                "If yes I'll proceed; if not, tell me where.")[:299]

    def _enforce_coverage_gate(
        self, *, result: dict, parsed: dict, disc_data: dict, sid: str,
    ) -> dict:
        """HARD coverage gate (2026-06-17, enforce mode).

        After the best-effort backstops, re-run the contract validator and
        REFUSE to ship a spec that still has block-severity coverage
        violations (INVENTORY_GAPS_WITH_ZERO_TODOS /
        INVENTORY_GAPS_PARTIALLY_COVERED / AFFECTED_PROJECT_DROPPED). Pre-fix
        these were computed but only logged (shadow), so under-covering specs
        reached the customer every time (sid d68e14c9 dropped 4/5 affected
        projects; sid 137e5287 degraded 3 projects → 1 todo and shipped).

        Makes the already-computed severity="block" load-bearing. Flips
        result["ok"]=False with a customer-safe reason so the existing
        not-ok path messages + closes the session. Only acts when the spec
        was otherwise ok (an already-failed spec keeps its original error).
        Kill switch: SQ_COVERAGE_GATE=off reverts to log-only.
        """
        if not result.get("ok"):
            return result  # already failing — don't mask the real error
        # Legacy kill switch retained: SQ_COVERAGE_GATE=off short-circuits.
        # (The framework also honors SQ_GATE_MODE=shadow + per-code
        # SQ_GATE_<CODE> overrides — see v2/validators/gate.py.)
        if os.getenv("SQ_COVERAGE_GATE", "strict").strip().lower() == "off":
            return result
        try:
            from v2.validators import decide, summarize, validate_spec_contract  # noqa: PLC0415
            _viol = validate_spec_contract(
                spec_parsed=parsed,
                inventory=(disc_data.get("discovery_component_inventory") or []),
                affected_project_ids=(
                    disc_data.get("discovery_affected_project_ids") or []
                ),
            )
            # ── Unified gate framework (Phase 2, 2026-06-17) ──────────
            # Decision is policy-driven: each violation's code maps to an
            # enforcement (strict|warn|shadow) in gate._ENFORCEMENT, so
            # what BLOCKS vs merely WARNS is no longer a hand-rolled
            # `severity=="block"` filter here — it's the one shared
            # reconciler every gate uses. Coverage codes are strict today;
            # an operator can dial any single code via SQ_GATE_<CODE>.
            _decision = decide(_viol)
        except Exception as _gate_err:  # noqa: BLE001
            # A gate crash must never block a valid spec — fail open, log.
            _log.warning(
                "spec_gen.coverage_gate_crashed",
                sid=sid[:12],
                error=f"{type(_gate_err).__name__}: {str(_gate_err)[:160]}",
            )
            return result
        # Always log the full picture (blocking + warned + shadowed) so the
        # shadow→strict promotion of any code is armed on evidence.
        _log.info(
            "spec_gen.coverage_gate", sid=sid[:12], ship=_decision.ship,
            **summarize(_viol),
        )
        from observability import pipeline_events as _pe  # noqa: PLC0415 harvest-W0
        _pe.record(kind="gate_decision", ok=_decision.ship, session_id=sid,
                   stage="coverage_gate",
                   detail={"blocking": sorted({v.code for v in _decision.blocking})})
        if _decision.ship:
            return result
        _log.warning(
            "spec_gen.coverage_gate_blocked",
            sid=sid[:12],
            codes=sorted({v.code for v in _decision.blocking}),
            detail=[v.message[:160] for v in _decision.blocking[:4]],
        )
        result = dict(result)
        result["ok"] = False
        # Customer-safe: name the shortfall in plain terms, no project IDs /
        # validator codes (those are scrubbed by the not-ok display path,
        # but keep it clean here too).
        result["error"] = (
            "spec did not cover the full scope discovery found "
            "(some affected areas had no planned change) — regenerating"
        )
        result.setdefault("parsed", parsed)
        # Stamp a sentinel-style reason the not-ok path can surface.
        try:
            parsed["error"] = (
                "UNDER_COVERAGE: "
                + "; ".join(v.message for v in _decision.blocking[:3])
            )[:400]
        except Exception:
            pass
        return result

    def _shadow_intent_coverage(
        self, *, spec_gen_message: str, parsed: dict, sid: str, tenant_id: str,
        spec_id: str = "",
    ) -> None:
        """ACTIVE request-vs-plan coverage (2026-07-25; activated 2026-08-11 per
        founder no-shadow directive). Distinct from the inventory coverage gate
        above: that asks "are the discovered components in the plan"; this asks
        "do the todos address every distinct thing the CUSTOMER literally asked
        for". spec_03240438 passed the gate yet drifted (a ticket-status bug
        planned as "settings api routes", frontend shipped nothing) — the same
        class as the Odoo/B2B review. Now runs FLEET-WIDE (intent-coverage,
        default on) and EMITS the confident miss as a failure_cause so it's
        measured in /api/ops/self-backlog. One cheap validation call; never
        raises."""
        try:
            request = (spec_gen_message or "").strip()
            todos = [t for t in (parsed.get("todos") or []) if isinstance(t, dict)]
            if not request or not todos:
                return
            from v2.agents.intent_coverage import (  # noqa: PLC0415
                build_coverage_prompt,
                is_ambiguous,
                missed_asks,
            )
            _system, _user = build_coverage_prompt(request, todos)
            from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
            from v2.brain import _llm_structured_call  # noqa: PLC0415
            _m, _ = _get_litellm_model("validation")
            _r = _llm_structured_call(
                system_prompt=_system, user_prompt=_user,
                task_type="validation", max_tokens=model_out_limit(_m),
            )
            if not _r.get("ok"):
                _log.warning("spec_gen.intent_coverage_unparseable", sid=sid[:12])
                return
            _verdict = _r.get("parsed") or {}
            _missed = missed_asks(_verdict)
            _amb = is_ambiguous(_verdict)
            _log.info(
                "spec_gen.intent_coverage_shadow", sid=sid[:12],
                n_todos=len(todos), n_missed=len(_missed),
                missed=[str(m)[:80] for m in _missed[:5]], ambiguous=_amb,
            )
            try:
                from observability import pipeline_events as _pe  # noqa: PLC0415
                _pe.record(
                    kind="intent_coverage", ok=(not _missed), session_id=sid,
                    stage="intent_coverage", tenant_id=tenant_id or None,
                    detail={"n_missed": len(_missed), "ambiguous": _amb},
                )
                # Confident miss = a distinct part of the literal ask the spec
                # doesn't cover → a Squad failure mode; feed the self-backlog
                # ledger so it's ranked + measured (owner spec_generation).
                if _missed:
                    _pe.record(
                        kind="failure_cause", ok=False, session_id=sid,
                        spec_id=(spec_id or None), tenant_id=tenant_id or None,
                        stage="spec_generation",
                        detail={"cause": "intent_coverage_miss",
                                "missed": [str(m)[:120] for m in _missed[:5]]},
                    )
            except Exception as _pe_err:  # noqa: BLE001
                _log.debug("intent_coverage_event_failed", error=str(_pe_err))
        except Exception as _e:  # noqa: BLE001
            _log.warning(
                "spec_gen.intent_coverage_shadow_failed",
                error=f"{type(_e).__name__}: {str(_e)[:160]}",
            )

    async def _apply_post_specgen_backstops(
        self,
        *,
        result: dict,
        parsed: dict,
        sid: str,
        disc_data: dict,
        disc_affected: list[str],
        spec_gen_message: str,
        proj_list: list[dict],
        requester_role: str,
        phone: str,
        tenant_id: str,
        workspace_id: str,
        user_language: str,
    ) -> tuple[dict, dict]:
        """Run the four post-spec_gen backstops in order:
          1. Shadow contract validator (pure logging, no behavior change)
          2. Inventory-contradiction (gaps exist + 0 todos → regen)
          3. Duplicate-work + deterministic drop (todos overlap with
             complete inventory → regen → re-judge → delete still-bad)
          4. Routing-contradiction (affected pids dropped → regen)

        Centralized here so BOTH `_handle_new_message` AND
        `_handle_new_message_post_discovery` get identical protection.
        Before this extraction, only `_handle_new_message` had the
        backstops; specs routed through the post-discovery path (after
        a customer reply to a clarification) skipped ALL four checks
        and shipped whatever spec_gen first produced — the S-50KTPW
        incident on 2026-05-27 where 4 of 6 todos duplicated complete
        components and Main App was dropped entirely.

        Mutates `parsed["todos"]` in place if the deterministic drop
        fires. Returns the (possibly replaced) (result, parsed) tuple —
        callers must rebind both, since a successful regenerate
        replaces the dict reference.
        """
        from v2.agents.spec_generator import generate_spec  # noqa: PLC0415

        # ── Shadow contract validator (Phase 3, 2026-05-27) ──────────
        # Pure function, no LLM calls, no side effects — logs every
        # contract violation it finds so we can compare against the
        # ad-hoc backstops' decisions on live traffic.
        try:
            from v2.validators import validate_spec_contract  # noqa: PLC0415
            _shadow_violations = validate_spec_contract(
                spec_parsed=parsed,
                inventory=(disc_data.get("discovery_component_inventory") or []),
                affected_project_ids=(
                    disc_data.get("discovery_affected_project_ids") or []
                ),
            )
            if _shadow_violations:
                _by_code: dict[str, int] = {}
                for _v in _shadow_violations:
                    _by_code[_v.code] = _by_code.get(_v.code, 0) + 1
                _log.info(
                    "spec_gen.contract_validation_shadow",
                    sid=sid[:12],
                    total=len(_shadow_violations),
                    by_code=_by_code,
                    severities={
                        "block": sum(1 for v in _shadow_violations if v.severity == "block"),
                        "drop":  sum(1 for v in _shadow_violations if v.severity == "drop"),
                        "warn":  sum(1 for v in _shadow_violations if v.severity == "warn"),
                    },
                    samples=[
                        {
                            "code": v.code, "severity": v.severity,
                            "todo_idx": v.todo_idx, "message": v.message[:200],
                        }
                        for v in _shadow_violations[:8]
                    ],
                )
        except Exception as _scv_err:  # noqa: BLE001
            _log.warning(
                "spec_gen.contract_validation_crashed",
                sid=sid[:12],
                error=f"{type(_scv_err).__name__}: {str(_scv_err)[:200]}",
            )

        # ── Inventory-contradiction backstop (2026-05-21) ────────────
        # Spec emitted ZERO todos despite real gaps in inventory.
        _inv_gaps = [
            _c for _c in (disc_data.get("discovery_component_inventory") or [])
            if isinstance(_c, dict)
            and _c.get("status") in ("partial", "broken", "missing")
        ]
        if _inv_gaps and result.get("ok") and not (parsed.get("todos") or []) and not parsed.get("report_first"):
            _log.warning(
                "spec_gen.inventory_contradiction",
                sid=sid[:12], inventory_gaps=len(_inv_gaps),
            )
            _forced_msg = spec_gen_message + (
                f"\n\n⛔ CONTRADICTION — discovery's component_inventory "
                f"lists {len(_inv_gaps)} components that are partial / "
                f"broken / missing, yet the spec produced ZERO todos and "
                f"called this 'nothing to execute'. Impossible: incomplete "
                f"components ARE work. request_type is `work`. Emit ONE "
                f"todo to close EACH gap below:\n"
                + "\n".join(
                    f"  - [{_c.get('status')}] {_c.get('component', '')}"
                    + (f" — {_c.get('notes', '')}" if _c.get("notes") else "")
                    for _c in _inv_gaps
                )
                + "\nRe-generate the spec now — request_type=work — with "
                "those todos."
            )
            try:
                _regen = await asyncio.to_thread(
                    generate_spec,
                    message=_forced_msg, projects=proj_list, history=[],
                    user_role=requester_role, session_id=sid, phone=phone,
                    tenant_id=tenant_id, workspace_id=workspace_id,
                    user_language=user_language,
                )
                if _regen.get("ok") and (_regen.get("parsed") or {}).get("todos"):
                    result = _regen
                    parsed = result.get("parsed") or {}
                    _log.info(
                        "spec_gen.inventory_contradiction_recovered",
                        sid=sid[:12], todos=len(parsed.get("todos") or []),
                    )
            except Exception as _rgx:  # noqa: BLE001
                _log.error(
                    "spec_gen.regenerate_failed",
                    sid=sid[:12], error=str(_rgx)[:200],
                )

        # ── Duplicate-work backstop (2026-05-27) ─────────────────────
        # Todos that re-create components discovery marked `complete`.
        # LLM judge → forced regen → deterministic second-pass drop.
        _complete_components = [
            _c for _c in (disc_data.get("discovery_component_inventory") or [])
            if isinstance(_c, dict)
            and _c.get("status") == "complete"
            and _c.get("component")
        ]
        _current_todos = parsed.get("todos") or []
        if _complete_components and _current_todos and result.get("ok"):
            _dupes = await asyncio.to_thread(
                self._judge_duplicate_todos,
                todos=_current_todos,
                complete_components=_complete_components,
            )
            if _dupes:
                _log.warning(
                    "spec_gen.duplicate_work_detected",
                    sid=sid[:12],
                    duplicate_count=len(_dupes),
                    todo_indices=[d["todo_idx"] for d in _dupes],
                )
                _forced_msg = spec_gen_message + (
                    "\n\n⛔ DUPLICATE WORK — your spec emitted todos that "
                    "re-create components discovery confirmed are already "
                    "COMPLETE in the codebase. Drop or REPLACE those todos. "
                    "Only emit todos that address `partial` / `broken` / "
                    "`missing` items from the inventory. Re-using existing "
                    "code is NOT a todo.\n"
                    + "\n".join(
                        f"  - Todo #{_d['todo_idx']}: "
                        f"\"{_d['todo_description_head']}\"\n"
                        f"    → re-creates COMPLETE component: "
                        f"\"{_d['duplicates_component']}\""
                        for _d in _dupes
                    )
                    + "\nRe-generate the spec now: keep todos that close "
                    "real gaps; remove anything that rebuilds the complete "
                    "list above."
                )
                try:
                    _regen = await asyncio.to_thread(
                        generate_spec,
                        message=_forced_msg, projects=proj_list, history=[],
                        user_role=requester_role, session_id=sid, phone=phone,
                        tenant_id=tenant_id, workspace_id=workspace_id,
                        user_language=user_language,
                    )
                    if _regen.get("ok") and (_regen.get("parsed") or {}).get("todos"):
                        result = _regen
                        parsed = result.get("parsed") or {}
                        _log.info(
                            "spec_gen.duplicate_work_recovered",
                            sid=sid[:12],
                            todos=len(parsed.get("todos") or []),
                        )
                except Exception as _rgx:  # noqa: BLE001
                    _log.error(
                        "spec_gen.regenerate_failed_dupe",
                        sid=sid[:12], error=str(_rgx)[:200],
                    )

                # Deterministic second pass — if dupes STILL detected
                # after regen, delete them outright. No third LLM call.
                _post_dupes = await asyncio.to_thread(
                    self._judge_duplicate_todos,
                    todos=(parsed.get("todos") or []),
                    complete_components=_complete_components,
                )
                if _post_dupes:
                    from v2.contracts.rebind import compact_todos, vetoed_drop_idxs  # noqa: PLC0415
                    _drop_idx = vetoed_drop_idxs(parsed.get("contracts"), {d["todo_idx"] for d in _post_dupes})
                    _kept: list = []
                    _dropped: list = []
                    for _i, _t in enumerate(parsed.get("todos") or []):
                        if _i in _drop_idx:
                            _dropped.append(_t)
                        else:
                            _kept.append(_t)
                    # ── 2026-06-02 EMPTY-SPEC GUARD ───────────────────
                    # Refuse to leave the spec with zero todos. A bug-fix
                    # request like "userId not being passed correctly to
                    # ExecuteAutomationV2" hits this drop because the
                    # judge sees the COMPONENT (ExecuteAutomationV2) is
                    # `complete` in discovery's inventory and tags every
                    # touching todo as duplicate — even though the work
                    # is FIXING the existing component, not recreating
                    # it. The downstream UX is "Spec: ... | Confidence
                    # 85% | No action items in this spec — nothing to
                    # execute" which is strictly worse than shipping the
                    # original (possibly-overlapping) todos so the
                    # customer can review and adjust. Log loud so this
                    # behavior stays observable until the judge prompt
                    # is tightened to distinguish "create" vs "fix"
                    # intent against complete components.
                    if not _kept and _dropped:
                        _log.error(
                            "spec_gen.duplicate_work_drop_aborted_empty",
                            sid=sid[:12],
                            would_drop=len(_dropped),
                            components=[d["duplicates_component"] for d in _post_dupes],
                            reason="dropping all todos would ship empty spec",
                        )
                    else:
                        compact_todos(parsed, _drop_idx)   # contracts + dag follow the todos (2026-09-06)
                        if isinstance(result.get("parsed"), dict) and result["parsed"] is not parsed:
                            compact_todos(result["parsed"], _drop_idx)
                        _log.warning(
                            "spec_gen.duplicate_work_deterministic_drop",
                            sid=sid[:12],
                            dropped=len(_dropped),
                            kept=len(_kept),
                            components=[d["duplicates_component"] for d in _post_dupes],
                        )

        # ── Routing-contradiction backstop (2026-05-21) ──────────────
        # Spec routed todos to projects discovery marked NOT-affected,
        # or dropped an affected project entirely.
        if disc_affected and result.get("ok"):
            _affected = {str(p).strip() for p in disc_affected if str(p).strip()}
            _todo_pids: set[str] = set()
            for _t in (parsed.get("todos") or []):
                if not isinstance(_t, dict):
                    continue
                _srcs = [_t]
                if isinstance(_t.get("data"), dict):
                    _srcs.append(_t["data"])
                for _src in _srcs:
                    for _k in ("edit_project_ids", "project_ids"):
                        for _p in (_src.get(_k) or []):
                            if _p:
                                _todo_pids.add(str(_p).strip())
            _out_of_scope = _todo_pids - _affected
            _dropped_pids = _affected - _todo_pids
            if _todo_pids and (_out_of_scope or _dropped_pids):
                _log.warning(
                    "spec_gen.routing_contradiction", sid=sid[:12],
                    discovery_affected=sorted(_affected),
                    spec_routed=sorted(_todo_pids),
                )
                _forced_msg = spec_gen_message + (
                    "\n\n⛔ ROUTING CONTRADICTION — discovery's AUTHORITATIVE "
                    "affected_project_ids are:\n  " + _j.dumps(sorted(_affected))
                    + "\nYour spec routed todos to " + _j.dumps(sorted(_todo_pids))
                    + ". "
                    + (f"Projects {sorted(_out_of_scope)} were marked NOT "
                       "affected by discovery — it investigated and confirmed "
                       "they contain NO code for this request; routing work "
                       "there is wrong. " if _out_of_scope else "")
                    + (f"Projects {sorted(_dropped_pids)} ARE affected (discovery "
                       "found the code and grounded its findings there) but "
                       "no todo touches them. " if _dropped_pids else "")
                    + "Re-generate the spec: EVERY todo's edit_project_ids "
                    "MUST be a subset of discovery's affected set above, and "
                    "every affected project must be covered by a todo. Trust "
                    "discovery's evidence over project names."
                )
                try:
                    _regen = await asyncio.to_thread(
                        generate_spec,
                        message=_forced_msg, projects=proj_list, history=[],
                        user_role=requester_role, session_id=sid, phone=phone,
                        tenant_id=tenant_id, workspace_id=workspace_id,
                        user_language=user_language,
                    )
                    # 2026-06-17: accept the regen ONLY if it actually
                    # IMPROVED coverage. Pre-fix this took any ok regen,
                    # so a regen that dropped MORE scope (sid 137e5287:
                    # 3 affected projects → 1 todo) was logged as
                    # "recovered" while coverage got worse. Recompute the
                    # dropped set on the regen; keep it only if smaller.
                    _regen_parsed = (_regen.get("parsed") or {}) if _regen else {}
                    _regen_pids: set[str] = set()
                    for _t in (_regen_parsed.get("todos") or []):
                        if isinstance(_t, dict):
                            for _p in (_t.get("edit_project_ids") or []):
                                if _p:
                                    _regen_pids.add(str(_p).strip())
                    _regen_dropped = _affected - _regen_pids
                    if _regen.get("ok") and len(_regen_dropped) < len(_dropped_pids):
                        result = _regen
                        parsed = _regen_parsed
                        _log.info(
                            "spec_gen.routing_contradiction_recovered",
                            sid=sid[:12],
                            dropped_before=len(_dropped_pids),
                            dropped_after=len(_regen_dropped),
                        )
                    else:
                        _log.warning(
                            "spec_gen.routing_contradiction_regen_rejected",
                            sid=sid[:12],
                            reason="regen did not improve coverage",
                            dropped_before=len(_dropped_pids),
                            dropped_after=len(_regen_dropped),
                            regen_ok=bool(_regen.get("ok")),
                        )
                except Exception as _rgx:  # noqa: BLE001
                    _log.error(
                        "spec_gen.regenerate_failed",
                        sid=sid[:12], error=str(_rgx)[:200],
                    )

        # ── Under-coverage backstop (2026-06-09) ─────────────────────
        # Force regen when discovery flagged N partial/broken/missing
        # items but the spec only addresses M < N of them.
        #
        # Lives next to the inventory-contradiction + duplicate-work
        # backstops so all three "spec doesn't honor discovery"
        # patterns share the same forced-regen scaffolding. The
        # canonical detector is in v2/validators/spec_contract.py
        # (INVENTORY_GAPS_PARTIALLY_COVERED) — same logic both places
        # so the shadow vs enforced numbers stay comparable.
        #
        # Live incident: Magic Block spec_a054f34d75364d7e — discovery
        # flagged 8 step-type gaps, spec coalesced to 4 todos by
        # merging same-project items, customer asked for 8 step types,
        # got 4 (Upsell, Downsell, MagicBlockService instructions, 3
        # supporting Bridge/Booking tool/template items all dropped).
        try:
            _inv_for_cov = (
                disc_data.get("discovery_component_inventory") or []
            )
            _gaps_for_cov = [
                _c for _c in _inv_for_cov
                if isinstance(_c, dict)
                and _c.get("status") in ("partial", "broken", "missing")
            ]
            _todos_now = parsed.get("todos") or []
            if _gaps_for_cov and _todos_now and result.get("ok"):
                from v2.validators import validate_spec_contract as _vsc  # noqa: PLC0415
                _under_violations = [
                    _v for _v in _vsc(
                        spec_parsed=parsed,
                        inventory=_inv_for_cov,
                        affected_project_ids=(
                            disc_data.get("discovery_affected_project_ids") or []
                        ),
                    )
                    if _v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"
                ]
                if _under_violations:
                    _uv = _under_violations[0]
                    _uncov = _uv.details.get("uncovered_components") or []
                    _log.warning(
                        "spec_gen.under_coverage_detected",
                        sid=sid[:12],
                        gap_count=_uv.details.get("gap_count"),
                        uncovered_count=_uv.details.get("uncovered_count"),
                        detection_path=_uv.details.get("detection_path"),
                    )
                    _forced_msg = spec_gen_message + (
                        f"\n\n⛔ UNDER-COVERAGE — discovery's "
                        f"component_inventory flagged "
                        f"{_uv.details.get('gap_count')} partial / broken / "
                        f"missing items but your spec only addressed "
                        f"{_uv.details.get('gap_count') - _uv.details.get('uncovered_count', 0)} of them. "
                        f"The DROPPED items below are now silently invisible "
                        f"to the customer.\n\n"
                        f"Dropped components:\n"
                        + "\n".join(
                            f"  - {_c}" for _c in _uncov[:20]
                        )
                        # 2026-06-18 fix: EVERY gap needs a coverage[] entry,
                        # and ONE todo MAY cover SEVERAL gaps. The old wording
                        # ("one todo per item" + "do NOT merge variants" +
                        # coverage = why-skipped) trapped the model: when a
                        # single endpoint legitimately implements two related
                        # inventory items (e.g. "create nationalId" AND "update
                        # nationalId when the email already exists" are the same
                        # account-creation code path), it could neither merge
                        # (forbidden) nor justify the 2nd gap via coverage[]
                        # (framed as skip-only) — so the gap stayed uncovered
                        # and the spec hard-failed forever (sid 964b7d9e).
                        + "\n\nHOW TO FIX — pick the RIGHT one per dropped item:\n"
                        "1. If the item needs its own distinct change → add a "
                        "new todo for it.\n"
                        "2. If an EXISTING todo already implements it (same "
                        "endpoint / function / code path covers multiple "
                        "inventory items) → DO NOT add a duplicate todo; "
                        "instead add a `coverage[]` entry whose `component` is "
                        "the dropped item and whose `addressed_by_todo` is that "
                        "existing todo's exact title. MULTIPLE coverage entries "
                        "MAY point at the SAME todo — that is correct and the "
                        "validator accepts it.\n"
                        "3. Only if the item genuinely needs NO change → still "
                        "add a `coverage[]` entry and say so in its reason.\n"
                        "EVERY dropped item above MUST end up with either its "
                        "own todo OR a coverage[] entry. Do not leave any "
                        "uncovered. Do NOT invent redundant todos for work an "
                        "existing todo already does."
                    )
                    # ── Escalate the coverage regen to the STRONG model ──────
                    # Under-coverage on a multi-part request is a MODEL failure:
                    # the same ticket request produced 2 todos for 6 components on
                    # deepseek-v4-pro (a fallover from the sonnet-5 primary) but
                    # covered all 6 on sonnet-5. Retrying the SAME weak model never
                    # converges, so on detected under-coverage we pin the strongest
                    # model in the spec_generation ladder for THIS regen. Pinned
                    # via _model_override_var, which asyncio.to_thread propagates
                    # into the worker thread (it copies the context). Flag-gated
                    # (coverage_escalation, default OFF). If the strong model is
                    # itself unavailable the regen just fails → the except keeps
                    # the prior result and the explicit-never-defer net still runs.
                    from v2.orchestration import coverage_escalation as _cov_esc  # noqa: PLC0415
                    _cur_model = (result.get("model") or "") if isinstance(result, dict) else ""
                    _strong_m = _cov_esc.strong_model_for("spec_generation")
                    _escalate = _cov_esc.should_escalate(_cur_model, _strong_m, tenant_id)
                    try:
                        with _cov_esc.pin_model(_strong_m if _escalate else ""):
                            _regen = await asyncio.to_thread(
                                generate_spec,
                                message=_forced_msg, projects=proj_list, history=[],
                                user_role=requester_role, session_id=sid, phone=phone,
                                tenant_id=tenant_id, workspace_id=workspace_id,
                                user_language=user_language,
                            )
                        if _escalate:
                            _log.info(
                                "spec_gen.under_coverage_escalated",
                                sid=sid[:12],
                                from_model=_cur_model[:40],
                                to_model=_strong_m[:40],
                            )
                        if _regen.get("ok"):
                            result = _regen
                            parsed = result.get("parsed") or {}
                            _log.info(
                                "spec_gen.under_coverage_recovered",
                                sid=sid[:12],
                                todos=len(parsed.get("todos") or []),
                                escalated=bool(_escalate),
                            )
                    except Exception as _rgx:  # noqa: BLE001
                        _log.error(
                            "spec_gen.regenerate_failed_under_coverage",
                            sid=sid[:12], error=str(_rgx)[:200],
                        )
        except Exception as _ucx:  # noqa: BLE001
            _log.warning(
                "spec_gen.under_coverage_backstop_crashed",
                sid=sid[:12], error=str(_ucx)[:200],
            )

        return result, parsed

    def _judge_duplicate_todos(
        self,
        *,
        todos: list,
        complete_components: list,
    ) -> list[dict]:
        """LLM judge — which todos re-create components marked `complete`?

        The 2026-05-27 CRM-spec failure: discovery correctly inventoried
        Lead Engine as ~80% complete, but spec_gen emitted 7 todos to
        BUILD components the inventory explicitly marked `complete`
        (Lead model, Rate System, Status System, Event Tracking, Update
        Lead). The prose rule "complete → NO todo" was in the prompt,
        but the LLM ignored it — same class as the discovery runaway.

        This is the validation backstop: one focused LLM call (cheap
        `validation` task_type, ~$0.005) that maps each todo to the
        inventory and flags overlaps. The orchestrator then forces a
        single regenerate naming the offending todo↔component pairs.

        Returns list of {todo_idx, duplicates_component, todo_description_head}.
        Empty list = no duplicates (or judge failed; fail-soft to avoid
        blocking spec_gen on a judge outage).
        """
        if not todos or not complete_components:
            return []
        from v2.brain import _llm_structured_call  # noqa: PLC0415

        _comp_lines: list[str] = []
        for _i, _c in enumerate(complete_components):
            _name = (_c.get("component") or "").strip() if isinstance(_c, dict) else ""
            _notes = (_c.get("notes") or "").strip() if isinstance(_c, dict) else ""
            if _name:
                _line = f"  {_i + 1}. {_name}"
                if _notes:
                    _line += f" — {_notes[:160]}"
                _comp_lines.append(_line)
        if not _comp_lines:
            return []

        _todo_lines: list[str] = []
        for _i, _t in enumerate(todos):
            if not isinstance(_t, dict):
                continue
            _desc = (_t.get("description") or "").strip()
            if _desc:
                _todo_lines.append(f"  {_i}. {_desc[:300]}")
        if not _todo_lines:
            return []

        _system = (
            "You are a strict code-change validator. You receive two lists:\n"
            "1. COMPLETE COMPONENTS — code that ALREADY EXISTS in the codebase\n"
            "2. PROPOSED TODOS — proposed development work\n\n"
            "For each todo, decide: does it RE-CREATE or REBUILD one of "
            "the complete components? Distinguish carefully:\n"
            "  • DUPLICATE (return component number): the todo proposes to "
            "    'create X', 'build X', 'implement X' or 'add X' where X "
            "    is already a complete component. The work is wasteful "
            "    because X already exists.\n"
            "  • NOT DUPLICATE (return null): the todo proposes to FIX, "
            "    MODIFY, REPAIR, ADJUST, or EXTEND an existing component. "
            "    Bug fixes against complete components are valid work — "
            "    the component exists but its BEHAVIOR is wrong. Examples: "
            "    'fix userId not being passed correctly to X' against "
            "    complete component X is NOT duplicate; X exists but is "
            "    miscalled. 'Adjust X to handle null input' is NOT "
            "    duplicate. 'Repair the X handler' is NOT duplicate.\n\n"
            "When in doubt, default to NOT DUPLICATE (return null). A "
            "false negative ships a possibly-overlapping todo the user "
            "can review; a false positive drops legitimate bug-fix work "
            "and ships an empty spec. Empty specs are worse.\n\n"
            "Read carefully — todos may be in any language; component "
            "names are usually English.\n\n"
            "Output JSON only. No prose. DO NOT put any introductions or "
            "preamble. DO NOT write \"We need to classify…\", \"Let me "
            "analyze…\", \"The user is asking…\", or similar. Your first "
            "character is `{` and your last character is `}`. Any reasoning "
            "goes inside the `evidence` field of the JSON, NOT before it."
        )
        _user = (
            "COMPLETE COMPONENTS (already implemented — DO NOT re-create):\n"
            + "\n".join(_comp_lines)
            + "\n\nPROPOSED TODOS:\n"
            + "\n".join(_todo_lines)
            + "\n\nFor EVERY todo, output a verdict.\n"
            "Schema:\n"
            "{\n"
            '  "verdicts": [\n'
            '    {"todo_idx": <int>, "duplicates": <1-based component number or null>, "evidence": "<one short sentence>"}\n'
            "  ]\n"
            "}\n"
            "duplicates = the matching component number (1-based) ONLY when "
            "the todo would RE-CREATE the component from scratch. Return "
            "null when the todo is a fix/modify/extend against an existing "
            "component — those are real gaps in BEHAVIOR even when the "
            "structure exists. When in doubt, return null."
        )

        try:
            from claude_runner import _get_litellm_model, model_out_limit
            _dup_model, _ = _get_litellm_model("validation")
            _r = _llm_structured_call(
                system_prompt=_system,
                user_prompt=_user,
                task_type="validation",
                max_tokens=model_out_limit(_dup_model),
            )
        except Exception as _e:  # noqa: BLE001
            _log.warning(
                "spec_gen.duplicate_judge_call_failed",
                error=f"{type(_e).__name__}: {str(_e)[:200]}",
            )
            return []

        if not _r.get("ok"):
            _log.warning(
                "spec_gen.duplicate_judge_unparseable",
                error=(_r.get("error") or "")[:200],
            )
            return []

        _verdicts = (_r.get("parsed") or {}).get("verdicts") or []
        _dupes: list[dict] = []
        for _v in _verdicts:
            if not isinstance(_v, dict):
                continue
            _idx = _v.get("todo_idx")
            _dup_num = _v.get("duplicates")
            if not isinstance(_idx, int) or not isinstance(_dup_num, int):
                continue
            if _dup_num < 1 or _dup_num > len(complete_components):
                continue
            _comp = complete_components[_dup_num - 1]
            _comp_name = (
                _comp.get("component", "") if isinstance(_comp, dict) else ""
            )
            _todo_desc = ""
            if 0 <= _idx < len(todos) and isinstance(todos[_idx], dict):
                _todo_desc = (todos[_idx].get("description") or "")[:80]
            _dupes.append({
                "todo_idx": _idx,
                "duplicates_component": _comp_name,
                "todo_description_head": _todo_desc,
            })
        return _dupes

    def _user_lang_for(self, phone: str) -> str:
        """Resolve cached language for a phone. Centralised so the
        discovery and spec-gen code paths agree on the same default."""
        return session_manager.reply_lang(phone)

    async def handle_spec_gen_job(
        self, *, session_id: str, spec_request: str, tenant_id: str,
    ) -> None:
        """Worker entrypoint for repair-first spec generation (2026-06-18).

        Runs generate_spec + the repair_spec funnel (deterministic auto-repair
        → bounded evidence-rich LLM re-pass → ONE clarifying question on
        exhaustion) OUT of the request thread, so the loop isn't killed by
        V2_DISPATCH_TIMEOUT. Only reached when spec-repair is on.

        Flow (Phase 4b): load session → generate_spec → repair_spec funnel.
          • ship  → persist_spec_bundle + send the approval card.
          • clarify → emit ONE grounded question (the loop exhausted; a raw
            validator string is never surfaced to the customer).
        A generator-level failure (LLM/parse, not a validator verdict) soft-
        notifies and closes — the funnel only repairs parseable specs.
        OFF (default) this returns immediately; the
        legacy in-request path (_handle_new_message) is untouched.
        """
        import asyncio as _asyncio

        from v2.validators import (
            build_repair_feedback,
            repair_enabled,
            repair_spec,
        )
        if not repair_enabled():
            print(f"[spec_gen_job] spec repair off — no-op for {session_id[:8]}",
                  flush=True)
            return

        session = session_manager.get_session_by_id(session_id)
        if not session:
            print(f"[spec_gen_job] session {session_id[:8]} not found", flush=True)
            return
        sid = session_id
        phone = session.get("phone", "")
        channel = session.get("channel", "web") or "web"
        chat_id = session.get("chat_id", phone) or phone
        workspace_id = session.get("workspace_id", "") or ""
        spec_request = _rscope.spec_request_for(session, spec_request)   # specgen-original-anchor
        # ── Status-question gate (incident 2026-07-02) ───────────────
        # "where is the pr" must get a status ANSWER, not a 4-provider
        # generation cascade. Deterministic + conservative classifier;
        # shadow logs only, apply diverts. Fail-open on any error.
        try:
            from v2.intake_qrouter import (
                is_status_question,
                qrouter_mode,
                status_reply,
            )
            _qr_mode = qrouter_mode()
            if _qr_mode != "off" and is_status_question(spec_request):
                _latest_state, _ref = "", ""
                try:
                    from v2.spec import list_specs_for_session
                    _sp_prev = (list_specs_for_session(sid) or [{}])[0]
                    _latest_state = _sp_prev.get("state") or ""
                    _ref = _sp_prev.get("ref_code") or ""
                except Exception:
                    pass
                if _qr_mode == "apply":
                    print(f"[qrouter] DIVERTED status question sid={sid[:12]} "
                          f"{text_tag(spec_request)} latest={_latest_state}",
                          flush=True)
                    await self.wa_send(
                        phone, status_reply(_latest_state, _ref),
                        channel, chat_id,
                    )
                    return
                print(f"[qrouter] shadow would-divert sid={sid[:12]} "
                      f"{text_tag(spec_request)} latest={_latest_state}",
                      flush=True)
        except Exception as _qr_err:  # noqa: BLE001
            print(f"[qrouter] gate skipped (non-fatal): {_qr_err}", flush=True)
        _user_lang = session_manager.reply_lang(
            phone, tenant_id, session=session,
        )

        # ── Link-only guard (incident 2026-07-19, spec_5c367cba): a bare
        # chatgpt.com/share link became a confabulated "social-sharing"
        # spec keyed on the word "share" INSIDE THE URL. Link-only
        # requests fetch-or-ask — never generate. Fails open.
        try:
            from v2.link_guard import guard_spec_request

            async def _lg_send(m: str) -> None:
                await self.wa_send(phone, m, channel, chat_id)

            _lg_req = await guard_spec_request(
                spec_request, _user_lang, _lg_send, sid)
            if _lg_req is None:
                return
            spec_request = _lg_req
        except Exception as _lg_err:  # noqa: BLE001
            _log.warning("link_guard.skipped", error=str(_lg_err)[:200])

        projects = self._get_user_projects(phone, tenant_id)
        if not projects:
            await self.wa_send(phone, _no_projects(phone, tenant_id, spec_request),
                               channel, chat_id)
            session_manager.close(sid, "failed")
            return
        proj_list = [
            {"id": pid, "name": (p or {}).get("name", pid),
             "repos": (p or {}).get("repos", {}),
             "domain_urls": list((p or {}).get("domain_urls") or [])}
            for pid, p in projects.items()
        ]
        _requester_role = self._resolve_role(phone)
        _disc_data = session.get("data") or {}
        _disc_for_gen = {k: v for k, v in _disc_data.items()
                         if k.startswith("discovery_")}

        from v2.agents.spec_generator import generate_spec
        from v2.spec import persist_spec_bundle

        def _gen(message: str) -> dict:
            return generate_spec(
                message=message, projects=proj_list, history=[],
                user_role=_requester_role, session_id=sid, phone=phone,
                tenant_id=tenant_id, workspace_id=workspace_id,
                user_language=_user_lang, discovery=_disc_for_gen or None,
            )

        session_manager.update(sid, state="spec_generating")

        # Heartbeat: the worker loop can run several spec-gen attempts
        # (20–90s each), so keep the customer informed instead of leaving
        # them in silence after the one fork ack. Beats every ~30s; cancelled
        # the moment the loop returns so no stale beat lands on the real reply.
        _hb = _asyncio.create_task(
            self._progress_heartbeat(phone, channel, chat_id, _user_lang)
        )
        parsed: dict = {}
        outcome = None
        _ambig_holder = {"q": ""}   # intent judge writes here if the ask is ambiguous
        try:
            result = await _asyncio.to_thread(_gen, spec_request)
            if result.get("ok"):
                parsed = result.get("parsed") or {}
                # Per-gap coverage resolution → logs (2026-09-15: blocks were unexplainable).
                from v2.validators.coverage_explain import log_coverage_resolution  # noqa: PLC0415
                log_coverage_resolution(_log, sid=sid, stage="initial",
                                        spec_parsed=parsed, discovery=_disc_data)

                # ── The repair funnel: validate→evidence-feedback→regen→
                #    re-validate, bounded; never a raw failure to the customer.
                async def _llm_repass(spec_parsed, blocking, discovery):
                    # P3-T3: a repair pass that's already happening also
                    # nudges thin cross-todo contracts toward verifiable
                    # richness (WARN-only — never the reason we repair).
                    from v2.validators.spec_contract import (
                        contract_richness_violations,
                    )
                    fb = build_repair_feedback(
                        blocking, discovery,
                        contract_richness_violations(spec_parsed),
                    )
                    log_coverage_resolution(_log, sid=sid, stage="repair_round",
                                            spec_parsed=spec_parsed,
                                            discovery=discovery, blocking=blocking)
                    # 2026-10-15 (1-hour "still on it" incident, session
                    # 4f5e7a12): this repair regen runs a threaded litellm call
                    # with NO request_timeout (founder rule) — a wedged socket hung
                    # spec_gen until the 900s wall-clock cap (×2 attempts), leaving
                    # the session stuck "still on it". Guard it with the SAME
                    # progress-based stall guard the planner/executor brain calls
                    # use (NOT a hard wait_for — feedback_no_pipeline_timeouts), so
                    # a hang converts to a fast recoverable error → fall back to the
                    # un-repaired (already-valid) spec and let spec_gen COMPLETE.
                    from v2.brain import _run_brain_attempt_guarded  # noqa: PLC0415
                    try:
                        _r = await _run_brain_attempt_guarded(
                            _asyncio.to_thread(_gen, spec_request + fb),
                            label="specgen_repair_repass", stall_seconds=180)
                    except Exception as _rp_err:  # noqa: BLE001
                        _log.warning("specgen_repass_stalled",
                                     sid=sid[:12], error=type(_rp_err).__name__)
                        return spec_parsed
                    return (_r.get("parsed") or {}) if _r.get("ok") else spec_parsed

                # Detector→decider for the DROP tier: before a suspected-
                # redundant todo is deleted, the spec-author model confirms
                # it's truly a duplicate (the heuristic only detects). Cheap
                # classification-tier call; fail-safe = keep the heuristic.
                async def _verify_drops(spec_parsed, dropped, discovery):
                    from v2.brain import classify as _brain_classify
                    from v2.validators.repair import (
                        DROP_VERIFY_SYSTEM_PROMPT,
                        build_drop_verification_prompt,
                        parse_drop_verification,
                    )
                    candidate_idxs = {
                        v.todo_idx for v in dropped
                        if v.todo_idx is not None
                    }
                    prompt = build_drop_verification_prompt(
                        spec_parsed, dropped, discovery,
                    )
                    # Stall-guarded (see _llm_repass): a wedged drop-verify call
                    # must not hang spec_gen; fail-safe = keep the heuristic drops.
                    from v2.brain import _run_brain_attempt_guarded  # noqa: PLC0415
                    try:
                        _res = await _run_brain_attempt_guarded(
                            _asyncio.to_thread(
                                _brain_classify,
                                system_prompt=DROP_VERIFY_SYSTEM_PROMPT,
                                user_prompt=prompt,
                                kind="drop_verify",
                                task_type="routing",
                                session_id=sid,
                                phone=phone,
                                tenant_id=tenant_id,
                                max_tokens=500,
                            ),
                            label="specgen_drop_verify", stall_seconds=180)
                    except Exception as _dv_err:  # noqa: BLE001
                        _log.warning("specgen_drop_verify_stalled",
                                     sid=sid[:12], error=type(_dv_err).__name__)
                        return candidate_idxs
                    return parse_drop_verification(_res, candidate_idxs)

                # QUALITY v3 axis 1 — intent-coverage judge: a STRONGER model
                # (task_type=analysis) reads the original request + the spec's
                # todos and returns asks with NO covering todo. A confident miss
                # (floored) makes repair_spec regenerate (block → internal redo).
                async def _judge_intent_coverage(spec_parsed):
                    from v2.agents.intent_coverage import (
                        ambiguity_question,
                        build_coverage_prompt,
                        is_ambiguous,
                        missed_asks,
                        parse_coverage_verdict,
                    )
                    from v2.brain import classify as _brain_classify_ic
                    _sys, _usr = build_coverage_prompt(
                        spec_request, spec_parsed.get("todos") or [])
                    # Stall-guarded (see _llm_repass): a wedged intent-judge call
                    # must not hang spec_gen; the existing except returns [] (no
                    # missed asks) so repair proceeds with the spec as-is.
                    from v2.brain import _run_brain_attempt_guarded  # noqa: PLC0415
                    try:
                        _res = await _run_brain_attempt_guarded(
                            _asyncio.to_thread(
                                _brain_classify_ic,
                                system_prompt=_sys, user_prompt=_usr,
                                kind="intent_coverage", task_type="analysis",
                                session_id=sid, phone=phone, tenant_id=tenant_id,
                                max_tokens=600,
                            ),
                            label="specgen_intent_judge", stall_seconds=180)
                    except Exception:
                        return []
                    _v = parse_coverage_verdict(_res or "")
                    # Same call also flags an AMBIGUOUS request → clarify after
                    # the funnel; skip the coverage re-do (pointless while the
                    # ask itself is unclear). Zero extra LLM cost.
                    if is_ambiguous(_v):
                        _ambig_holder["q"] = ambiguity_question(_v)
                        return []
                    return missed_asks(_v)

                # Explicit-requirement protection: when on, the funnel's terminal
                # never offers to DEFER a discovery gap that maps to something the
                # customer explicitly stated (2026-07-17 dumb-clarify incident).
                # The classifier closes over the request text; flag-gated here so
                # None ⇒ legacy behaviour inside repair_spec.
                from v2.orchestration import coverage_escalation as _cov_esc2  # noqa: PLC0415
                _explicit_classifier = None
                if _cov_esc2.explicit_never_deferred_enabled(tenant_id):
                    def _explicit_classifier(_components):
                        return _cov_esc2.classify_uncovered(spec_request, _components)

                outcome = await repair_spec(
                    spec_parsed=parsed, discovery=_disc_data,
                    llm_repass=_llm_repass,
                    verify_drops=_verify_drops,
                    intent_judge=_judge_intent_coverage,
                    explicit_classifier=_explicit_classifier,
                )
        finally:
            _hb.cancel()
            try:
                await _hb
            except _asyncio.CancelledError:
                pass

        # QUALITY v3 — ambiguity → clarify (block → clarify, NOT a customer
        # error). The intent judge (above) read the request two disjoint ways;
        # ask ONE grounded question instead of shipping a guessed spec. Reuses
        # the existing clarification emitter.
        if _ambig_holder.get("q"):
            _amb_emitted = await self._emit_grounded_clarification(
                phone=phone, channel=channel, chat_id=chat_id,
                tenant_id=tenant_id, workspace_id=workspace_id,
                language=_user_lang, original_text=spec_request,
                questions=[_ambig_holder["q"]], discovery_confidence=0.0,
            )
            if _amb_emitted:
                try:
                    session_manager.close(sid, "cancelled")
                except Exception:
                    pass
                print(f"[ambiguity] clarified sid={sid[:12]} (request read 2 ways)",
                      flush=True)
                return

        if outcome is None:  # not ok: gate reject → clarify, no-defect → finding (spec_gen_reject.py)
            from v2.orchestration import spec_gen_reject as _sgr  # noqa: PLC0415
            session_manager.close(sid, await _sgr.route_for_orchestrator(
                self, result=result, session=session, spec_request=spec_request,
                lang=_user_lang, tenant_id=tenant_id, sid=sid))
            return

        _log.info("spec_gen_job.repair", sid=sid[:12], action=outcome.action,
                  attempts=outcome.attempts,
                  repairs=list(outcome.repairs_applied), **outcome.log)
        from v2.validators.coverage_explain import log_coverage_resolution  # noqa: PLC0415
        log_coverage_resolution(_log, sid=sid, stage="final", action=outcome.action,
                                spec_parsed=outcome.spec_parsed, discovery=_disc_data)

        if outcome.action == "clarify":
            # Unrepairable after the loop → ONE grounded question, answerable.
            _clar_emitted = await self._emit_grounded_clarification(
                phone=phone, channel=channel, chat_id=chat_id,
                tenant_id=tenant_id, workspace_id=workspace_id,
                language=_user_lang, original_text=spec_request,
                questions=[outcome.question],
                discovery_confidence=float(parsed.get("confidence", 0.0) or 0.0),
            )
            if _clar_emitted:
                # Same supersede rule as the discovery path: the NEW
                # clarification session owns the conversation; the session
                # this spec_gen ran under must not stay open beside it
                # (the 2026-07-02 morning pair clar_23b + clar_d9141f0 was
                # exactly this hole).
                try:
                    session_manager.close(sid, "cancelled")
                    _rscope.cancel_open_specs(sid, "superseded_by_clarification")
                    print(f"[clarify] origin session {sid[:12]} superseded "
                          f"by its clarification session", flush=True)
                except Exception as _sc_err:  # noqa: BLE001
                    print(f"[clarify] origin close failed (non-fatal): "
                          f"{_sc_err}", flush=True)
                return
            # ── SILENT-DROP GUARD (2026-07-18, sid e8ca96ea) ──────────────
            # The clarification did NOT go out — the question was phantom /
            # customer-unsafe (`no_safe_question_proceeding`), or the send hit
            # a swallowed error / a wedged queue. The OLD code fell straight to
            # `return` here, leaving the customer parked on filler progress
            # messages FOREVER (a pre-spec zombie invisible to stuck-session /
            # zombie-sweep monitoring). Never do that: send ONE honest fallback
            # ask and close the session so the customer can rephrase + re-trigger
            # instead of hanging. Both steps are best-effort and never re-raise.
            print(f"[clarify] emit returned False sid={sid[:12]} — honest "
                  f"fallback notify (no silent drop)", flush=True)
            try:
                await self.wa_send(
                    phone,
                    _localize(
                        "error_spec_needs_detail", _user_lang,
                        "🤔 I need a bit more detail to plan this precisely — "
                        "could you name the exact page/feature or rephrase it, "
                        "and I'll get right on it?"),
                    channel, chat_id)
            except Exception as _fb_err:  # noqa: BLE001
                print(f"[clarify] fallback notify failed sid={sid[:12]}: "
                      f"{_fb_err}", flush=True)
            try:
                session_manager.close(sid, "failed")
            except Exception:
                pass
            return

        # action == "ship": persist the (possibly repaired) spec + send approval.
        parsed = outcome.spec_parsed
        _disc_affected = [
            str(p).strip()
            for p in (_disc_data.get("discovery_affected_project_ids") or [])
            if str(p).strip()
        ]
        _coerce_todos_to_discovery_projects(parsed, _disc_affected, sid=sid, projects=projects)
        analysis_blob = {
            "intent": parsed.get("intent", ""),
            "per_project_analysis": parsed.get("per_project_analysis", {}),
            "reasoning": parsed.get("reasoning", ""),
            "confidence": parsed.get("confidence", 0.0),
            "llm_scope_hint": parsed.get("scope_hint", "unknown"),
            # Twin of the block above — substrate + finalize coverage_honesty.
            "acceptance_coverage_gaps": parsed.get("coverage_warnings") or [],
            "acceptance_coverage": parsed.get("acceptance_criteria_structured") or [],
            **_analysis_extras(parsed),   # dag + degraded marker (see the twin above)
        }
        bundle = persist_spec_bundle(
            session_id=sid, user_message=spec_request, tenant_id=tenant_id,
            workspace_id=workspace_id, phone=phone, channel=channel, analysis=analysis_blob,
            acceptance_criteria=parsed.get("acceptance_criteria", []),
            todos=parsed.get("todos", []),
            contracts=parsed.get("contracts", []),
            discovery=(_disc_for_gen or None),  # A+ P0: capture discovery
            generator_model=result.get("model", ""),
            generator_provider=result.get("provider", ""),
            generator_tokens_in=int(result.get("in_tokens", 0) or 0),
            generator_tokens_out=int(result.get("out_tokens", 0) or 0),
            generator_latency_ms=int(result.get("latency_ms", 0) or 0),
        )
        if not bundle:
            await self.wa_send(phone, "Could not persist the plan — please "
                               "try again.", channel, chat_id)
            session_manager.close(sid, "failed")
            return
        spec, todos = bundle["spec"], bundle["todos"]
        if await _rscope.before_plan_card(sid, spec, tenant_id):   # specgen-supersede-check
            return
        session_manager.update(sid, state="spec_pending_approval",
                               data={"spec_id": spec["id"]})
        # Human supervision (P2, shadow) — see HUMAN_SUPERVISION_PLAN.md
        from v2.supervision_wiring import assign_for_spec
        assign_for_spec(spec["id"], phone, tenant_id)
        if await _manual.close_if_all_manual(spec=spec, todos=todos, sid=sid, phone=phone, channel=channel, chat_id=chat_id, wa_send=self.wa_send, projects=projects, tenant_id=tenant_id):
            return
        from .spec_approval_ui import format_spec_approval_message
        _rq_note = await _requirements_note(spec, todos)
        msg = format_spec_approval_message(
            spec, todos, session_id=sid, projects=projects,
            nontechnical=_opener_is_nontechnical(phone, tenant_id))
        if _rq_note:
            msg = __import__("v2.requirements_coverage", fromlist=["_"]).place_note(msg, _rq_note)
        await self.wa_send(phone, msg, channel, chat_id)
        session_manager.mark_delivered(sid)

    async def _emit_grounded_clarification(
        self,
        *,
        phone: str,
        channel: str,
        chat_id: str,
        tenant_id: str,
        workspace_id: str,
        language: str,
        original_text: str,
        questions: list[str],
        discovery_confidence: float,
    ) -> bool:
        """Open a clarification session populated with discovery's own
        grounded questions and wa_send them to the customer.

        Returns True on successful emission so the caller parks. Falls
        back to False (proceed to spec_gen blind) on any failure — never
        block the spec pipeline on a clarification-send error.
        """
        if not questions:
            return False
        if __import__("v2.thread_followup", fromlist=["_"]).current():  # thread follow-up: the parent request is the context
            _log.info("clarification.skipped_thread_followup", phone_suffix=(phone or "")[-6:])
            return False

        # ── Conversation budget (2026-10-13 Example flood) ──────────────
        # This grounded path (discovery-driven, the one live in prod with
        # SQ_DISCOVERY_ENABLED=true) re-emits clarifications across SEQUENTIAL
        # sessions with NO memory of how many questions the user already
        # answered — one non-technical user got 11 questions / 5 sessions /
        # 39 min. Once the cumulative count hits the budget, stop asking and
        # proceed best-effort (return False = spec-gen blind, the exact
        # fail-open this method already uses on error). The twin check lives
        # in the cold gate (clarification/gate.py); both read the same two
        # flags so a per-tenant tune covers both paths. Never block on it.
        try:
            from clarification import state as _cbudget_state
            from clarification.gate import (
                _budget_window_min,
                _conversation_budget,
            )
            _already = _cbudget_state.recent_question_count(
                phone, tenant_id,
                within_minutes=_budget_window_min(tenant_id))
            if _already >= _conversation_budget(tenant_id):
                _log.warning(
                    "clarification.budget_reached_proceeding",
                    phone_suffix=(phone or "")[-6:],
                    asked=_already,
                )
                return False
        except Exception as _be:  # noqa: BLE001 — never block on the budget
            _log.debug(
                "clarification.budget_check_skipped",
                error=type(_be).__name__)

        # Customer-safe gate (the docstring's "last line of defence").
        # `questions` may carry LLM-generated discovery text OR a leaked
        # validator string routed through the repair funnel's clarify path
        # — both can contain internal field names / file paths / backticked
        # code. Drop any question that fails `_customer_safe_question`
        # rather than show half-internal text. If NONE survive, substitute
        # a single localized, leak-free fallback so the customer still gets
        # an answerable question instead of a mangled one.
        # Drop internal-leaking questions AND the content-free "I drafted a
        # plan… confirm exactly what should change" filler (the repeatedly-hated
        # phantom clarify). If NOTHING specific + customer-safe survives, do NOT
        # park the customer on a placeholder question — proceed to spec-gen
        # instead (I1: never block, and never ask a non-question). 2026-07-05.
        _PHANTOM = "need one detail to finalize"
        _safe_questions = [
            q for q in (_customer_safe_question(q) for q in questions)
            if q and _PHANTOM not in q
        ]
        if not _safe_questions:
            _log.warning(
                "clarification.no_safe_question_proceeding",
                phone_suffix=(phone or "")[-6:],
                dropped=len(questions),
            )
            return False
        questions = _safe_questions

        try:
            from clarification import state as _clar_state
            from clarification.gate import Ask, format_question_message
            sid = _clar_state.open_clarification(
                phone=phone,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                channel=channel,
                chat_id=chat_id,
                original_text=original_text,
                questions=questions,
                confidence=discovery_confidence,
                project_id=None,
            )
            _msg = format_question_message(
                Ask(
                    questions=questions,
                    round_number=1,
                    confidence=discovery_confidence,
                    session_id=sid,
                ),
                language=language,
            )
            await self.wa_send(phone, _msg, channel, chat_id)
            _log.info(
                "discovery.grounded_clarification_emitted",
                phone_suffix=(phone or "")[-6:],
                clar_session_id=(sid or "")[:16],
                question_count=len(questions),
                confidence=round(discovery_confidence, 2),
            )
            return True
        except Exception as _emit_err:
            _log.warning(
                "discovery.grounded_clarification_emit_failed",
                phone_suffix=(phone or "")[-6:],
                error=str(_emit_err)[:200],
            )
            return False

    async def _handle_dialogue_reply(
        self,
        *,
        session: dict,
        text: str,
        tenant_id: str,
        workspace_id: str,
        channel: str,
        chat_id: str,
    ) -> str:
        """Customer replied to a Discovery report. Classify their
        intent, route accordingly:
            confirm / ambiguous → run spec_gen with combined context
            abort               → close session
            refine / redirect   → re-run discovery with the adjustment
            question            → nudge for direction (Q&A: Slice 7d)
        """
        sid = session["id"]
        phone = session["phone"]
        data = session.get("data") or {}
        # Prefer `original_text` — the canonical, immutable first request.
        # `discovery_message` gets CLOBBERED by a follow-up (it held the
        # latest inbound, e.g. "all"), so using it as the "Original
        # request:" in the combined spec_gen prompt buried the real bug
        # report and the model saw only "all" → confidence cratered to
        # 0.10 → false REJECT/clarify (2026-06-27 incident spec_a569aae3).
        original = (
            data.get("original_text")
            or data.get("discovery_message")
            or ""
        ).strip()
        report_raw = (data.get("discovery_report_raw") or "").strip()
        reply = (text or "").strip()

        # Resolve language (used by every branch below for messaging).
        _user_lang = session_manager.reply_lang(
            phone, tenant_id, session=session,
        )

        # Resolve caller identity (same as discovery — keep them in sync)
        _user_name = ""
        _user_role = ""
        try:
            from identity.resolver import get_user as _gu
            _u = _gu(phone) or {}
            _user_name = _u.get("name", "") or ""
            _user_role = (_u.get("role") or "").lower()
        except Exception:
            pass

        # Pull the discovery report fields we already saved on session
        # data so the classifier sees what the customer is replying to.
        # Without this it has only the reply text — no plan, no
        # questions, no caller — which is why the early Slice 7
        # version classified everything as 'ambiguous → confirm'.
        _disc_summary = (data.get("discovery_summary") or "").strip()
        _disc_plan_titles: list[str] = []
        _disc_questions: list[str] = []
        try:
            import json as _j
            _raw = data.get("discovery_report_raw") or ""
            if _raw:
                _parsed = _j.loads(_raw) if isinstance(_raw, str) else _raw
                if isinstance(_parsed, dict):
                    for s in (_parsed.get("plan") or [])[:10]:
                        if isinstance(s, dict) and s.get("title"):
                            _disc_plan_titles.append(str(s["title"]))
                    for q in (_parsed.get("questions") or [])[:5]:
                        if isinstance(q, dict) and q.get("text"):
                            _disc_questions.append(str(q["text"]))
        except Exception:
            pass

        # Classify the reply. Failures degrade to "ambiguous" with
        # safe_to_proceed=False → keeps the conversation open
        # instead of shipping. The new classifier exposes
        # `safe_to_proceed` as the actual decision pivot — intent
        # alone doesn't decide whether to advance to spec_gen.
        try:
            from v2.agents.dialogue_classifier import (
                DialogueDecision,
                classify_dialogue_reply,
            )
            intent_result = await classify_dialogue_reply(
                reply,
                language=_user_lang,
                discovery_summary=_disc_summary,
                discovery_plan=_disc_plan_titles,
                discovery_questions=_disc_questions,
                user_name=_user_name,
                user_role=_user_role,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
        except Exception as _cls_err:
            _log.warning(
                "dialogue.classify_failed",
                sid=sid[:12], error=str(_cls_err)[:200],
            )
            from v2.agents.dialogue_classifier import DialogueDecision
            intent_result = DialogueDecision(
                intent="ambiguous", safe_to_proceed=False,
            )

        # ── Abort ─────────────────────────────────────────────────
        if intent_result.intent == "abort":
            session_manager.close(sid, "cancelled")
            try:
                _msg = (
                    "🚫 تم الإلغاء. أرسل مهمة جديدة عندما تكون مستعدًا."
                    if _user_lang.startswith("ar")
                    else "🚫 Cancelled. Send a fresh task when you're ready."
                )
                await self.wa_send(phone, _msg, channel, chat_id)
            except Exception:
                pass
            return ""

        # ── Question / Answer / Ambiguous — keep dialogue open ────
        # `answer` is when the customer answered one of Discovery's
        # open questions but didn't give a green light to ship.
        # `question` and `ambiguous` likewise stay in dialogue — the
        # classifier guarantees safe_to_proceed=False for all three.
        if intent_result.intent in {"question", "answer", "ambiguous"} or not intent_result.safe_to_proceed:
            # If the customer is asking, nudge for a direction. If
            # they're answering a question, stash the answers as
            # follow-up context and re-run discovery so the next
            # report incorporates the new information.
            if intent_result.intent == "answer" or intent_result.answers:
                # Treat as a refine: the answers feed the next pass.
                new_message = original
                if intent_result.answers:
                    new_message = (
                        f"{original}\n\n[Customer's answers to your "
                        f"questions: {' | '.join(intent_result.answers)}]"
                    )
                elif intent_result.feedback_text:
                    new_message = (
                        f"{original}\n\n[Customer follow-up: "
                        f"{intent_result.feedback_text}]"
                    )
                session_manager.update(
                    sid, data={
                        "discovery_message": new_message,
                        "discovery_in_flight": True,
                    },
                )
                projects = self._get_user_projects(phone, tenant_id)
                if not projects:
                    session_manager.close(sid, "failed")
                    return _no_projects(phone, tenant_id)
                await self._run_discovery_phase(
                    session=session, sid=sid,
                    text=new_message,
                    phone=phone, channel=channel, chat_id=chat_id,
                    projects=projects, language=_user_lang,
                    tenant_id=tenant_id, workspace_id=workspace_id,
                )
                return ""

            # question / ambiguous without answers — nudge for a
            # direction without auto-advancing.
            try:
                _msg = (
                    "أفضّل ألا أرتجل — أعطني توجيهًا (`ابدأ` / تعديل / "
                    "`إلغاء`) وسأكمل. الخطة في الأعلى هي ما لدي."
                    if _user_lang.startswith("ar")
                    else "I'd rather not improvise — give me a direction "
                    "(`go` / refine / `cancel`) and I'll proceed. The "
                    "plan above is what I have to act on."
                )
                await self.wa_send(phone, _msg, channel, chat_id)
            except Exception:
                pass
            return ""

        # ── Refine / Redirect — re-run discovery with adjustment ──
        if intent_result.intent in {"refine", "redirect"}:
            new_message = original
            adj = intent_result.feedback_text or reply
            if adj:
                new_message = f"{original}\n\n[Customer follow-up: {adj}]"
            session_manager.update(
                sid,
                data={
                    "discovery_message": new_message,
                    "discovery_in_flight": True,
                },
            )
            projects = self._get_user_projects(phone, tenant_id)
            if not projects:
                session_manager.close(sid, "failed")
                return _no_projects(phone, tenant_id)
            await self._run_discovery_phase(
                session=session, sid=sid,
                text=new_message,
                phone=phone, channel=channel, chat_id=chat_id,
                projects=projects, language=_user_lang,
                tenant_id=tenant_id, workspace_id=workspace_id,
            )
            return ""

        # ── Confirm (and ambiguous fallback) — to spec_gen ────────
        # Build the combined message: original + report + reply.
        combined_parts = []
        if original:
            combined_parts.append(f"Original request:\n{original}")
        if report_raw:
            combined_parts.append(
                "Discovery findings (your read of the codebase):\n"
                + report_raw
            )
        combined_parts.append(
            "Customer's reply to the discovery report:\n" + reply
        )
        if intent_result.feedback_text and intent_result.feedback_text != reply:
            combined_parts.append(
                "Customer's preference within that reply:\n"
                + intent_result.feedback_text
            )
        if intent_result.answers:
            combined_parts.append(
                "Customer's answers to discovery questions:\n"
                + "\n".join(f"- {a}" for a in intent_result.answers)
            )
        combined_message = "\n\n---\n\n".join(combined_parts)

        # Resolve projects (same as _handle_new_message).
        projects = self._get_user_projects(phone, tenant_id)
        if not projects:
            session_manager.close(sid, "failed")
            return _no_projects(phone, tenant_id)

        # Move state forward and call into the rest of the pipeline.
        # We piggy-back on _handle_new_message's body by clearing the
        # discovery flag and re-routing — but to avoid double-discovery
        # we flag this as "post-dialogue" so the discovery skip kicks
        # in at the top of the new-message handler.
        session_manager.update(
            sid,
            data={"discovery_in_flight": False, "post_dialogue": True},
        )
        # Reuse the existing path. Discovery is skipped because
        # `post_dialogue=True` is checked inside _discovery_enabled
        # via the session, OR we just re-call _handle_new_message
        # with state reset. Simplest: just call the legacy path with
        # the combined message.
        return await self._handle_new_message_post_discovery(
            session=session,
            text=combined_message,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            channel=channel,
            chat_id=chat_id,
            projects=projects,
        )

    async def _handle_new_message_post_discovery(
        self,
        *,
        session: dict,
        text: str,
        tenant_id: str,
        workspace_id: str,
        channel: str,
        chat_id: str,
        projects: dict,
    ) -> str:
        """Continuation point after dialogue confirm. Mirrors
        _handle_new_message from step 3 onward but reuses the existing
        session — no new session is created, no second Discovery runs.

        Kept as a separate method (not a flag inside _handle_new_message)
        so the discovery short-circuit at the top can stay simple."""
        sid = session["id"]
        phone = session["phone"]
        session_manager.add_message(sid, "user", text[:8000])
        session_manager.update(sid, state="spec_generating")

        # ── Signal backfill on the continuation path (2026-07-10) ────────
        # This path (dialogue confirm → spec_gen) does NOT re-run
        # `_classify_and_persist_scope`, so a bug report that arrived with a
        # concrete reproducible symptom but classified as "unknown"/"feature"
        # on the keyword heuristic would reach spec_gen with NO
        # `discovery_failure_signal` → the reproduce-verify gate skips
        # (`probe_none`). Backfill the signal from the ORIGINAL request text
        # here, but only when it isn't already present (idempotent — never
        # clobber a prior confident classification). Anchors on the immutable
        # first request, not the (possibly terse) confirmation reply.
        try:
            _cont_data = session.get("data") or {}
            if not (_cont_data.get("discovery_failure_signal")):
                _orig_task = (
                    _cont_data.get("original_text")
                    or _cont_data.get("discovery_message")
                    or text
                ).strip()
                _is_bug_signal, _sig_dict = _detect_failure_signal(_orig_task)
                if _is_bug_signal:
                    _backfill = {"discovery_failure_signal": _sig_dict}
                    # Only promote scope to "bug" when it wasn't already a
                    # confident bug — this ADDS a stronger trigger without
                    # overriding a genuine cross-project bug already gated on.
                    if _effective_bug_scope(session) != "bug":
                        _backfill.update({
                            "discovery_scope_class": "bug",
                            "discovery_scope_confidence": _SCOPE_SIGNAL_BUG_CONF,
                            "discovery_scope_source": "signal",
                        })
                    session_manager.update(sid, data=_backfill)
                    session["data"] = {**_cont_data, **_backfill}
                    _log.info(
                        "scope_class.signal_backfilled_post_discovery",
                        sid=sid[:12],
                    )
        except Exception as _bf_err:  # noqa: BLE001
            _log.warning(
                "scope_class.post_discovery_backfill_failed",
                sid=sid[:12],
                error=f"{type(_bf_err).__name__}: {str(_bf_err)[:160]}",
            )

        from v2.agents.spec_generator import generate_spec
        from v2.pipeline_log import (
            spec_result,
            stage_failed,
            stage_start,
        )
        from v2.spec import persist_spec_bundle

        stage_start(
            "SPEC_GENERATION_POST_DIALOGUE",
            session_id=sid[:12], projects=len(projects),
        )

        _user_lang = session_manager.reply_lang(
            phone, tenant_id, session=session,
        )

        proj_list = [
            {
                "id": pid,
                "name": (p or {}).get("name", pid),
                "repos": (p or {}).get("repos", {}),
                "domain_urls": list((p or {}).get("domain_urls") or []),
            }
            for pid, p in projects.items()
        ]

        # Inject the grounded discovery report into the spec_gen
        # prompt. Without this, spec_gen runs blind on the customer's
        # reply alone and hallucinates wrong stacks/files (PR #10 wrote
        # `.py` paths for a bug discovery had pinned to a `.cs` file).
        # See report_validator soft-fail changes — even partial reports
        # now reach this path with valid findings + plan attached.
        _data = session.get("data") or {}
        _disc_raw = (_data.get("discovery_report_raw") or "").strip()
        _disc_warnings = (_data.get("discovery_validator_warnings") or "").strip()
        _disc_affected = [
            str(p).strip() for p in (_data.get("discovery_affected_project_ids") or [])
            if str(p).strip()
        ]
        _orig_msg = (_data.get("discovery_message") or "").strip()
        if _disc_raw:
            enriched_message = (
                f"ORIGINAL_TASK:\n{_orig_msg or text}\n\n"
                f"CUSTOMER_REPLY:\n{text}\n\n"
                f"DISCOVERY_REPORT (grounded investigation results — "
                f"use these findings; do NOT contradict them; the "
                f"affected_project_ids and findings[].file are "
                f"authoritative):\n{_disc_raw[:6000]}\n"
            )
            if _disc_affected:
                enriched_message += (
                    f"\nAUTHORITATIVE_AFFECTED_PROJECT_IDS "
                    f"(set by atlas-grounded discovery — every todo's "
                    f"`edit_project_ids` MUST be a subset of this list; "
                    f"do NOT route work to any other project):\n"
                    f"{_j.dumps(_disc_affected)}\n"
                )
            if _disc_warnings:
                enriched_message += (
                    f"\nNOTE: discovery had warnings — "
                    f"{_disc_warnings[:400]}\n"
                )
        else:
            enriched_message = text

        try:
            result = await asyncio.to_thread(
                generate_spec,
                message=enriched_message,
                projects=proj_list,
                history=[],
                user_role=self._resolve_role(phone),
                session_id=sid,
                phone=phone,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                user_language=_user_lang,
            )
        except Exception as _gx:
            stage_failed("SPEC_GENERATION_POST_DIALOGUE", error=str(_gx))
            _log.error(
                "spec_gen_post_dialogue.crashed",
                sid=sid[:16], error=str(_gx),
            )
            session_manager.close(sid, "failed")
            return "⚠️ Could not generate the spec. Please try again."

        if not result.get("ok"):
            session_manager.close(sid, "failed")
            return f"⚠️ {(result.get('error') or 'spec generation failed')[:200]}"

        parsed = result.get("parsed", {}) or {}

        # ── Post-spec_gen backstops (2026-05-27) ────────────────────
        # Same shadow validator + inventory / duplicate-work / routing
        # contradiction backstops that `_handle_new_message` runs.
        # Centralized in `_apply_post_specgen_backstops` so a customer
        # reply that lands on the post-discovery path gets identical
        # protection. The S-50KTPW incident shipped 4 duplicate-of-
        # complete todos and dropped Main App because this path had
        # NONE of the backstops before this commit.
        result, parsed = await self._apply_post_specgen_backstops(
            result=result, parsed=parsed, sid=sid,
            disc_data=_data, disc_affected=_disc_affected,
            spec_gen_message=enriched_message,
            proj_list=proj_list,
            requester_role=self._resolve_role(phone),
            phone=phone, tenant_id=tenant_id,
            workspace_id=workspace_id,
            user_language=_user_lang,
        )

        # HARD coverage gate (2026-06-17): refuse to ship an under-covering
        # spec on the post-discovery path too. See _enforce_coverage_gate.
        # This path ships unconditionally after the backstops, so the gate
        # must close the session itself on a block.
        result = self._enforce_coverage_gate(
            result=result, parsed=parsed, disc_data=_data, sid=sid,
        )
        if not result.get("ok"):
            session_manager.close(sid, "failed")
            return f"⚠️ {(result.get('error') or 'spec generation failed')[:200]}"

        # Atlas-grounded project_ids enforcement (fix #4 + #5) — see
        # `_coerce_todos_to_discovery_projects` docstring.
        _coerce_todos_to_discovery_projects(
            parsed, _disc_affected, sid=sid, projects=projects,
        )
        try:
            from v2.agents.design_grounding import extract_design_grounding  # noqa: PLC0415
            _grounding = await extract_design_grounding(parsed, proj_list)
            if _grounding:
                _existing_data = session.get("data") or {}
                _existing_data["design_grounding"] = _grounding
                session_manager.update(sid, data=_existing_data)
                print(
                    f"[spec_orch] design_grounding extracted: "
                    f"brand={_grounding.get('brand_source_pid')} "
                    f"colors={len(_grounding.get('tokens', {}).get('colors', {}))} "
                    f"fonts={len(_grounding.get('tokens', {}).get('fonts', []))} "
                    f"tw_prefix={_grounding.get('tailwind', {}).get('prefix') or ''!r}",
                    flush=True,
                )
            else:
                print(
                    f"[spec_orch] design_grounding skipped: "
                    f"sid={sid[:12]} (not UI rebuild OR no brand source OR no GH access)",
                    flush=True,
                )
        except Exception as _grd_err:
            # Fail-soft: grounding is enrichment, never gate persistence.
            print(
                f"[spec_orch] design_grounding extraction crashed (continuing): "
                f"{type(_grd_err).__name__}: {_grd_err}",
                flush=True,
            )

        bundle = persist_spec_bundle(
            session_id=sid,
            user_message=text,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            phone=phone,
            channel=channel,
            # dag + degraded marker: no `specs` column holds them and THIS
            # path dropped both, so a degraded multi-project spec ran its
            # cross-project todos in parallel (2026-09-07 hunt)
            analysis=_analysis_with_extras(parsed),
            acceptance_criteria=parsed.get("acceptance_criteria", []),
            todos=parsed.get("todos", []),
            contracts=parsed.get("contracts", []),
            generator_model=result.get("model", ""),
            generator_provider=result.get("provider", ""),
            generator_tokens_in=result.get("tokens_in", 0),
            generator_tokens_out=result.get("tokens_out", 0),
            generator_latency_ms=int(result.get("latency_ms", 0) or 0),
            generator_error=result.get("error", ""),
        )
        if not bundle:
            session_manager.close(sid, "failed")
            return "⚠️ Spec persisted but bundle was empty. Please retry."

        spec = bundle["spec"]
        todos = bundle["todos"]
        spec_result(
            spec_id=spec["id"],
            intent=parsed.get("intent", ""),
            scope=parsed.get("scope_hint", "?"),
            todo_count=len(todos),
            todos=todos,
        )
        session_manager.update(
            sid, state="spec_pending_approval",
            data={"spec_id": spec["id"]},
        )

        # Human supervision (P2, shadow) — see HUMAN_SUPERVISION_PLAN.md
        from v2.supervision_wiring import assign_for_spec
        assign_for_spec(spec["id"], phone, tenant_id)

        if await _manual.close_if_all_manual(spec=spec, todos=todos, sid=sid, phone=phone, channel=channel, chat_id=chat_id, wa_send=self.wa_send, projects=projects, tenant_id=tenant_id):
            return ""
        from .spec_approval_ui import format_spec_approval_message
        _rq_note = await _requirements_note(spec, todos)
        msg = format_spec_approval_message(
            spec, todos, session_id=sid, projects=projects,
            nontechnical=_opener_is_nontechnical(phone, tenant_id),
        )
        if _rq_note:
            msg = __import__("v2.requirements_coverage", fromlist=["_"]).place_note(msg, _rq_note)
        try:
            await self.wa_send(phone, msg, channel, chat_id)
            session_manager.mark_delivered(sid)
        except Exception as _send_err:
            _log.error(
                "spec_post_dialogue.approval_send_failed",
                sid=sid[:12], error=str(_send_err)[:200],
            )
            return "Failed to send the spec. Reply 'retry' to regenerate."

        return ""

    # ═════════════════════════════════════════════════════════════════
    # Routing an active spec-flow session
    # ═════════════════════════════════════════════════════════════════

    # ═════════════════════════════════════════════════════════════════
    # States where user input is IGNORED except cancel. Spec is busy,
    # orchestrator can't safely change direction mid-flight — the only
    # legal user action is to abort.
    # ═════════════════════════════════════════════════════════════════
    _WORK_STATES: frozenset[str] = frozenset({
        "spec_generating",
        "analyzing",
        "classifying",
        "planning",
        "executing",
        "sprint_breaking_down",
        "sprint_executing",
        # spec_pipeline work states — input ignored except cancel
        "spec_analyzing_todos",
        "spec_planning_milestones",
        "spec_executing_parallel",
    })

    async def _route_session(
        self, session: dict, text: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        sid = session["id"]
        phone = session["phone"]
        state = session.get("state", "")

        # ── Continue-or-Cancel reply path ─────────────────────────────
        # Session was prompted by either:
        #   - Recovery sweep after 6h idle on a parked gate, or
        #   - Fresh-task message arriving on a parked gate (below)
        # User's reply ("1" / "2" / continue / cancel) is dispatched here.
        if state == "waiting_for_continue_or_new":
            return await self._handle_continue_or_new(session, text, tenant_id, workspace_id, channel, chat_id)

        # ── /feature collaborative-design refine reply ────────────────
        # Interactive state (NOT a _WORK_STATE): each plain reply refines the
        # design or triggers the build. One owner of the loop — v2.feature_design.
        if state in ("feature_designing", "project_kickoff", "project_review"):  # + Projects
            from v2.interactive_routes import refine_handler
            return await refine_handler(state)(
                session, text, channel=channel, chat_id=chat_id,
                wa_send=self.wa_send,
            )
        if state == _pp.SPEC_AWAITING_PLANNER_ANSWER:
            return await _pp.handle_planner_answer(self, session, text, channel, chat_id)
        if (_ux := await _sux.on_route_session(self, session, text, tenant_id, channel, chat_id)) is not None:
            return _ux  # honest recovery line + duplicate-request guard

        # ── Work states: never call the LLM router here ───────────────
        # Busy states must return fast. Calling an LLM classifier while
        # another LLM/job is already running is exactly how Slack/WhatsApp
        # users end up with silence/timeouts. Only allow explicit cancel;
        # everything else gets a short "working" response.
        if state in self._WORK_STATES:
            btn = current_button_action()
            text_norm = (text or "").strip().lower()
            looks_like_cancel = _pp.looks_like_cancel(btn, text)
            if looks_like_cancel:
                self._cancel_execution(session)
                msg = "Cancelling. In-flight work may finish, but no new todos will start."
                # Cancel intent always replies — explicit user action.
                _should_send_busy = True
            else:
                msg = "🚧 Still working. Send ❌ Cancel if you want to stop it."
                # ── 2026-06-02 busy-state throttle ──
                # Suppress this message when we've already replied to
                # a busy-state ping for this phone within the last 30s.
                # Pre-fix this fired on every re-send while the agent
                # was generating a spec — combined with main.py's
                # `📥 Received` ack and spec_orchestrator's per-stage
                # heartbeat chatter, the customer saw 3 streams of
                # interleaved messages and rightfully thought the
                # agent had gone insane. Now: silent for the first 30s
                # after the prior busy reply, ONE combined message
                # afterwards.
                try:
                    from main import _claim_busy_reply_slot  # noqa: PLC0415
                    _should_send_busy = _claim_busy_reply_slot(phone)
                except Exception:
                    # If the import fails (e.g. tests stub main) just
                    # send — same behavior as before this fix.
                    _should_send_busy = True
            if _should_send_busy:
                try:
                    asyncio.create_task(self.wa_send(phone, msg, channel, chat_id))
                except Exception as _we:
                    _log.warning(
                        "work_state.async_send_failed",
                        error=str(_we),
                        phone_suffix=(phone or "")[-6:],
                    )
            return ""

        # ── LLM intent router ─────────────────────────────────────────
        # On parked gates AND work states (when not a button click),
        # classify the message via the LLM intent router. The result
        # routes the following branches:
        #   - status / question → answer in user's language (no LLM
        #     spec gen)
        #   - scope_add         → ack + prompt for confirmation
        #   - new_task          → fire Continue-or-Cancel prompt
        #   - cancel (work)     → cancel execution path
        #   - approve/revise/cancel at parked gate → fall through to
        #     existing gate handler (which re-parses; rule layer is the
        #     safety net)
        #   - other / low confidence → existing rule-based fallback
        # Button clicks bypass — explicit intent already encoded in the
        # action_dispatch contextvar.
        #
        # Open feedback window bypass (live 2026-07-20 11:58Z): after 📝
        # the user was EXPLICITLY told "type your feedback below" — the
        # window was open in `confirming` phase waiting for free text.
        # The user typed "ايضا في الل landing page"; the intent router
        # classified it INTENT_SCOPE_ADD and _handle_scope_add consumed
        # it, so the feedback buffer stayed empty and 120s later the
        # revise dropped with "No feedback received". While a window is
        # confirming, free text IS the answer to our own prompt — route
        # it straight to the gate handler (which parses ✅/❌ itself and
        # appends everything else as feedback). Skipping the classifier
        # here also removes its 2-12s latency from the feedback path.
        _win_confirming = False
        if state in (
            "spec_pending_confirmation",
            "spec_todos_pending_confirmation",
            "spec_plans_pending_confirmation",
        ):
            try:
                from .feedback_window import get_window as _fw_get
                _pi_open = _fw_get(sid)
                _win_confirming = bool(
                    _pi_open and _pi_open.phase == "confirming"
                )
            except Exception as _fw_err:
                _log.warning(
                    "routing.window_check_failed",
                    error=str(_fw_err)[:120],
                    session_id=sid[:16],
                )
                _win_confirming = False
        _intent = None
        if not current_button_action() and not _win_confirming and (
            state in PARKED_GATE_STATES or state in self._WORK_STATES
        ):
            # 2026-07-04 signup incident (spec_0c9e3279): the routing LLM
            # took 12.6s to classify a parked-gate reply. During that
            # window the user saw only the throttled "still working"
            # heartbeat, judged the session dead, and cancelled a spec
            # that was actually fine. Fire a fast, best-effort "got your
            # message" ack BEFORE the slow classify so a parked gate
            # never looks idle. Parked gates only — work states already
            # own a busy-throttle below; button clicks are instant.
            if state in PARKED_GATE_STATES:
                self._ack_reply_received(session, channel, chat_id, text)
            _intent = await self._classify_session_intent(
                session, text, state, tenant_id,
            )
            # Handle the intents that have NEW dedicated branches.
            if _intent and _intent.is_actionable():
                from v2.intent_router import (
                    INTENT_NEW_TASK,
                    INTENT_QUESTION,
                    INTENT_SCOPE_ADD,
                    INTENT_STATUS,
                )
                if _intent.intent in (INTENT_QUESTION, INTENT_STATUS):
                    return await self._handle_status_question(
                        session, _intent, channel, chat_id,
                    )
                if _intent.intent == INTENT_SCOPE_ADD:
                    # At the SPEC approval/confirmation gate the spec is
                    # NOT executing — there is no "current task" to queue a
                    # follow-up after. Adding scope to an un-approved spec
                    # IS a revise: regenerate with the addition folded in.
                    # 2026-07-22 incident: "I'll queue this as a follow-up
                    # after the current task ships" fired at
                    # spec_pending_approval, stranding the user's scope note
                    # ("Admin Panel and New Panel") as a phantom post-ship
                    # follow-up for a task that had not even been approved.
                    # Only queue-for-later when work is genuinely in flight.
                    if state in ("spec_pending_approval",
                                 "spec_pending_confirmation"):
                        return self._open_confirmation_window(
                            session,
                            action="revise",
                            scope="all",
                            points=[],
                            feedback=(_intent.feedback or text or ""),
                        )
                    return await self._handle_scope_add(
                        session, _intent, text, channel, chat_id,
                    )
                if _intent.intent == INTENT_NEW_TASK:
                    # Same UX as the heuristic: surface the parked task
                    # to the user and let them choose.
                    if state in PARKED_GATE_STATES:
                        return await self._fire_continue_or_cancel_prompt(
                            session, text, channel, chat_id,
                        )
                    # In a work state, treat as info — caller wants
                    # something new but we can't safely interrupt work.
                    return await self._handle_status_question(
                        session, _intent, channel, chat_id,
                    )

        # ── Fresh-task-on-parked-gate fallback (rule-based) ───────────
        # The LLM router catches the new_task case above with high
        # confidence. The rule layer below is the safety net for the
        # remaining cases where the LLM was unsure (intent=other, or
        # confidence below threshold).
        #
        # 2026-05-07 customer incident: "retry" was classified as
        # INTENT_REVISE with confidence 0.70 — below the 0.75 actionable
        # threshold. is_actionable() returned False, so the rule layer
        # below caught it and fired continue-or-cancel. The customer
        # never got their retry. They thought "nothing happened".
        #
        # Fix: when LLM clearly identifies a *response to the current
        # parked gate* (revise/approve/approve_some/cancel) at any
        # reasonable confidence (>= 0.5), trust it — don't intercept.
        # Those intents are exactly what the parked-state handlers
        # (on_preview_reply / _handle_spec_approval / etc.) expect.
        # The continue-or-cancel prompt is meant for "user wants
        # something else", not "user is replying to the parked gate".
        from v2.intent_router import (  # noqa: PLC0415
            INTENT_APPROVE,
            INTENT_APPROVE_SOME,
            INTENT_CANCEL,
            INTENT_REVISE,
        )
        _PARKED_GATE_RESPONSE_INTENTS = (
            INTENT_REVISE, INTENT_APPROVE, INTENT_APPROVE_SOME, INTENT_CANCEL,
        )
        _intent_responds_to_gate = bool(
            _intent
            and _intent.intent in _PARKED_GATE_RESPONSE_INTENTS
            and (_intent.confidence or 0) >= 0.5
        )

        if (state in PARKED_GATE_STATES
                and not current_button_action()
                and not _win_confirming
                and not _looks_like_approval_grammar(text)
                and not _intent_responds_to_gate):
            return await self._fire_continue_or_cancel_prompt(
                session, text, channel, chat_id,
            )

        # ── Discovery dialogue gate (Slice 7) ──────────────────────────
        # Customer replied to a Discovery report. Re-enter the spec
        # generation flow with the report + their reply combined as
        # context. This is the single entry point for "yes, go" /
        # "actually do X first" / "answer to Q1" — Slice 7c's
        # dialogue classifier slots in here later for richer routing.
        if state == "spec_awaiting_dialogue":
            return await self._handle_dialogue_reply(
                session=session, text=text,
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )

        # ── Preview approval gate ──────────────────────────────────────
        if state == "spec_awaiting_preview_approval":
            from v2.orchestration.spec_pipeline import on_preview_reply
            return await on_preview_reply(
                session=session, text=text, wa_send=self.wa_send,
                channel=channel, chat_id=chat_id,
            )

        # ── Spec-level approval + confirmation (gate 1 of 3) ──────────
        if state == "spec_pending_confirmation":
            return await self._handle_confirmation(
                session, text, tenant_id, workspace_id, channel, chat_id,
            )

        if state == "spec_pending_approval":
            return await self._handle_spec_approval(
                session, text, tenant_id, workspace_id, channel, chat_id,
            )

        # ── Analyses-batch gate (gate 2 of 3) ─────────────────────────
        if state == "spec_todos_pending_approval":
            return await self._handle_pipeline_gate(
                session, text, stage="analyses",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        if state == "spec_todos_pending_confirmation":
            return await self._handle_pipeline_confirmation(
                session, text, stage="analyses",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )

        # ── Plans-batch gate (gate 3 of 3) ────────────────────────────
        if state == "spec_plans_pending_approval":
            return await self._handle_pipeline_gate(
                session, text, stage="plans",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        if state == "spec_plans_pending_confirmation":
            return await self._handle_pipeline_confirmation(
                session, text, stage="plans",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )

        if state in ("completed", "failed", "cancelled", "partial_success"):
            # Terminal — a new message should start a fresh session.
            session_manager.close(sid, "expired")
            return await self._handle_new_message(
                phone, text, channel, chat_id, tenant_id, workspace_id,
            )

        # Unknown state — log loudly and respond, never silent-drop.
        try:
            _log.error(
                "spec_orchestrator.unknown_state",
                session_id=sid[:16],
                state=state,
                phone_suffix=(phone or "")[-6:],
                **text_meta(text),
            )
        except Exception:
            print(
                f"[spec_orchestrator] UNKNOWN STATE {state!r} for "
                f"session {sid[:8]} — input dropped: {text_tag(text)}",
                flush=True,
            )
        return (
            "I'm in an unexpected state — please send ❌ Cancel to "
            "reset and start fresh."
        )

    # ═════════════════════════════════════════════════════════════════
    # LLM-driven intent classification + new conversational branches
    # (status questions, scope adds). See v2/intent_router.py for the
    # classifier. These methods are invoked from _route_session when the
    # router returns INTENT_QUESTION / INTENT_STATUS / INTENT_SCOPE_ADD.
    # ═════════════════════════════════════════════════════════════════

    def _ack_reply_received(
        self, session: dict, channel: str, chat_id: str, text: str = "",
    ) -> None:
        """Fire a fast, best-effort "message received" ack before a slow
        parked-gate classification, so the session never looks idle while
        the routing LLM runs (can take 10s+). Throttled per-phone to 8s so
        rapid re-sends don't spam. Never blocks, never raises — a failed
        ack must not affect routing.
        """
        # A bare ✅ / ❌ / yes is answered by the gate itself ("✅ On it — started") within a second: the
        # "📝 Got it — one moment…" bubble right before it is noise (live run #2, squadsi/sandbox#2).
        if _is_orphan_approval_token(text):
            return
        phone = session.get("phone", "") or ""
        try:
            now = time.monotonic()
            last = self._ack_sent_at.get(phone, 0.0)
            if now - last < 8.0:
                return
            self._ack_sent_at[phone] = now
        except Exception:
            # Throttle bookkeeping is best-effort; on any error just send.
            pass

        _lang = session_manager.reply_lang(phone, session=session)

        msg = _localize(
            "progress_reply_received", _lang,
            fallback="📝 قرأت رسالتك، لحظة…" if _lang == "ar"
            else "📝 Got it — one moment…",
        )
        try:
            asyncio.create_task(self.wa_send(phone, msg, channel, chat_id))
        except Exception as _ack_err:
            _log.warning(
                "intent.ack_send_failed",
                error=str(_ack_err),
                phone_suffix=phone[-6:],
            )

    async def _classify_session_intent(
        self, session: dict, text: str, state: str, tenant_id: str,
    ) -> Optional[Any]:
        """Run the intent router with conversation context. Returns
        IntentResult or None if classification fails completely (caller
        falls back to rule-based dispatch)."""
        try:
            from v2.intent_router import classify_with_fallback
        except Exception as _ie:
            _log.warning("intent_router.import_failed", error=str(_ie))
            return None

        sid = session["id"]
        phone = session.get("phone", "")

        # Pull the user's lang from the cache populated upstream by
        # main.py before this code ran.
        _lang = session_manager.reply_lang(phone, session=session)

        # Pull task summary from the spec row when available — gives
        # the LLM context to tell `revise` from `new_task`.
        _task_summary = ""
        try:
            data = session.get("data") or {}
            if isinstance(data, str):
                data = _j.loads(data)
            spec_id = (data or {}).get("spec_id") or ""
            if spec_id:
                from v2.spec import get_spec as _get_spec
                spec_row = _get_spec(spec_id)
                if spec_row:
                    _task_summary = (spec_row.get("user_message") or "").strip()[:200]
        except Exception:
            pass

        # Recent conversation turns (best-effort).
        _recent: list[dict] = []
        try:
            _msgs = session.get("messages") or []
            for m in (_msgs or [])[-3:]:
                if isinstance(m, dict):
                    _recent.append({
                        "role": m.get("role", ""),
                        "content": (m.get("content") or "")[:200],
                    })
        except Exception:
            pass

        # Number of approval points exposed at this gate, when applicable.
        # For spec_pending_approval it's number of todos; we don't count
        # them precisely here — the LLM uses it as a hint, not a hard
        # constraint.
        _points = 0
        try:
            _points = int(session.get("data", {}).get("approval_points", 0))
        except Exception:
            _points = 0

        # ── Phase 1 scope-override fix (2026-06-24) ──────────────────
        # When the scope_contract flag is on, hand the classifier the
        # workspace project catalog so it can resolve a deterministic
        # ScopeContract from the reply (e.g. "I only want the
        # endpoints!"). This method only runs in PARKED_GATE/WORK states
        # — the user is replying to an ACTIVE task — so a narrowing here
        # is a HARD lock (is_user_reply=True), which downstream stages
        # may not silently override. Catalog fetch is gated by the flag
        # so the off-path keeps its original cost profile.
        _scope_projects = None
        _is_reply = state in PARKED_GATE_STATES or state in self._WORK_STATES
        try:
            from v2.feature_flags import is_enabled as _ff_enabled
            if _ff_enabled("scope_contract", tenant_id):
                _projects = self._get_user_projects(phone, tenant_id)
                _scope_projects = [
                    {
                        "id": pid,
                        "name": (p or {}).get("name", pid),
                        "repos": (p or {}).get("repos", {}),
                        "domain_urls": list((p or {}).get("domain_urls") or []),
                    }
                    for pid, p in (_projects or {}).items()
                ]
        except Exception as _spe:
            _log.warning(
                "intent_router.scope_catalog_fetch_failed",
                error=str(_spe),
                phone_suffix=(phone or "")[-6:],
            )
            _scope_projects = None

        try:
            return _ad.remember_intent(sid, classify_with_fallback(
                text=text,
                state=state,
                task_summary=_task_summary,
                last_messages=_recent,
                lang=_lang,
                available_points=_points,
                session_id=sid,
                phone=phone,
                tenant_id=tenant_id,
                projects=_scope_projects,
                is_user_reply=_is_reply,
            ))
        except Exception as _ce:
            _log.warning(
                "intent_router.classify_top_level_failed",
                error=str(_ce),
                phone_suffix=(phone or "")[-6:],
            )
            return None

    async def _handle_status_question(
        self, session: dict, intent: Any, channel: str, chat_id: str,
    ) -> str:
        """Respond to a 'what are you doing / what's the status' question.

        Plain-language status in the user's language, fired async via
        wa_send so the HTTP response races back to the bridge before
        Slack's webhook timeout.
        """
        sid = session["id"]
        phone = session.get("phone", "")
        state = (session.get("state") or "").replace("_", " ")

        _lang = session_manager.reply_lang(phone, session=session)

        # Localized status template — single key for now; future
        # iterations can vary per state. Keep the message human; no
        # internal state names like `spec_generating` leaked verbatim.
        _state_human = {
            "spec generating": _localize("progress_drafting_plan", _lang)
                                or "Drafting the plan",
            "spec pending approval": _localize("progress_almost_ready", _lang)
                                or "Awaiting your approval",
            "spec todos pending approval": _localize("progress_almost_ready", _lang)
                                or "Awaiting your approval",
            "spec plans pending approval": _localize("progress_almost_ready", _lang)
                                or "Awaiting your approval",
            "spec analyzing todos": _localize("progress_reading_code", _lang)
                                or "Reading your projects",
            "spec planning milestones": _localize("progress_drafting_plan", _lang)
                                or "Drafting the plan",
            "spec executing parallel": _localize("progress_still_working", _lang)
                                or "Executing the work",
        }.get(state, _localize("progress_still_working", _lang)
                    or "Still working")

        msg = f"📊 {_state_human}"
        try:
            asyncio.create_task(self.wa_send(phone, msg, channel, chat_id))
        except Exception as _se:
            _log.warning(
                "status_answer.send_failed",
                error=str(_se),
                phone_suffix=(phone or "")[-6:],
            )
        _log.info(
            "intent.status_answered",
            session_id=sid[:16],
            state=session.get("state", ""),
            phone_suffix=(phone or "")[-6:],
        )
        return ""  # handled via wa_send

    async def _handle_scope_add(
        self, session: dict, intent: Any, original_text: str,
        channel: str, chat_id: str,
    ) -> str:
        """User wants to add MORE work to the current task.

        Today's behaviour: acknowledge + tell the user we'll queue it as
        a follow-up after the current task ships. We persist the scope
        request in the session so we can act on it post-PR (or surface
        it in the final summary). A fuller agent-loop implementation
        would propose merging the scope into the current spec — that's
        a separate refactor.
        """
        sid = session["id"]
        phone = session.get("phone", "")

        _lang = session_manager.reply_lang(phone, session=session)

        # Persist the scope-add request on the session for later.
        try:
            data = session.get("data") or {}
            if isinstance(data, str):
                data = _j.loads(data)
            queued = list(data.get("queued_scope_adds") or [])
            queued.append({
                "text": __import__("v2.owner_words", fromlist=["keep"]).keep(intent.feedback or original_text, 1000),
                "intent_confidence": intent.confidence,
                "queued_at": __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc,
                ).isoformat(),
            })
            session_manager.update(sid, data={"queued_scope_adds": queued})
        except Exception as _pe:
            _log.warning(
                "intent.scope_add_persist_failed",
                error=str(_pe),
                phone_suffix=(phone or "")[-6:],
            )

        # Localized acknowledgment. Reuse the in-flight "still working"
        # tone with an explicit "queued for after" note. Defer adding a
        # dedicated i18n key until we have a real scope-merge UX.
        msg = (
            "📝 Got it — I'll queue this as a follow-up after the "
            "current task ships. Reply ❌ Cancel anytime to stop the "
            "current task and start fresh with this added."
            if _lang == "en" else
            f"📝 {_localize('progress_still_working', _lang) or 'Noted — will queue this for after.'}"
        )
        try:
            asyncio.create_task(self.wa_send(phone, msg, channel, chat_id))
        except Exception as _se:
            _log.warning(
                "scope_add.send_failed",
                error=str(_se),
                phone_suffix=(phone or "")[-6:],
            )
        _log.info(
            "intent.scope_add_queued",
            session_id=sid[:16],
            phone_suffix=(phone or "")[-6:],
            **text_meta(intent.feedback or original_text or ""),
        )
        return ""

    # ═════════════════════════════════════════════════════════════════
    # Continue-or-Cancel prompt — fired on parked gate when user
    # sends a fresh-task message OR when recovery sweep notices 6h idle
    # ═════════════════════════════════════════════════════════════════

    async def _fire_continue_or_cancel_prompt(
        self, session: dict, pending_text: str,
        channel: str, chat_id: str,
    ) -> str:
        """Move session into `waiting_for_continue_or_new` and send the
        prompt. The user's pending message is stashed so option 2 can
        run it as a fresh task without losing it. The session's prior
        state is also stashed so option 1 can restore the gate.

        Never auto-cancels, never deletes data — only the user's reply
        to the prompt advances state.
        """
        sid = session["id"]
        phone = session["phone"]

        data = session.get("data") or {}
        if isinstance(data, str):
            import json as _j
            try:
                data = _j.loads(data)
            except Exception:
                data = {}

        prior_state = session.get("state", "") or ""
        # Preserve everything else — only update the two new keys.
        new_data = dict(data)
        new_data["pending_new_message"] = pending_text or ""
        new_data["pre_continue_state"] = prior_state

        session_manager.update(
            sid,
            state="waiting_for_continue_or_new",
            channel=channel, chat_id=chat_id,
            data=new_data,
        )

        # Pull a friendly task label for the prompt.
        spec_id = (data or {}).get("spec_id") or ""
        _task_label = ""
        try:
            from v2.spec import get_spec as _get_spec
            _spec = _get_spec(spec_id) if spec_id else None
            if _spec:
                _task_label = (_spec.get("user_message") or "").strip()
        except Exception:
            pass
        if not _task_label:
            _task_label = (data.get("context_summary") or "").strip()
        _task_label = (_task_label[:80] or "your current task").strip()

        prompt = (
            f"📌 You have an open task: *{_task_label}*\n"
            f"Status: _{prior_state.replace('_', ' ')}_\n\n"
            f"What would you like to do?\n"
            f"  1. Continue this task\n"
            f"  2. Cancel and start a new task\n\n"
            f"Reply with 1 or 2."
        )
        try:
            await self.wa_send(phone, prompt, channel, chat_id)
        except Exception as _e:
            print(f"[spec] continue-or-cancel send failed: {_e}", flush=True)
        return ""  # handled via wa_send

    async def _handle_continue_or_new(
        self, session: dict, text: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """User reply to the Continue-or-Cancel prompt.

        Replaced the hardcoded `s == "1" or s in ("continue", ...)` list
        with the LLM intent router. The router already classifies
        approve/cancel multilingually; "1" / "continue" / "resume" /
        "متابعة" / "go ahead" / "yes please continue" all map to
        INTENT_APPROVE in the context of "Continue or Cancel?" and "2"
        / "cancel" / "new" / "stop" map to INTENT_CANCEL. Anything that
        the router can't confidently classify as approve/cancel falls
        back to a digit/keyword rule and finally to the prompt repeat.

        Continue → restore the prior gate state, drop pending_intent,
                   and re-render the gate.
        Cancel   → close session, replay any stashed pending message.
        """
        sid = session["id"]
        phone = session["phone"]
        data = session.get("data") or {}
        if isinstance(data, str):
            import json as _j
            try:
                data = _j.loads(data)
            except Exception:
                data = {}

        # ── Classify intent via the LLM router ───────────────────────
        # We pass state="waiting_for_continue_or_new" and a tight prompt
        # so the router knows the only meaningful choices are
        # approve(=continue) and cancel.
        try:
            from v2.intent_router import (
                INTENT_APPROVE,
                INTENT_CANCEL,
                INTENT_NEW_TASK,
                classify_with_fallback,
            )
            _ir_result = classify_with_fallback(
                text=text or "",
                state="waiting_for_continue_or_new",
                task_summary=(
                    "User has an open task and was asked to choose: "
                    "(1) Continue this task, or (2) Cancel and start a new task."
                ),
                session_id=sid,
                phone=phone,
                tenant_id=tenant_id,
            )
            _intent = _ir_result.intent
            _is_continue = (_intent == INTENT_APPROVE)
            # In this state, new_task IS option 2 by design — option 2's
            # semantics are literally "cancel current and start new".
            # The classifier returns new_task for bare "2" and for any
            # phrase like "cancel and do X instead". Map both to cancel.
            _is_cancel = (_intent in (INTENT_CANCEL, INTENT_NEW_TASK))
            # Track new-task-intent separately: a substantive new task here
            # means "cancel current AND run THIS" — it must be executed, never
            # dropped (2026-09-10: a customer's Slack task hit this prompt with
            # an empty stash and got answered "Task cancelled. Send your new
            # task" though they had just sent one).
            _is_new_task_intent = (_intent == INTENT_NEW_TASK)
        except Exception as _ir_err:
            # Router unavailable — fall through to rule-based check
            _log.warning(
                "continue_or_new.router_failed",
                error=str(_ir_err),
                phone_suffix=(phone or "")[-6:],
            )
            _is_continue = False
            _is_cancel = False
            _is_new_task_intent = False

        # ── Rule-based fallback for unambiguous tokens ───────────────
        # Covers the case where the router isn't confident on a bare
        # "1" / "2" — those numbers are the literal protocol of the
        # prompt and must always work even if the LLM call fails.
        if not _is_continue and not _is_cancel:
            _stripped = (text or "").strip()
            if _stripped == "1":
                _is_continue = True
            elif _stripped == "2":
                _is_cancel = True

        # ── Continue path ────────────────────────────────────────────
        if _is_continue:
            return await self._restore_parked_gate(
                session=session, data=data,
                phone=phone, channel=channel, chat_id=chat_id,
                tenant_id=tenant_id,
            )

        # ── Cancel path ──────────────────────────────────────────────
        # Bare "2" / "cancel" / "❌"  → close session and STOP. Don't
        # auto-replay any pending_new_message (a stash from when the
        # Continue-or-Cancel prompt was first shown). The user just
        # said cancel, not "cancel and do this instead". Replaying
        # silently spawns a fresh expensive spec generation that the
        # user didn't ask for. (2026-04-28: prior behavior burned a
        # Sonnet 4.6 call on a literal "2" reply.)
        #
        # If the user genuinely wants to cancel + start new in one
        # message, they include extra text — e.g. "cancel and do X" or
        # "2 fix the login button instead". The router classifies that
        # as new_task with non-empty residual text, which we detect by
        # comparing the stripped input against the bare cancel tokens.
        if _is_cancel:
            session_manager.close(sid, "cancelled")
            _stripped_text = (text or "").strip().lower()
            _BARE_CANCEL = {
                "2", "cancel", "stop", "abort", "no", "n", "❌",
                "إلغاء", "الغاء", "لا", "توقف",
            }
            _is_bare_cancel = _stripped_text in _BARE_CANCEL
            pending = (data.get("pending_new_message") or "").strip()
            # Run the new task rather than dropping it: prefer the stash, but
            # fall back to the CURRENT message when the intent is a new task
            # and the stash is empty/stale (the 2026-09-10 drop). A bare cancel
            # ("2"/"cancel"/"❌") or a plain cancel intent still ends cleanly.
            _new_task = pending or (text or "").strip()
            if _new_task and not _is_bare_cancel and (pending or _is_new_task_intent):
                _log.info(
                    "continue_or_new.cancel_runs_new_task",
                    used_stash=bool(pending),
                    phone_suffix=(phone or "")[-6:],
                )
                return await self._handle_new_message(
                    phone, _new_task, channel, chat_id,
                    tenant_id, workspace_id,
                )
            return "Task cancelled. Send your new task when ready."

        # ── Unclassifiable input — repeat the options ────────────────
        return (
            "Reply with 1 to continue your current task, or 2 to cancel "
            "and start a new one."
        )

    async def _restore_parked_gate(
        self, *, session: dict, data: dict,
        phone: str, channel: str, chat_id: str,
        tenant_id: str,
    ) -> str:
        """Restore a session that was parked under
        `waiting_for_continue_or_new` back to its prior gate state.

        Extracted from _handle_continue_or_new so the router-driven
        dispatch above stays small and readable. All the SQL key drops
        and the *_pending_confirmation → *_pending_approval mapping
        live here.
        """
        sid = session["id"]
        prior_state = (data.get("pre_continue_state") or "").strip()
        _restorable = PARKED_GATE_STATES | {"spec_generating", _pp.SPEC_AWAITING_PLANNER_ANSWER}
        target_state = prior_state if prior_state in _restorable \
            else "spec_pending_approval"
        # *_pending_confirmation states are transient sub-states that
        # only work with an active pending_intent + open feedback_window.
        # Since we delete pending_intent on restore (below), restoring
        # to a confirmation state would leave the session stuck on the
        # next message. Map them to the corresponding approval state.
        _confirm_to_approval = {
            "spec_pending_confirmation":       "spec_pending_approval",
            "spec_todos_pending_confirmation": "spec_todos_pending_approval",
            "spec_plans_pending_confirmation": "spec_plans_pending_approval",
        }
        target_state = _confirm_to_approval.get(target_state, target_state)

        # Drop the prompt-related keys + pending_intent at SQL level so
        # the deep-merge in session_manager.update can't preserve them.
        try:
            import db as _db
            with _db.get_cursor() as _cur:
                _cur.execute(
                    "UPDATE v2_sessions SET state=%s, channel=%s, "
                    "chat_id=%s, data = COALESCE(data, '{}'::jsonb) "
                    "- 'pending_new_message' - 'pre_continue_state' "
                    "- 'continue_prompt_sent_at' "
                    "- 'continue_prompt_source' "
                    "- 'pending_intent', updated_at=NOW() "
                    "WHERE id=%s",
                    (target_state, channel, chat_id, sid),
                )
        except Exception as _e:
            print(f"[spec] continue cleanup failed: {_e}", flush=True)
            session_manager.update(
                sid, state=target_state,
                channel=channel, chat_id=chat_id,
            )

        # Re-render the gate so the user sees the approval grammar
        # again. We only re-render the spec gate from the row; pipeline
        # gates leave the analyses/plans payload already in the chat.
        new_data = {k: v for k, v in data.items()
                    if k not in ("pending_new_message",
                                 "pre_continue_state",
                                 "continue_prompt_sent_at",
                                 "continue_prompt_source",
                                 "pending_intent")}
        spec_id = new_data.get("spec_id") or ""
        try:
            if target_state == "spec_pending_approval" and spec_id:
                from v2.spec import get_spec, list_todos_for_spec

                from .spec_approval_ui import format_spec_approval_message
                _spec = get_spec(spec_id)
                _todos = list_todos_for_spec(spec_id)
                _projects = self._get_user_projects(phone, tenant_id)
                if _spec and _todos:
                    msg = format_spec_approval_message(
                        _spec, _todos, session_id=sid,
                        projects=_projects,
                        nontechnical=_opener_is_nontechnical(phone, tenant_id),
                    )
                    await self.wa_send(phone, msg, channel, chat_id)
                    return ""
        except Exception as _e:
            print(f"[spec] continue re-render failed: {_e}", flush=True)
        return (
            "Resumed. Reply with ✅ Approve / 📝 Revise / ❌ Cancel "
            "when ready."
        )

    def _looks_like_task_resend(self, session: dict, text: str) -> bool:
        """True when free text at an approval gate is (near-)identical to the task
        that STARTED this spec — the customer re-pasting their ORIGINAL request
        (usually because the task looked stuck), NOT a 'here's what to change'
        note. You never revise a plan by re-sending the original task verbatim, so
        this must NOT open a revise window (2026-09-15: a re-sent cert-download
        ticket was echoed back as 'Got it — I'll revise the plan…'). Compared on
        distinctive tokens, so whitespace/trivial edits still match while a short
        revise modifier ('only backend') shares far too few tokens to trip it."""
        try:
            data = session.get("data") or {}
            if isinstance(data, str):
                import json as _j  # noqa: PLC0415
                data = _j.loads(data)
            orig = str((data or {}).get("discovery_message") or "").strip()
            if not orig:
                for _m in (session.get("messages") or []):
                    if isinstance(_m, dict) and _m.get("role") == "user":
                        orig = str(_m.get("text") or _m.get("content") or "").strip()
                        break
            cur = str(text or "").strip()
            if len(orig) < 15 or len(cur) < 15:
                return False

            def _toks(s: str) -> set:
                return {w for w in _re.findall(r"[^\W\d_]+|\d+", s.lower()) if len(w) >= 3}

            a, b = _toks(orig), _toks(cur)
            if len(a) < 4 or len(b) < 4:
                return False
            inter = len(a & b)
            # a genuine re-send covers most of the original task's distinctive
            # tokens; a short revise note ('only backend') can't reach this.
            return inter >= 4 and inter >= 0.7 * min(len(a), len(b))
        except Exception as _e:
            # fail SAFE to "not a re-send" (→ normal revise/approve path); log so a
            # mis-parse doesn't silently mis-route a customer's message.
            _log.warning("task-resend check failed (treating as not-a-resend): %r", _e)
            return False

    # ═════════════════════════════════════════════════════════════════
    # Spec approval handler — approve all / revise one / cancel
    # ═════════════════════════════════════════════════════════════════

    async def _handle_spec_approval(
        self, session: dict, text: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Strict grammar entry for spec_pending_approval.

        Parses `<emoji?><keyword?> [<scope>] [<feedback>]` via
        user_intent.parse_user_intent. Non-matching input returns a
        one-line nudge — no silent regeneration. A matching input
        opens a 7-second confirmation window and the session moves
        to spec_pending_confirmation. That state's handler collects
        trailing feedback; the sweep loop fires when the window
        expires. See feedback_window.py for the durable-buffer
        mechanics.
        """
        sid = session["id"]
        phone = session["phone"]
        data = session.get("data") or {}
        spec_id = data.get("spec_id") or ""

        from v2.spec import get_spec, list_todos_for_spec

        spec = get_spec(spec_id) if spec_id else None
        if not spec:
            return "Spec not found. Send your task again to start fresh."

        session_manager.add_message(sid, "user", text)

        # ── Structured button clicks still map cleanly ──────────────
        btn = current_button_action()
        todos_now = list_todos_for_spec(spec_id)
        n_points = len(todos_now)

        # ── Standard action buttons (approve/revise/cancel) ─────────
        # The spec-level gate REUSES approve_analysis / revise_analysis /
        # cancel_task (see the action_id block above). A button click
        # carries the action_id but EMPTY text, so it must be dispatched
        # here — otherwise it falls through to parse_user_intent("") and
        # dies as "Empty input", silently dropping the click. 2026-09-09:
        # a ❌ Cancel button click left a spec stuck in pending_approval
        # ("cancel doesn't work"); cancel_task was handled at the two
        # pipeline gates and the confirmation phase but NOT here. Mirrors
        # _handle_pipeline_gate so ✅/📝/❌ buttons behave identically at
        # every gate.
        if btn in ("approve_analysis", "approve_plan"):
            text = "✅"  # treat as ✅ → parse → approve confirmation
        elif btn in ("revise_analysis", "revise_plan"):
            text = "\U0001f4dd"  # treat as 📝 → parse → revise prompt
        elif btn == "cancel_task":
            from v2.spec import update_spec
            if spec_id:
                update_spec(spec_id, state="cancelled")
            session_manager.close(sid, "cancelled")
            return "Cancelled."

        # Per-todo buttons from the old UI (approve_todo / revise_todo)
        # are no longer rendered, but the wiring exists so we keep
        # tolerant handling for in-flight legacy messages.
        if btn == APPROVE_TODO_ACTION:
            todo_id = self._extract_todo_id_from_button()
            if todo_id:
                # Translate to a point-scoped approve and open window.
                point = self._todo_id_to_point(spec_id, todo_id)
                if point:
                    return self._open_confirmation_window(
                        session, action="approve",
                        scope="points", points=[point], feedback="",
                    )

        if btn == REVISE_TODO_ACTION:
            todo_id = self._extract_todo_id_from_button()
            if todo_id:
                point = self._todo_id_to_point(spec_id, todo_id)
                if point:
                    return self._open_confirmation_window(
                        session, action="revise",
                        scope="points", points=[point], feedback="",
                    )

        # ── Strict-grammar parse for every other input ─────────────
        from .user_intent import parse_user_intent
        parsed = parse_user_intent(text, n_points)
        _direct = _ad.skip_confirm_reason(session, text, parsed)
        if _direct and parsed.action in ("", "approve"):  # click/sure typed approve = confirmed
            return await _ad.start_now(self, session, stage="spec", reason=_direct, tenant_id=tenant_id,
                                       workspace_id=workspace_id, channel=channel, chat_id=chat_id)

        if not parsed.action:
            # 2026-09-09: a plain-text reply at the approval gate (the note the
            # customer types after clicking 📝 Revise — e.g. "only backend")
            # used to hit this strict-grammar dead-end and get "Send one of:".
            # At an approval gate, substantive free text IS the customer telling
            # us WHAT to change — capture it as revise feedback and open the
            # confirmation window. NOT a silent revise: nothing regenerates
            # until they send ✅ (❌ backs out; _open_confirmation_window strips
            # bare trigger glyphs). Empty / glyph-only input still gets the nudge.
            # A RE-SENT original task is NOT a revise note — the customer thinks
            # the parked task is stuck and is re-pasting their request. Don't echo
            # it back as "I'll revise the plan"; offer Continue vs Cancel-and-start-
            # fresh (their message is stashed and runs as a NEW task on option 2).
            if self._looks_like_task_resend(session, text):
                return await self._fire_continue_or_cancel_prompt(
                    session, text, channel, chat_id,
                )
            from .user_intent import looks_like_revise_note
            if looks_like_revise_note(text):
                # INFERRED revise (a plain message classified as feedback, not an
                # explicit 📝/keyword) → explicit=False: it still waits for a ✅
                # before regenerating (2026-09-03 'plain msg → wiped plan' guard).
                return self._open_confirmation_window(
                    session, action="revise", scope="all", points=[], feedback=text,
                    explicit=False,
                )
            if _ad.is_unsure_typed_approve(session, text):  # bare 'ok' read as approve, unsure
                return self._open_confirmation_window(
                    session, action="approve", scope="all", points=[], feedback="")
            return parsed.error or (
                "Send ✅ Approve / 📝 Revise / ❌ Cancel "
                "(optionally with a point number and feedback)."
            )

        # Cancel is an immediate close — no confirmation layer.
        if parsed.action == "cancel":
            from v2.spec import update_spec
            update_spec(spec_id, state="cancelled")
            session_manager.close(sid, "cancelled")
            return "Cancelled."

        # Approve / Revise → open confirmation window.
        return self._open_confirmation_window(
            session,
            action=parsed.action,
            scope=parsed.scope,
            points=parsed.points,
            feedback=parsed.feedback,
        )

    def _open_confirmation_window(
        self, session: dict, *,
        action: str, scope: str, points: list[int], feedback: str,
        explicit: bool = True,
    ) -> str:
        """Open a debounce window and move the session to the
        confirmation state. Returns a user-facing message that
        summarizes the intent and tells the user they can add
        feedback or confirm/back."""
        sid = session["id"]
        # 2026-07-22 incident: the 📝 revise emoji arrived AS the message and
        # got stuffed into `feedback` ("📝"); being non-empty it skipped the
        # "no feedback yet → prompt + WAIT" branch, so the window ate the emoji
        # and the user's real note (typed next) hit the new-task menu. Strip the
        # bare trigger glyph → empty → open an empty window and wait for the note.
        feedback = _strip_revise_glyphs(feedback)
        # ── Revision cap guard ─────────────────────────────────────
        # If the user is asking to revise specific points and any of
        # those todos has already hit the per-todo revision cap (3 by
        # default), refuse and return a customer-language message.
        # Prevents infinite "please change X / no I meant Y" loops
        # that burn tokens without converging. spec-level "revise all"
        # bypasses the cap (a fresh spec angle is fine).
        if action == "revise" and scope == "points" and points:
            try:
                from v2 import revisions as _revs
                from v2.spec import list_todos_for_spec
                spec_id = (session.get("data") or {}).get("spec_id") or ""
                if spec_id:
                    todos_now = list_todos_for_spec(spec_id)
                    blocked: list[tuple[int, str]] = []
                    for p in points:
                        # points are 1-indexed
                        if 1 <= p <= len(todos_now):
                            tid = (todos_now[p - 1] or {}).get("id")
                            if tid and _revs.cap_hit(tid):
                                blocked.append((p, tid))
                    if blocked:
                        first_tid = blocked[0][1]
                        return _revs.cap_message(first_tid)
            except Exception as _cap_err:
                # Cap is a guardrail, not a hard requirement. If the
                # check itself crashes we fail-open and let the revise
                # proceed — better one extra round than a stuck spec.
                print(f"[spec] revision cap check failed (non-fatal): {_cap_err}", flush=True)

        from .feedback_window import open_window
        open_window(
            sid,
            action=action,
            scope=scope,
            points=points,
            initial_feedback=feedback,
            explicit=explicit,
        )
        session_manager.update(sid, state="spec_pending_confirmation")

        # Customer language, in the SESSION's language (confirm_prompts.py). A
        # revise NEVER fires on silence (feedback_window SAFETY 2026-09-03) — except an EXPLICIT revise WITH a note,
        # which fires after the debounce (2026-09-15); the card says which (pytest #14853 run 3).
        from .confirm_prompts import lang_of, spec_prompt
        return spec_prompt(lang_of(session), action=action, scope=scope, points=points,
                           feedback=feedback, explicit=bool(explicit and (feedback or "").strip()))

    def _todo_id_to_point(self, spec_id: str, todo_id: str) -> int:
        """Translate a todo row's id into its 1-indexed point number
        for use with the new scope grammar. Returns 0 if not found."""
        try:
            from v2.spec import list_todos_for_spec
            for i, t in enumerate(list_todos_for_spec(spec_id), 1):
                if t.get("id") == todo_id:
                    return i
        except Exception:
            pass
        return 0

    # ═════════════════════════════════════════════════════════════════
    # Confirmation state — collect feedback + debounce
    # ═════════════════════════════════════════════════════════════════

    async def _handle_confirmation(
        self, session: dict, text: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Handle input while the 7s confirmation window is open.

        ✅ / confirm → fire immediately with whatever's in the buffer
        ❌ / back    → discard the window, return to approval
        anything else → append to buffer, extend the window 7s
        """
        sid = session["id"]
        phone = session["phone"]

        from .feedback_window import (
            append_feedback,
            close_window,
            get_window,
        )
        from .user_intent import parse_confirmation

        pi = get_window(sid)
        # Detect stuck-firing windows from a crashed prior firer
        # (close_window never ran). Clear them and bounce to approval
        # so the user can re-send ✅ and trigger a fresh fire.
        if pi and pi.phase == "firing":
            close_window(sid)
            session_manager.update(sid, state="spec_pending_approval")
            return "Resumed. Send ✅ Approve / 📝 Revise / ❌ Cancel."
        if not pi or pi.phase != "confirming":
            # Window closed out from under us (sweep fired it, or
            # admin cleared) — fall back to approval state.
            session_manager.update(sid, state="spec_pending_approval")
            return (
                "No pending confirmation. Send ✅ Approve / 📝 Revise / "
                "❌ Cancel."
            )

        session_manager.add_message(sid, "user", text)

        # Button-click dispatch short-circuits text parsing.
        btn = current_button_action()
        if btn in ("approve_analysis", "approve_plan"):
            return await self._fire_pending_intent(
                session, tenant_id, workspace_id, channel, chat_id,
            )
        if btn == "cancel_task":
            close_window(sid)
            session_manager.update(sid, state="spec_pending_approval")
            return "Cancelled. Spec kept as-is. Send a new intent."

        # Text parsing — confirmation phase is narrow: ✅/❌ or feedback.
        parsed = parse_confirmation(text)
        if parsed.action == "approve":
            return await self._fire_pending_intent(
                session, tenant_id, workspace_id, channel, chat_id,
            )
        if parsed.action == "cancel":
            close_window(sid)
            session_manager.update(sid, state="spec_pending_approval")
            return "Cancelled. Spec kept as-is. Send a new intent."

        # Everything else is feedback — append and extend window.
        append_feedback(sid, text)
        return ""  # silent — don't spam "got it" on every line

    async def _fire_pending_intent(
        self, session: dict,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Execute the buffered intent — called on explicit confirm or
        by the sweep loop when the window expires."""
        sid = session["id"]
        phone = session["phone"]
        data = session.get("data") or {}
        spec_id = data.get("spec_id") or ""

        from v2.spec import get_spec, list_todos_for_spec, update_spec, update_todo

        from .feedback_window import close_window, mark_firing

        # Validate spec_id BEFORE mark_firing so a missing spec doesn't
        # leave a firing-locked window blocking every later approval.
        spec = get_spec(spec_id) if spec_id else None
        if not spec:
            close_window(sid)
            session_manager.update(sid, state="spec_pending_approval")
            return "Spec vanished. Send your task again."

        pi = mark_firing(sid)
        if not pi:
            # Race: another worker is already firing this window. Don't
            # silent-drop — tell the user something is happening.
            return "Already processing — please wait a moment."

        todos = list_todos_for_spec(spec_id)
        n_points = len(todos)

        if pi.action == "approve" and not _plan_handoff.may_approve(phone, tenant_id, session):
            # request-only role (tech_support): its ✅ never starts the work — the plan waits for an
            # approver (v2/plan_handoff.py; role matrix: approve_plan in identity/permissions.py).
            close_window(sid)
            session_manager.update(sid, state="spec_pending_approval")
            return await _plan_handoff.hand_off(session, tenant_id=tenant_id, phone=phone)

        if pi.action == "approve":
            # Option B: hold this build's PRs (size from the approved scope) BEFORE it starts.
            _scoped = [t for i, t in enumerate(todos, 1) if (i in set(pi.points or []) if pi.scope != "all" else (t.get("state") or "pending") not in ("cancelled", "skipped"))]
            _bmsg = __import__("entitlements").reserve_at_approval(tenant_id, spec, _scoped)
            if _bmsg:  # not enough PRs / cap / payment: say why, keep the plan waiting for approval
                close_window(sid)
                session_manager.update(sid, state="spec_pending_approval")
                return _bmsg
            _ad.start_ack(self, session, channel, chat_id)  # the one ack, when it really starts
            # Resolve scope → list of todo_ids to execute.
            if pi.scope == "all":
                approved = [t for t in todos
                            if (t.get("state") or "pending") not in
                            ("cancelled", "skipped")]
            else:
                approved_idx = {p for p in pi.points if 1 <= p <= n_points}
                approved = []
                for i, t in enumerate(todos, 1):
                    if i in approved_idx:
                        update_todo(t["id"], state="pending")
                        approved.append(t)
                    else:
                        # Point not approved — skip.
                        update_todo(t["id"], state="skipped",
                                    data={"skip_reason": "not in approved scope"})
            if not approved:
                close_window(sid)
                session_manager.update(sid, state="failed")
                update_spec(spec_id, state="failed")
                return "No todos to execute after scoping."

            update_spec(spec_id, state="executing",
                        approved_at=_now(), approved_by=phone)
            __import__("v2.owner_minimal", fromlist=["_"]).clear_finished(spec_id)  # owner-chat-todos-visible
            close_window(sid)
            # Risk-tiered autonomy (LEGIBLE_APPROVAL_TIERED_AUTONOMY_PLAN,
            # Increment 2): a HIGH/CRITICAL change opened by a non-technical
            # user loops a technician in — ASYNC + NON-BLOCKING (fable's
            # model). Execution proceeds; the PR stays the real technical
            # gate. Never holds/strands the spec (the never-block invariant).
            await self._flag_high_risk_for_technician(
                spec, approved, phone, tenant_id, channel, chat_id)
            return await self._start_execution(
                session, spec, approved, tenant_id, workspace_id,
                channel, chat_id,
            )

        if pi.action == "revise":
            # Scope + feedback → regenerate.
            if pi.scope == "all":
                scope_todo_id = ""  # global revise
            else:
                # Phase B.3: multi-todo revise. For now the
                # regenerator accepts a single target id; if multiple
                # points were specified, scope to the first and note
                # the rest in feedback.
                first_point = pi.points[0] if pi.points else 1
                if 1 <= first_point <= n_points:
                    scope_todo_id = todos[first_point - 1]["id"]
                else:
                    scope_todo_id = ""
                if len(pi.points) > 1:
                    extra_points = ", ".join(str(p) for p in pi.points[1:])
                    pi.feedback_buffer = (
                        f"{pi.feedback_buffer}\n"
                        f"(also revise points: {extra_points})"
                    ).strip()

            feedback = pi.feedback_buffer or ""
            close_window(sid)
            return await self._regenerate_spec_with_feedback(
                session, spec, scope_todo_id, feedback,
                tenant_id, workspace_id, channel, chat_id,
            )

        # Unknown action — should never land here. Fail loud.
        close_window(sid)
        session_manager.update(sid, state="spec_pending_approval")
        return "Intent was unclear. Send a fresh approve/revise/cancel."

    # ═════════════════════════════════════════════════════════════════
    # Sweep dispatcher — routes the 7s-window fire to the right gate
    # ═════════════════════════════════════════════════════════════════
    async def fire_window_for_state(
        self, session: dict,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Single entry point the feedback_window sweep calls.

        Dispatches by session.state so the SPEC gate, analyses-batch
        gate, and plans-batch gate all fire through their own handler.
        Before this, the sweep always called _fire_pending_intent (the
        SPEC fire) — so a ✅ on the analyses batch got treated as a
        fresh spec approval and re-ran the analyzer from scratch,
        looping endlessly (2026-04-21 session spec_37a2b03d4).
        """
        state = session.get("state", "")
        if state == "spec_pending_confirmation":
            return await self._fire_pending_intent(
                session, tenant_id, workspace_id, channel, chat_id,
            )
        if state == "spec_todos_pending_confirmation":
            return await self._fire_pipeline_intent(
                session, stage="analyses",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        if state == "spec_plans_pending_confirmation":
            return await self._fire_pipeline_intent(
                session, stage="plans",
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        # Unknown state — sweep shouldn't have landed here; no-op.
        return ""

    # ═════════════════════════════════════════════════════════════════
    # Pipeline gates (analyses / plans) — same grammar as spec gate
    # ═════════════════════════════════════════════════════════════════

    _STAGE_APPROVAL_STATES = {
        "analyses": "spec_todos_pending_approval",
        "plans":    "spec_plans_pending_approval",
    }
    _STAGE_CONFIRM_STATES = {
        "analyses": "spec_todos_pending_confirmation",
        "plans":    "spec_plans_pending_confirmation",
    }

    def _stage_point_count(self, session: dict, stage: str) -> int:
        """N_points for the grammar parser at each batched gate."""
        data = session.get("data") or {}
        if isinstance(data, str):
            import json as _j
            try:
                data = _j.loads(data)
            except Exception:
                data = {}
        ctx = (data or {}).get("ctx") or {}
        if stage == "analyses":
            return len(ctx.get("analyzed_todo_ids") or [])
        if stage == "plans":
            return len(ctx.get("planned_milestone_ids") or [])
        return 0

    async def _handle_pipeline_gate(
        self, session: dict, text: str, *, stage: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Entry handler for spec_todos_pending_approval and
        spec_plans_pending_approval. Same grammar as the spec gate:
        emoji + keyword + scope. Opens a 7s debounce window on a
        valid intent; non-matching input returns a nudge."""
        sid = session["id"]
        session_manager.add_message(sid, "user", text)

        from .user_intent import parse_user_intent
        n_points = self._stage_point_count(session, stage)

        # Structured button dispatch maps cleanly too.
        btn = current_button_action()
        if btn in ("approve_analysis", "approve_plan"):
            text = "\u2705"  # treat as ✅
        elif btn in ("revise_analysis", "revise_plan"):
            text = "\U0001f4dd"  # treat as 📝
        elif btn == "cancel_task":
            from v2.spec import update_spec
            data = session.get("data") or {}
            if isinstance(data, str):
                import json as _j
                try:
                    data = _j.loads(data)
                except Exception:
                    data = {}
            spec_id = (data or {}).get("spec_id") or ""
            if spec_id:
                update_spec(spec_id, state="cancelled")
            session_manager.close(sid, "cancelled")
            return "Cancelled."

        parsed = parse_user_intent(text, n_points)
        _direct = _ad.skip_confirm_reason(session, text, parsed)
        if _direct and parsed.action in ("", "approve"):  # click/sure typed approve = confirmed
            return await _ad.start_now(self, session, stage=stage, reason=_direct, tenant_id=tenant_id,
                                       workspace_id=workspace_id, channel=channel, chat_id=chat_id)
        _revise_inferred = False
        if not parsed.action:
            # A RE-SENT original task is not a revise note (see _handle_spec_approval):
            # offer Continue vs Cancel-and-start-fresh instead of "I'll revise the plan".
            if self._looks_like_task_resend(session, text):
                return await self._fire_continue_or_cancel_prompt(
                    session, text, channel, chat_id,
                )
            # 2026-09-09: substantive free text at this gate is the customer's
            # change note (e.g. the note typed after clicking 📝 Revise) — treat
            # it as revise feedback instead of the "Send one of:" dead-end. Empty /
            # glyph-only input still gets the nudge.
            from .user_intent import ParsedIntent, looks_like_revise_note
            if looks_like_revise_note(text):
                parsed = ParsedIntent(
                    action="revise", scope="all", points=[], feedback=text,
                )
                # INFERRED (plain msg, not an explicit 📝/keyword) → still waits
                # for a ✅ before regenerating (2026-09-03 guard).
                _revise_inferred = True
            elif _ad.is_unsure_typed_approve(session, text):  # bare 'ok' read as approve
                parsed = ParsedIntent(action="approve", scope="all", points=[], feedback="")
            else:
                return parsed.error or (
                    "Send ✅ Approve / 📝 Revise / ❌ Cancel "
                    "(optionally with point numbers and feedback)."
                )

        if parsed.action == "cancel":
            from v2.spec import update_spec
            data = session.get("data") or {}
            if isinstance(data, str):
                import json as _j
                try:
                    data = _j.loads(data)
                except Exception:
                    data = {}
            spec_id = (data or {}).get("spec_id") or ""
            if spec_id:
                update_spec(spec_id, state="cancelled")
            session_manager.close(sid, "cancelled")
            return "Cancelled."

        # Open a 7s confirmation window at this gate.
        from .feedback_window import open_window
        open_window(
            sid,
            action=parsed.action,
            scope=parsed.scope,
            points=parsed.points,
            initial_feedback=parsed.feedback,
            explicit=not _revise_inferred,
        )
        session_manager.update(sid, state=self._STAGE_CONFIRM_STATES[stage])

        from .confirm_prompts import lang_of, stage_prompt
        return stage_prompt(lang_of(session), stage=stage, action=parsed.action, scope=parsed.scope,
                            points=parsed.points, feedback=parsed.feedback or "")

    async def _handle_pipeline_confirmation(
        self, session: dict, text: str, *, stage: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """7s-window confirmation handler for analyses/plans gates.
        Mirrors _handle_confirmation but fires through
        _fire_pipeline_intent to dispatch to the right pipeline step.
        """
        sid = session["id"]

        from .feedback_window import (
            append_feedback,
            close_window,
            get_window,
        )
        from .user_intent import parse_confirmation

        pi = get_window(sid)
        # Detect stuck-firing windows from a crashed prior firer.
        if pi and pi.phase == "firing":
            close_window(sid)
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return "Resumed. Send ✅ Approve / 📝 Revise / ❌ Cancel."
        if not pi or pi.phase != "confirming":
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return (
                "No pending confirmation. Send ✅ Approve / 📝 Revise / "
                "❌ Cancel."
            )

        session_manager.add_message(sid, "user", text)

        btn = current_button_action()
        if btn in ("approve_analysis", "approve_plan"):
            return await self._fire_pipeline_intent(
                session, stage=stage,
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        if btn == "cancel_task":
            close_window(sid)
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return "Cancelled. Send a new intent."

        parsed = parse_confirmation(text)
        if parsed.action == "approve":
            return await self._fire_pipeline_intent(
                session, stage=stage,
                tenant_id=tenant_id, workspace_id=workspace_id,
                channel=channel, chat_id=chat_id,
            )
        if parsed.action == "cancel":
            close_window(sid)
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return "Cancelled. Send a new intent."

        append_feedback(sid, text)
        return ""

    async def _fire_pipeline_intent(
        self, session: dict, *, stage: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Dispatch the pending_intent at an analyses/plans gate.

        - approve → call spec_pipeline.on_analyses_approved / on_plans_approved
        - revise  → not yet supported end-to-end for these gates (Phase B.5);
                    for now, falls back to a nudge so the user isn't stuck.
        """
        sid = session["id"]
        data = session.get("data") or {}
        if isinstance(data, str):
            import json as _j
            try:
                data = _j.loads(data)
            except Exception:
                data = {}
        spec_id = (data or {}).get("spec_id") or ""

        from v2.spec import get_spec

        from .feedback_window import close_window, mark_firing

        # Validate spec_id BEFORE mark_firing so a missing spec doesn't
        # leave a firing-locked window blocking every later approval.
        spec = get_spec(spec_id) if spec_id else None
        if not spec:
            close_window(sid)
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return "Spec vanished. Send your task again."

        pi = mark_firing(sid)
        if not pi:
            return "Already processing — please wait a moment."

        if pi.action == "approve" and not _plan_handoff.may_approve(session.get("phone") or "", tenant_id,
                                                                    session):
            close_window(sid)   # request-only role: the plan waits for an approver (v2/plan_handoff.py)
            session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
            return await _plan_handoff.hand_off(session, tenant_id=tenant_id, phone=session.get("phone") or "")

        if pi.action == "approve":
            _ad.start_ack(self, session, channel, chat_id)  # the one ack, when it really starts
            # Resolve scope → list of 1-indexed points.
            approved_indices = list(pi.points) if pi.scope == "points" else []
            close_window(sid)
            from . import spec_pipeline as _pipeline
            if stage == "analyses":
                from v2.orchestration.background_utils import (
                    _safe_background as _safe_bg,
                )
                _safe_bg(
                    _pipeline.on_analyses_approved(
                        session=session, spec=spec,
                        approved_indices=approved_indices,
                        wa_send=self.wa_send,
                    ),
                    sid, "spec_pipeline.plans",
                )
                return ""  # wa_send posts from the pipeline
            if stage == "plans":
                from v2.orchestration.background_utils import (
                    _safe_background as _safe_bg,
                )
                _safe_bg(
                    _pipeline.on_plans_approved(
                        session=session, spec=spec,
                        approved_indices=approved_indices,
                        wa_send=self.wa_send,
                    ),
                    sid, "spec_pipeline.execute",
                )
                return ""

        if pi.action == "revise":
            revised_indices = list(pi.points) if pi.scope == "points" else []
            feedback = (pi.feedback_buffer or "").strip()
            close_window(sid)
            from v2.orchestration.background_utils import (
                _safe_background as _safe_bg,
            )

            from . import spec_pipeline as _pipeline
            if stage == "analyses":
                _safe_bg(
                    _pipeline.on_analyses_revised(
                        session=session, spec=spec,
                        revised_indices=revised_indices,
                        feedback=feedback,
                        wa_send=self.wa_send,
                    ),
                    sid, "spec_pipeline.analyses_revise",
                )
                return ""
            if stage == "plans":
                _safe_bg(
                    _pipeline.on_plans_revised(
                        session=session, spec=spec,
                        revised_indices=revised_indices,
                        feedback=feedback,
                        wa_send=self.wa_send,
                    ),
                    sid, "spec_pipeline.plans_revise",
                )
                return ""

        close_window(sid)
        session_manager.update(sid, state=self._STAGE_APPROVAL_STATES[stage])
        return "Intent was unclear. Send a fresh approve/cancel."

    # ═════════════════════════════════════════════════════════════════
    # Spec regeneration (global or scoped to one todo)
    # ═════════════════════════════════════════════════════════════════

    async def _regenerate_spec_with_feedback(
        self, session: dict, old_spec: dict,
        scope_todo_id: str, feedback: str,
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        sid = session["id"]
        phone = session["phone"]
        feedback = (feedback or "").strip()
        if not feedback:
            return "No feedback provided. Reply with what should change."

        from v2 import owner_words as _ow
        from v2.agents.spec_generator import generate_spec
        from v2.spec import (
            list_todos_for_spec,
            persist_spec_bundle,
            update_spec,
            update_todo,
        )

        projects = self._get_user_projects(phone, tenant_id)
        proj_list = [
            {
                "id": pid,
                "name": (p or {}).get("name", pid),
                "repos": (p or {}).get("repos", {}),
                "domain_urls": list((p or {}).get("domain_urls") or []),
            }
            for pid, p in projects.items()
        ]

        # Scoped revise: only regenerate the targeted todo. Keep the
        # rest of the spec as-is. We re-invoke the generator on the
        # ORIGINAL message + "Revise ONLY todo X: <feedback>" so the
        # LLM can produce a replacement todo without redoing everything.
        old_todos = list_todos_for_spec(old_spec["id"])
        if scope_todo_id:
            scoped_todo = next(
                (t for t in old_todos if t["id"] == scope_todo_id), None,
            )
            if not scoped_todo:
                return "That todo no longer exists. Try again."
            prompt_text = (
                f"{old_spec['user_message']}\n\n"
                f"Revise ONLY this todo:\n"
                f"- {scoped_todo['description']}\n"
                f"User feedback: {feedback}\n\n"
                f"Keep all other todos in the spec unchanged. Return the "
                f"full spec; I'll swap in the revised todo and keep the "
                f"rest."
            )
            prompt_text = _ow.scoped_revise_prompt(  # correction first, whole
                old_spec['user_message'], scoped_todo['description'], feedback, legacy=prompt_text)
        else:
            # 2026-07-22 incident: a full revise regenerated WITHOUT ever
            # seeing the draft it was revising → 8 todos collapsed to one
            # "Placeholder — awaiting clarification" stub. Show the draft;
            # revising is a delta, not amnesiac regeneration.
            from v2.orchestration.revise_guard import build_draft_context
            _draft = build_draft_context(
                old_todos, {pid: (p or {}).get("name", pid) for pid, p in projects.items()})
            prompt_text = _ow.revise_prompt(old_spec['user_message'], _draft, feedback)

        session_manager.update(sid, state="spec_generating",
                               data={"awaiting_revision_for_todo": ""})

        # Resolve language BEFORE the ack so the "updating the plan"
        # message is localized (direct wa_send → not auto-translated).
        _user_lang = session_manager.reply_lang(
            phone, tenant_id, session=session,
        )

        try:
            await self.wa_send(
                phone, _localize("revising_spec", _user_lang), channel, chat_id,
            )
        except Exception:
            pass

        # ── Phase 1+2 scope-override fix (2026-06-24) ────────────────
        # This is THE path the incident hit: a revision reply ("I only
        # want the endpoints!") that the add-only audit then overrode.
        # The narrowing lives in `feedback` (the latest, most-authoritative
        # instruction), so resolve the ScopeContract from feedback alone —
        # NOT the concatenated prompt_text, whose prepended original message
        # carries context surfaces ("landing page", "admin") that are
        # mentions, not narrowing. A revision reply is USER_EXPLICIT → a
        # HARD lock the validator reconciles edit→reference against.
        # Flag-gated (scope_contract); dormant otherwise.
        _locked_ids = None
        try:
            from v2.feature_flags import is_enabled as _ff_enabled
            if _ff_enabled("scope_contract", tenant_id):
                from v2.scope_contract import resolve_scope_contract
                _sc = resolve_scope_contract(
                    message=feedback, projects=proj_list,
                    explicit_user_reply=True,
                )
                if _sc.is_hard_lock():
                    _locked_ids = set(_sc.locked_project_ids)
                    _log.info(
                        "scope_contract.revision_hard_lock",
                        locked=sorted(_locked_ids),
                        evidence=_sc.evidence,
                        phone_suffix=(phone or "")[-6:],
                    )
                elif _sc.needs_clarification:
                    # Narrowing detected but no workspace project matches the
                    # named surface. Degrade safely to today's behavior (no
                    # lock) rather than guess-and-fan; surfacing a clarifying
                    # question here needs answer-state plumbing tracked
                    # separately. Logged so the funnel can see the miss.
                    _log.info(
                        "scope_contract.revision_needs_clarification",
                        reason=_sc.clarification_reason,
                        phone_suffix=(phone or "")[-6:],
                    )
        except Exception as _sce:
            _log.warning("scope_contract.revision_resolve_failed",
                         error=str(_sce))
            _locked_ids = None

        # generate_spec is synchronous. Do not block the event loop during
        # revision; this is the same protection used in _handle_new_message.
        _gen_kw = dict(
            projects=proj_list, history=[], user_role=self._resolve_role(phone),
            session_id=sid, phone=phone, tenant_id=tenant_id, workspace_id=workspace_id,
            user_language=_user_lang, locked_project_ids=_locked_ids, revision_feedback=feedback,
        )
        result = await asyncio.to_thread(generate_spec, message=prompt_text, **_gen_kw)
        parsed = result.get("parsed") or {}
        # Premise guard (2026-10-29 spec_982def7f): the regen wrote todos as diffs
        # against the UNBUILT draft ("modify the proposed report", "move the
        # table") → planners hunted for artefacts that never existed and asked
        # the customer. One corrective re-generation, then annotate the rest.
        from v2.orchestration import premise_guard as _pg  # noqa: PLC0415
        _said = f"{old_spec.get('user_message') or ''}\n{feedback}"
        _phantom = _pg.find_phantom_premises(parsed.get("todos") or [], _said) if result.get("ok") else []
        if _phantom:
            _log.warning("spec_revision.phantom_premise", session_id=sid[:16], phantom=_phantom[:4])
            _re = await asyncio.to_thread(
                generate_spec, message=prompt_text + _pg.corrective_directive(_phantom), **_gen_kw)
            if _re.get("ok") and ((_re.get("parsed") or {}).get("todos")):
                result, parsed = _re, _re.get("parsed") or {}
                _phantom = _pg.find_phantom_premises(parsed.get("todos") or [], _said)
            _pg.annotate_creates(parsed.get("todos") or [], None, _phantom)
        gen_err = "" if result.get("ok") else (result.get("error") or "unknown")

        if not result.get("ok"):
            _log.warning(
                "spec_revision.returned_not_ok",
                session_id=sid[:16],
                phone_suffix=(phone or "")[-6:],
                error=gen_err[:200],
            )
            session_manager.update(sid, state="spec_pending_approval")
            return _revise_failure_message(result, parsed, gen_err, _user_lang)

        # Quality guard (2026-07-22 incident): ok=True is not good enough —
        # reject placeholder/hollowed regens BEFORE superseding, so the
        # customer keeps the real plan and gets an honest message.
        if not scope_todo_id:
            from v2.orchestration.revise_guard import evaluate, rejection_message
            _rej = evaluate(old_todos, parsed.get("todos") or [], feedback)
            if _rej:
                _log.warning(
                    "spec_revision.guard_rejected", session_id=sid[:16],
                    reason=_rej, prior_todos=len(old_todos),
                    new_todos=len(parsed.get("todos") or []),
                )
                session_manager.update(sid, state="spec_pending_approval")
                return rejection_message(
                    _rej, len(old_todos), len(parsed.get("todos") or []),
                    [p["name"] for p in proj_list],
                )

        # Mark the old spec superseded only after the replacement exists.
        # QUALITY_PLAN P0.1 — capture WHY it was reopened (customer feedback) so
        # the gold set / spec-vs-request judge (A1) has ground-truth material.
        update_spec(old_spec["id"], state="revising",
                    reopen_reason="customer_revise",
                    reopen_feedback=_ow.keep(feedback, 500, where="reopen_feedback"))
        # Learning memory (M0 capture): a customer revise is the STRONGEST negative
        # signal — what we delivered was wrong, in the customer's own words (the
        # Tamara class, previously uncaptured — only acceptance_fail was). Feed
        # distill→promote→retrieve so we stop repeating it. record_event self-gates.
        try:
            from v2 import lessons as _lessons_cap  # noqa: PLC0415
            _lessons_cap.record_event(
                tenant_id=tenant_id or "",
                project_id=(proj_list[0].get("id", "") if proj_list and isinstance(proj_list[0], dict) else ""),
                kind="customer_revise", situation=(old_spec.get("user_message") or "")[:400],
                correction=(feedback or "")[:400], evidence=[], spec_id=old_spec.get("id", "") or "")
        except Exception as _lce:  # noqa: BLE001
            from observability.logging import get_logger as _gl2  # noqa: PLC0415
            _gl2("lessons").debug("customer_revise_capture_failed", error=str(_lce)[:100])
        if scope_todo_id:
            # Scoped revise — we'll stitch the new todo into the old spec
            # by cancelling the old targeted todo and creating a new one.
            update_todo(scope_todo_id, state="cancelled",
                        data={"superseded_by_revision": True,
                              "feedback": feedback})

        bundle = persist_spec_bundle(
            session_id=sid,
            user_message=old_spec["user_message"],  # keep original intent
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            phone=phone,
            channel=session.get("channel", "web"),
            analysis={
                "intent": parsed.get("intent", old_spec.get("analysis", {}).get("intent", "")),
                "per_project_analysis": parsed.get("per_project_analysis", {}),
                "reasoning": parsed.get("reasoning", ""),
                "confidence": parsed.get("confidence", 0.0),
                "llm_scope_hint": parsed.get("scope_hint", "unknown"),
                "supersedes_spec_id": old_spec["id"],
                "revision_feedback": feedback,
                "scoped_to_todo_id": scope_todo_id or None,
                **_analysis_extras(parsed),   # dag + degraded marker (revise path)
            },
            acceptance_criteria=parsed.get("acceptance_criteria", old_spec.get("acceptance_criteria", [])),
            todos=parsed.get("todos", []),
            contracts=parsed.get("contracts", []),
            generator_model=result.get("model", ""),
            generator_provider=result.get("provider", ""),
            generator_tokens_in=int(result.get("in_tokens", 0) or 0),
            generator_tokens_out=int(result.get("out_tokens", 0) or 0),
            generator_latency_ms=int(result.get("latency_ms", 0) or 0),
            generator_error=gen_err,
        )
        if not bundle:
            session_manager.update(sid, state="spec_pending_approval")
            return "Revision failed. Reply with different feedback."

        new_spec = bundle["spec"]
        new_todos = bundle["todos"]
        session_manager.update(sid, state="spec_pending_approval",
                               data={"spec_id": new_spec["id"]})

        if await _manual.close_if_all_manual(spec=new_spec, todos=new_todos, sid=sid, phone=phone, channel=channel, chat_id=chat_id, wa_send=self.wa_send, projects=projects, tenant_id=tenant_id):
            return ""
        from .spec_approval_ui import format_spec_approval_message
        _rq_note = await _requirements_note(new_spec, new_todos, prior=old_spec, feedback=feedback, lang=_user_lang)
        msg = format_spec_approval_message(
            new_spec, new_todos, session_id=sid, projects=projects,
            nontechnical=_opener_is_nontechnical(phone, tenant_id),
        )
        if _rq_note:
            msg = __import__("v2.requirements_coverage", fromlist=["_"]).place_note(msg, _rq_note)
        try:
            await self.wa_send(phone, msg, session.get("channel", "web"),
                               session.get("chat_id", phone))
            session_manager.mark_delivered(sid)
        except Exception as _err:
            print(f"[spec] revised approval send failed: {_err}", flush=True)
        return ""

    async def _flag_high_risk_for_technician(
        self, spec: dict, todos: list[dict], phone: str,
        tenant_id: str, channel: str, chat_id: str,
    ) -> None:
        """Risk-tiered autonomy, Increment 2 (async half). When a
        NON-TECHNICAL opener approves a HIGH/CRITICAL-risk change, post a
        plain heads-up into the originating conversation so a technician on
        the team (who shares the channel — e.g. the Slack channel where the
        request came in) can review at the PR. NON-BLOCKING and fail-open:
        execution has already started; this only adds a message and never
        raises. The PR is the real technical gate (fable). Increment 3 will
        add a per-tenant BLOCKING option + targeted technician delivery."""
        try:
            from .spec_approval_ui import _spec_is_sensitive
            if not _spec_is_sensitive(spec, todos):
                return
            if not _opener_is_nontechnical(phone, tenant_id):
                return
            # Honest copy (fable review 2026-08-17): delivery is best-effort
            # into the SHARED conversation — nothing is routed to a specific
            # technician until Increment 3. Don't claim "I've flagged it for
            # a technician": in a 1:1 WhatsApp DM only the opener sees this,
            # so a completed-routing claim would be false. Recommend, don't
            # assert.
            note = (
                "⚠️ Heads-up: this is a higher-risk change. Please have a "
                "technician on your team review the pull request before it "
                "ships — that review is the final check."
            )
            # Cap the send so a slow/stuck channel can NEVER stall the
            # approve→execute path (spec is already `executing` here; the
            # caller runs _start_execution right after this returns). wa_send
            # is internally httpx-bounded (~10s/attempt ×2 + Slack fallbacks
            # ≈30s worst case) — this caps the whole thing at 6s. TimeoutError
            # falls into the except below; losing the heads-up is acceptable,
            # delaying execution is not (never-block invariant).
            await asyncio.wait_for(
                self.wa_send(phone, note, channel, chat_id), timeout=6.0)
            _log.info("high_risk_technician_flag_sent",
                      spec_id=(spec or {}).get("id", "")[:24], channel=channel)
        except Exception as _e:  # never block execution on a heads-up
            _log.debug("high_risk_technician_flag_failed", error=str(_e)[:120])

    # ═════════════════════════════════════════════════════════════════
    # Execution bridge — spec → feature/user_stories/sprint
    # ═════════════════════════════════════════════════════════════════

    async def _start_execution(
        self, session: dict, spec: dict, todos: list[dict],
        tenant_id: str, workspace_id: str,
        channel: str, chat_id: str,
    ) -> str:
        """Kick off the sacred spec pipeline:

            spec approved → parallel analyses → batched approval
            → parallel plans → batched approval
            → parallel execution (build + PR) → summary

        The pipeline lives in spec_pipeline.py. Children never touch
        V1's session_orchestrator — the whole post-spec lifecycle runs
        through session states owned by spec_pipeline / spec_orch.
        """
        sid = session["id"]

        _executable = [
            t for t in todos
            if (t.get("state") or "pending") not in ("cancelled", "skipped")
        ]
        if not _executable:
            session_manager.update(sid, state="failed")
            from v2.spec import update_spec
            update_spec(spec["id"], state="failed")
            return "No executable todos in the spec."
        _n_steps = len(_executable)
        _executable = await _manual.handle_manual_at_start(self, session, _executable, channel, chat_id, spec=spec)
        if _n_steps and not _executable:  # every step manual: instructions sent, closed (completed_manual)
            return ""

        # Transition state to spec_analyzing_todos immediately so the
        # session can't get stuck in spec_pending_confirmation while
        # the async pipeline task spins up. The pipeline then walks
        # analyzing_todos → todos_pending_approval → planning →
        # plans_pending_approval → executing_parallel → completed.
        session_manager.update(
            sid, state="spec_analyzing_todos", data={"spec_id": spec["id"]},
        )

        from v2.orchestration.background_utils import (
            _safe_background as _safe_bg,
        )

        from . import spec_pipeline as _pipeline

        _safe_bg(
            _pipeline.on_spec_approved(
                session=session, spec=spec,
                approved_todos=_executable, wa_send=self.wa_send,
            ),
            sid, "spec_pipeline.analyses",
        )

        _total = len(_executable)
        # Suppress this ack when v2 is enabled — `run_per_todo_pipeline_serial_v2`
        # sends its own intro ("Working through N todos...") with more
        # detail. Letting both fire produces a double-ack the customer
        # sees as duplicate noise (2026-05-06 customer report).
        try:
            from . import spec_pipeline_v2 as _v2_check
            if _v2_check.is_v2_enabled():
                return ""
        except Exception:
            pass
        from v2 import progress_i18n as _progress  # noqa: PLC0415
        return _progress.say(session, "spec_approved_analyzing", total=_total)

    # ═════════════════════════════════════════════════════════════════
    # Helpers
    # ═════════════════════════════════════════════════════════════════

    def _is_spec_session(self, session: dict) -> bool:
        """Does this session belong to the spec flow?

        True if either:
          - `data.spec_id` is set (the session has been linked to a spec
            row, regardless of state), OR
          - `state` is one of `SPEC_FLOW_STATES`.
        """
        data = session.get("data") or {}
        if isinstance(data, str):
            try:
                data = _j.loads(data)
            except Exception as _je:
                # Malformed JSON shouldn't be possible, but if a migration
                # ever leaves bad data we want to know about it instead of
                # silently misrouting the session to legacy.
                _log.warning(
                    "session.data_json_decode_failed",
                    session_id=str(session.get("id", ""))[:16],
                    error=str(_je),
                )
                data = {}
        if data.get("spec_id"):
            return True
        return session.get("state", "") in SPEC_FLOW_STATES

    def _get_session(self, sid: str) -> Optional[dict]:
        """Fetch a v2_session by id. Returns None for both 'not found'
        and 'DB error' (caller falls through), but DB errors are logged
        explicitly so operators can tell the two apart."""
        try:
            return _db.get_v2_session_by_id(sid)
        except Exception as _e:
            _log.error(
                "session.lookup_failed",
                session_id=str(sid)[:16],
                error=str(_e),
            )
            return None

    def _get_user_projects(self, phone: str, tenant_id: str) -> dict:
        # P0.3 hotfix: delegated via main._get_session_orchestrator —
        # deleted in #72 → every spec-gen died with ImportError. The
        # resolver helper is the documented same-shape bottleneck.
        from identity.resolver import get_tenant_scoped_projects
        return get_tenant_scoped_projects(phone, tenant_id)

    def _resolve_role(self, phone: str) -> str:
        try:
            from identity.resolver import get_user as _gu
            u = _gu(phone) or {}
            return (u.get("role") or "").lower() or "tech_support"
        except Exception:
            return "tech_support"

    def _can_act_on_session(self, session: dict, clicker_phone: str,
                            clicker_tenant_id: str = "") -> bool:
        """Allow: the session's own phone or an owner OF THE SESSION'S tenant
        (caller in that tenant), or a platform super-admin. W1/S2: the old
        global-role check let ANY tenant's owner act on every tenant's
        session. Logic + lookup-failure logging: security/v2_tenant_scope.py."""
        from security.v2_tenant_scope import can_act_on_v2_session
        return can_act_on_v2_session(session, clicker_phone, clicker_tenant_id)

    def _extract_todo_id_from_button(self) -> str:
        """The per-todo buttons carry value = "<spec_id>:<todo_id>".
        The session_id contextvar captures the button's value (set in
        main.py from msg.session_id). We re-use that channel: the
        dispatcher forwards the button value, and here we parse it.
        """
        from .action_dispatch import current_target_session_id
        raw = current_target_session_id() or ""
        if ":" in raw:
            _, todo_id = raw.split(":", 1)
            return todo_id.strip()
        return ""

    def _cancel_execution(self, session: dict) -> None:
        sid = session["id"]
        data = session.get("data") or {}
        spec_id = data.get("spec_id")
        try:
            from v2.spec import update_spec
            if spec_id:
                update_spec(spec_id, state="cancelled")
        except Exception:
            pass

        # Single-PR lifecycle: close any open draft PR + delete branch.
        # Best-effort, non-blocking; cancel is the user's wish so we
        # never let cleanup errors stop the cancellation itself.
        try:
            from pr_lifecycle import close_pr_and_delete_branch as _prl_close
            from pr_lifecycle import is_enabled as _prl_enabled
            tenant_id = session.get("tenant_id") or ""
            pr_url = session.get("pr_url") or ""
            pr_number = session.get("pr_number") or 0
            branch_name = session.get("branch_name") or ""
            if _prl_enabled(tenant_id) and (pr_number or branch_name):
                # Need repo_full to call GitHub. Pull from session.data
                # (where the orchestrator stamps it during execution).
                repo_full = (data.get("primary_repo_full")
                             or data.get("repo_full")
                             or "")
                if not repo_full:
                    # Fallback: parse from PR URL (https://github.com/<owner>/<repo>/pull/N)
                    if pr_url:
                        try:
                            _parts = pr_url.split("github.com/", 1)[-1].split("/")
                            if len(_parts) >= 2:
                                repo_full = f"{_parts[0]}/{_parts[1]}"
                        except Exception:
                            repo_full = ""
                if repo_full and (pr_number or branch_name):
                    import asyncio as _asyncio
                    async def _do_cleanup():
                        try:
                            await _prl_close(
                                repo_full=repo_full,
                                pr_number=int(pr_number) if pr_number else None,
                                branch=branch_name or "",
                                keep_branch=False,
                                reason=session.get("cancel_reason") or "user cancelled",
                            )
                            print(f"[spec_orchestrator] cancel cleanup: closed PR #{pr_number} on {repo_full}, branch {branch_name}", flush=True)
                        except Exception as _e:
                            print(f"[spec_orchestrator] cancel cleanup failed: {_e}", flush=True)
                    try:
                        _asyncio.create_task(_do_cleanup())
                    except RuntimeError:
                        # No running loop — schedule via run if possible
                        pass
        except Exception as _prl_cleanup_err:
            print(f"[spec_orchestrator] pr_lifecycle cancel hook failed: {_prl_cleanup_err}", flush=True)

        session_manager.update(sid, state="cancelled")

        # ── 2026-05-16 — cascade cancellation to milestones + cache ──
        # Without this the in-flight pipeline_v2 tasks (analyzer +
        # planner + executor) keep blasting until their next round
        # boundary — and the milestones table lies "still planning"
        # forever. Invalidate the per-process state cache so the next
        # hot-loop poll sees the cancel within ms, not 2s.
        try:
            from v2.cancellation import (  # noqa: PLC0415
                cascade_cancel_to_milestones as _cascade_cancel,
            )
            from v2.cancellation import (
                invalidate_cache as _inv_cancel_cache,
            )
            _spec_id_for_cascade = ""
            try:
                _fresh = session_manager.get_session_by_id(sid) or {}
                _spec_id_for_cascade = (
                    (_fresh.get("data") or {}).get("spec_id") or ""
                )
            except Exception:
                pass
            if _spec_id_for_cascade:
                # The CUSTOMER explicitly cancelled (❌) → cancel everything,
                # including a milestone parked awaiting their answer.
                _cascade_cancel(_spec_id_for_cascade, reason="user_cancelled",
                                protect_parked=False)
            _inv_cancel_cache(sid)
        except Exception as _cancel_prop_err:
            print(
                f"[spec_orchestrator] cancel propagation failed (non-fatal): "
                f"{_cancel_prop_err}",
                flush=True,
            )


# ─────────────────────────────────────────────────────────────────────
# Module helpers
# ─────────────────────────────────────────────────────────────────────


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


__all__ = [
    "SpecOrchestrator",
    "legacy_orchestrators_enabled",
    "APPROVE_TODO_ACTION",
    "REVISE_TODO_ACTION",
]
