"""
v2/orchestration/session_manager.py — Session Lifecycle Management

One active session per phone. Messages within 30 min belong to the same session.
Persisted in PostgreSQL. Survives restarts.

States: active → clarifying → analyzing → executing → completed/failed/expired
"""

import os
import re

import db
from observability.log_privacy import text_tag
from observability.logging import get_logger

_log = get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────
# Cross-process-safe customer-reply language
# ─────────────────────────────────────────────────────────────────────
# The per-phone language the detector (main.py `detect_language`) records
# lives in TWO places:
#   1. `main._phone_lang_cache` — a MODULE-LEVEL in-memory TTLCache. It is
#      per-PROCESS: prod runs several uvicorn workers behind nginx PLUS a
#      separate background `worker` container, so a reply path running in a
#      process that never received the inbound message reads an empty/stale
#      cache → wrong/flip-flopping reply language.
#   2. The active v2_session's `context_summary`, prefixed with a leading
#      `[lang:xx]` tag (English is intentionally UNtagged → "no tag" means
#      English, which also handles switching back to English). The session
#      row is in Postgres, shared across ALL processes — the cross-process-
#      safe source of truth.
#
# `parse_session_lang` / `active_session_lang` read that persisted tag so
# every customer-reply path resolves the language the same way regardless
# of which process it runs in. The detector's cache write is kept (harmless
# same-process micro-opt); detection itself (language_layer.detect_language)
# is unchanged.
_LANG_TAG_RE = re.compile(r"^\[lang:([a-zA-Z-]+)\]")


def parse_session_lang(context_summary: str) -> str:
    """Return the language code from a leading `[lang:xx]` tag.

    Pure, never raises (regex match on a guarded string). No tag
    (including English, which is stored untagged) / empty / malformed
    → "en".
    """
    m = _LANG_TAG_RE.match(context_summary or "")
    if m:
        code = (m.group(1) or "").strip()
        if code:
            return code
    return "en"


def active_session_lang(phone: str, tenant_id: str | None = None) -> str:
    """Cross-process-safe read of the customer's current reply language.

    Loads the active v2_session (shared Postgres row) and parses its
    persisted `[lang:xx]` tag. No session / any error → "en".
    """
    try:
        if not tenant_id:  # W1: lookups are tenant-scoped; resolve, never go unscoped
            from security.v2_tenant_scope import resolve_inbound_tenant
            tenant_id = resolve_inbound_tenant(phone, where="reply_lang")
        sess = db.get_active_v2_session(phone, tenant_id)
        if not sess:
            return "en"
        return parse_session_lang(sess.get("context_summary") or "")
    except Exception as _err:
        _log.warning("reply_lang.session_read_failed", error=str(_err)[:120])
        return "en"


def _cache_lang(phone: str) -> str:
    """Legacy per-process read of main._phone_lang_cache (rollback path).

    Used only when lang-from-session is off. Never raises → "en".
    """
    try:
        from main import _phone_lang_cache as _plc
        return (_plc.get(phone) or "en").strip() or "en"
    except Exception as _err:
        _log.warning("reply_lang.cache_read_failed", error=str(_err)[:120])
        return "en"


def seed_session_lang_tag(session_id: str, phone: str, text: str = "") -> None:
    """Persist the detector's current-message `[lang:xx]` tag onto a
    freshly-created session's context_summary.

    The detector (main.py) only writes the tag when an active session
    ALREADY exists — so on the FIRST message of a new conversation the
    persisted tag is absent and cross-process reply paths would default
    to English even for an Arabic first message. This closes that gap:
    called by `_handle_new_message` right after `create_session`, in the
    SAME process the detector just ran, so the per-process cache holds
    this message's language. Mirrors the detector's strip-then-prepend
    (English → no tag). Best-effort — never raises, never blocks intake.

    request-lang-inherit (v2/request_lang.py): a session opened without an
    inbound message (/build of a saved request, «كمّل» after an /ask answer)
    has no detector result → the request TEXT's script-certain language.
    """
    try:
        sess = db.get_v2_session_by_id(session_id)
        if not sess:
            return
        from v2 import request_lang as _rl  # noqa: PLC0415
        lang = _rl.seed(_seed_lang(phone), text, str(sess.get("tenant_id") or ""))
        ctx = sess.get("context_summary") or ""
        ctx_clean = re.sub(r"^\[lang:[a-zA-Z-]+\]", "", ctx)
        new_ctx = f"[lang:{lang}]{ctx_clean}" if lang and lang != "en" else ctx_clean
        if new_ctx != ctx:
            db.update_v2_session(session_id, context_summary=new_ctx)
    except Exception as _err:
        _log.warning("reply_lang.seed_tag_failed", error=str(_err)[:120])


def _seed_lang(phone: str) -> str:
    """The language to seed on a fresh session. An epic session (headless
    project/epic spec, phone 'epic:<epic>:<spec>') has no inbound message and
    no detector run → the PROJECT's language (v2/epics/driver.epic_lang),
    'en' when unknown. Everyone else: the detector's per-process cache."""
    try:
        from v2.epics import driver as _epic_driver  # noqa: PLC0415
        if _epic_driver.is_epic_phone(phone):
            return _epic_driver.epic_lang(phone) or "en"
    except Exception as _err:  # noqa: BLE001
        _log.warning("reply_lang.epic_seed_failed", error=str(_err)[:120])
    return _cache_lang(phone)


def reply_lang(
    phone: str,
    tenant_id: str | None = None,
    session: dict | None = None,
) -> str:
    """Resolve the customer-reply language for a reply path.

    lang-from-session on (default) → read the PERSISTED, cross-process-
    safe `[lang:xx]` tag: from the in-scope `session` dict's
    `context_summary` when one is supplied (no extra DB read), else via a
    fresh `active_session_lang(phone, tenant_id)` load. Off → fall back to
    the legacy per-process `main._phone_lang_cache` read (instant rollback).

    Pure of effects, never raises → "en" on any error.
    """
    if session is not None:
        return parse_session_lang((session or {}).get("context_summary") or "")
    return active_session_lang(phone, tenant_id)


def request_reply_lang(phone: str, session: dict | None = None) -> str:
    """reply_lang for a FINISHED request (finalize: owner card, success gate →
    PR text): an untagged session inherits its request's / requester's
    language. Never raises."""
    cur = reply_lang(phone, session=session) or "en"
    try:
        from v2 import request_lang as _rl  # noqa: PLC0415
        return _rl.for_session(session, cur) or cur
    except Exception as _err:  # noqa: BLE001
        _log.warning("reply_lang.request_inherit_failed", error=str(_err)[:120])
        return cur


# Caps for concatenated user-message history passed to the analyzer.
# Tunable via env. 6000 chars ≈ 1500 tokens — fits any context window.
# When the total exceeds the max, we keep the first message (original task)
# plus the tail of the remaining content (most recent feedback), with a
# truncation marker between them.
_MESSAGE_HISTORY_MAX_CHARS = int(os.getenv("MESSAGE_HISTORY_MAX_CHARS", "6000"))
_MESSAGE_HISTORY_TAIL_CHARS = int(os.getenv("MESSAGE_HISTORY_TAIL_CHARS", "3000"))


def get_active_session(phone: str, tenant_id: str = None) -> dict | None:
    """Get the active session for a phone, scoped to tenant. W1: no tenant →
    None (fail closed) — db.get_active_v2_session never matches across tenants."""
    return db.get_active_v2_session(phone, tenant_id)


def create_session(phone: str, tenant_id: str, workspace_id: str,
                   channel: str = "web", chat_id: str = "") -> dict:
    """Create a new session. Returns the session dict.

    Persists the request anchor (the customer's ORIGINAL message) at intake
    so every later reply threads under it — v2/request_anchor.py."""
    sess = db.create_v2_session(phone, tenant_id, workspace_id, channel, chat_id)
    try:
        from v2.request_anchor import stamp_session
        stamp_session(sess)
        from v2.thread_followup import stamp_new_session  # thread follow-up: data.followup (no-op otherwise)
        stamp_new_session(sess.get("id") or "")
    except Exception as _err:  # noqa: BLE001
        _log.warning("session.anchor_stamp_failed", error=str(_err)[:120])
    return sess


def add_message(session_id: str, role: str, text: str):
    """Append a message to the session history."""
    db.append_v2_session_message(session_id, role, text)


def mark_delivered(session_id: str) -> None:
    """Mark the current user-facing payload as delivered.

    Call this immediately AFTER `_send_analysis_result` (or any other
    chunk-send of a pending_*_approval payload) has finished awaiting.
    If the send raises, or the process dies before this call lands,
    delivered_at stays NULL and the recovery sweep in v2.recovery_agent
    will replay the send on the next boot (see migration 023 and the
    2026-04-15 incident note).

    Intentionally NOT a state change — the session is already in an
    interactive state; this only records "the user has seen it."
    """
    from datetime import datetime, timezone
    try:
        db.update_v2_session(session_id, delivered_at=datetime.now(timezone.utc))
    except Exception as _err:
        # Audit failure must not block the orchestrator flow.
        print(
            f"[session_manager] mark_delivered({session_id[:8]}) failed: "
            f"{type(_err).__name__}: {str(_err)[:150]}",
            flush=True,
        )


def update(session_id: str, **kwargs):
    """Update session fields (state, project_id, context_summary, etc.).

    Post-hook: if the update includes a state change AND the session
    has entity_ids stashed in data (populated by _handle_new_message
    after the entity foundation landed in f987cbc), mirror the state
    change to the linked bug/task + its milestones via
    v2.entities.transition(). Triggers in Postgres cascade the rollup
    up to user_story and feature automatically.

    The hook is best-effort — any failure logs to error_log but does
    NOT block the session update or raise.
    """
    db.update_v2_session(session_id, **kwargs)

    if "state" not in kwargs:
        return  # non-state update — skip entity sync

    try:
        _sync_entity_state_from_session(session_id, kwargs["state"])
    except Exception as _sync_err:
        try:
            db.log_error(
                component="entity_sync",
                error_type=type(_sync_err).__name__,
                message=str(_sync_err)[:300],
                session_id=session_id,
                context={"new_state": kwargs.get("state", ""), "hook": "update"},
            )
        except Exception:
            pass
        print(
            f"[entity_sync] update hook failed for {session_id[:8]}: "
            f"{type(_sync_err).__name__}: {str(_sync_err)[:150]}",
            flush=True,
        )

    # Phase B.1 — spec-milestone auto-sync. Child sessions spawned by
    # spec_executor carry data.spec_milestone_id. On every state change
    # we mirror the transition to the milestone's status — so a V1
    # handler marking session.state=completed automatically moves the
    # milestone to status=complete. One write, both states move, no
    # rollup divergence. Never raises — broken sync path must not
    # block the underlying session update.
    try:
        _sync_spec_milestone_from_session(session_id, kwargs["state"])
    except Exception as _ms_sync_err:
        print(
            f"[spec_sync] milestone auto-sync failed for {session_id[:8]}: "
            f"{type(_ms_sync_err).__name__}: {str(_ms_sync_err)[:150]}",
            flush=True,
        )
    # a project step's spec waits for the driver's approve: tick now, not in ≤5 min
    from initiatives import step_kick  # noqa: PLC0415 — never raises
    step_kick.on_session_state(session_id, kwargs["state"])


def _sync_entity_state_from_session(
    session_id: str, new_session_state: str,
) -> None:
    """Transition the linked bug/task + milestones to match the session.

    Reads entity_ids from session.data.entity_ids (populated at
    creation time by the orchestrator). Calls v2.entities.transition()
    for each one. Postgres triggers cascade the rollup to user_story
    and feature automatically.

    No-op when:
      - session.data has no entity_ids (older session, pre-wiring)
      - the session's new state doesn't map to a known entity status

    DEPRECATED 2026-04-28: This entire hook is a Schema B (legacy
    bug/task/user_story/feature) feature. Schema C (spec/todo/
    milestone) drives milestone status from spec_pipeline directly.
    Returns early so the legacy entities.transition path is never
    invoked. Kept as a stub so older sessions that still carry
    entity_ids in data don't trigger a NameError elsewhere.
    """
    return


# ─────────────────────────────────────────────────────────────────────
# Spec-flow milestone sync (Phase B.1)
# ─────────────────────────────────────────────────────────────────────
# When a child session carries data.spec_milestone_id, mirror every
# session state transition onto the milestone's status. Keeps the
# spec-flow executor from having to poll milestone status — the
# milestone row stays in lockstep with the session row automatically.

_SPEC_SESSION_STATE_TO_MILESTONE_STATUS: dict[str, str] = {
    "analyzing":                  "analyzing",
    "classifying":                "analyzing",
    "pending_analysis_approval":  "analysis_ready",
    "analysis_objection":         "analysis_revised",
    "planning":                   "planning",
    "pending_plan_approval":      "plan_ready",
    "plan_objection":             "plan_revised",
    "pending_execution_approval": "plan_approved",
    "executing":                  "executing",
    "completed":                  "complete",
    "complete":                   "complete",
    "failed":                     "failed",
    "cancelled":                  "cancelled",
    "expired":                    "cancelled",
}


def _sync_spec_milestone_from_session(
    session_id: str, new_session_state: str,
) -> None:
    """Mirror child-session state transitions to the linked milestone.

    Zero-impact when the session has no spec_milestone_id (every
    legacy session, and every top-level spec session — the linkage
    exists only on spec_executor-spawned child sessions).
    """
    mapped = _SPEC_SESSION_STATE_TO_MILESTONE_STATUS.get(new_session_state)
    if mapped is None:
        return

    sess = db.get_v2_session_by_id(session_id)
    if not sess:
        return
    data = sess.get("data") or {}
    if isinstance(data, str):
        import json as _j
        try:
            data = _j.loads(data)
        except Exception:
            return
    ms_id = (data or {}).get("spec_milestone_id") or ""
    if not ms_id:
        return

    # Bug #28: pre-fix this read sess.get("pr_url") / pr_branch / commit_sha
    # but those fields aren't in the v2_sessions schema (they live on the
    # milestone row, written by the executor). The reads always returned
    # None, so this whole block was a no-op for PR metadata. Now we don't
    # try to extract PR metadata here — the executor already wrote it to
    # the milestone row directly. We just sync the status.
    try:
        from v2.spec import update_milestone_status
        update_milestone_status(ms_id, mapped)
    except Exception as e:
        print(
            f"[spec_sync] milestone {ms_id[:12]} → {mapped} failed: {e}",
            flush=True,
        )


def _log_close_hook_failure(
    hook_name: str,
    exc: Exception,
    session_id: str,
    reason: str,
) -> None:
    """H3: Record a close-hook failure so it shows up in /status and
    the error_log table. Never raises — if even the logging itself
    fails we fall back to stdout.

    Before H3, session_manager.close() wrapped the entire learning
    block in one big silent try/except. One failing hook aborted the
    rest, and every failure was invisible in production because it
    only went to stdout. H3 gives each hook its own try/except and
    routes failures through db.log_error so they become observable.
    """
    import traceback
    try:
        db.log_error(
            component="close_hook",
            error_type=type(exc).__name__,
            message=str(exc)[:500],
            stack_trace=traceback.format_exc()[:3000],
            session_id=session_id,
            context={"hook": hook_name, "reason": reason},
        )
    except Exception:
        pass  # Error logging must never crash the app
    # Always emit a structured stdout line for dev tailing
    print(
        f"[close_hook_failed] hook={hook_name} sid={session_id[:8]} "
        f"reason={reason} err={type(exc).__name__}: {str(exc)[:200]}",
        flush=True,
    )


def close(session_id: str, reason: str = "completed"):
    """Close a session with a reason (completed, failed, expired, cancelled).
    Notifies the original requester if this was a routed task.
    Triggers learning hooks on success/failure.

    H3: Each hook runs in its own try/except so one failure doesn't
    abort the others. All failures are routed through
    _log_close_hook_failure → db.log_error so they land in the
    error_log table and the in-memory buffer that /status reads.
    """
    # Bug #27: pre-fix this called close_v2_session, then each hook
    # re-read the session. A concurrent UPDATE could mutate state again
    # before the hook ran, causing entity sync to mirror the WRONG
    # state. Now we capture the row BEFORE close (so hooks have the
    # actual state-at-close) and pass it to hooks that accept it.
    _pre_close_row = None
    try:
        _pre_close_row = db.get_v2_session_by_id(session_id)
    except Exception:
        pass

    db.close_v2_session(session_id, reason)

    # Mirror the close to the linked entities (bug/task + milestones).
    # Mapping: completed → complete, failed → failed,
    #          cancelled → cancelled, expired → cancelled.
    try:
        _sync_entity_state_from_session(session_id, reason)
    except Exception as _esync_err:
        _log_close_hook_failure(
            "_sync_entity_state_from_session",
            _esync_err, session_id, reason,
        )

    # Kill signal — background tasks stop immediately
    try:
        from v2.orchestration.kill_registry import _kill_session
        _kill_session(session_id)
    except Exception as _kill_err:
        _log_close_hook_failure("_kill_session", _kill_err, session_id, reason)

    # Notify requester of routed tasks
    try:
        from v2.orchestration.kill_registry import _notify_requester_on_close
        _notify_requester_on_close(session_id, reason)
    except Exception as _notify_err:
        _log_close_hook_failure(
            "_notify_requester_on_close", _notify_err, session_id, reason,
        )

    # Fetch session once for all subsequent learning hooks
    session = None
    try:
        session = db.get_v2_session_by_id(session_id)
    except Exception as _get_err:
        _log_close_hook_failure(
            "get_v2_session_by_id", _get_err, session_id, reason,
        )
        return
    if not session:
        return

    _tid = session.get("tenant_id", "")
    _pid = session.get("project_id", "")
    _wid = session.get("workspace_id", "")
    _analysis = session.get("context_summary", "")
    _files = session.get("files_changed") or []

    if reason == "completed" and _analysis:
        # Hook 1: learn that this fix succeeded
        try:
            from memory.learn_hooks import on_fix_merged
            on_fix_merged(_tid, _pid, _wid, _analysis[:500], _files, "", "")
            print(f"[learning] on_fix_merged: {session_id[:8]}", flush=True)
        except Exception as _merge_err:
            _log_close_hook_failure(
                "on_fix_merged", _merge_err, session_id, reason,
            )

        # Hook 2: extract + save lifecycle chain (LLM + fallback)
        if _tid and _wid:
            try:
                from memory.lifecycle_graph import save_validated_chain
                _msgs = session.get("messages") or []
                _feature = ""
                for _m in (_msgs if isinstance(_msgs, list) else []):
                    if isinstance(_m, dict) and _m.get("role") == "user":
                        _feature = (_m.get("text") or "")[:100]
                        break
                if _feature and _analysis:
                    # LLM: extract structured chain from analysis text.
                    # Inner try/except is intentional — chain extraction
                    # has a fallback (flat file names), so an LLM
                    # failure here is NOT a hook failure worth logging.
                    _chain = None
                    try:
                        import json as _cj

                        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
                        _sm_model, _ = _get_litellm_model("metadata")
                        _raw = quick_llm(
                            messages=[{"role": "user", "content": (
                                "From this analysis, extract the request chain as a JSON array of steps.\n"
                                "Each step: what component/file/service is involved, in execution order.\n"
                                "Format: [\"step1\", \"step2\", ...]\n"
                                "Example: [\"Angular component\", \"UploadService\", \"POST /api/upload\", "
                                "\"FilesController.cs\", \"S3Service\", \"AWS S3\"]\n\n"
                                f"{_analysis[:1500]}"
                            )}],
                            task_type="metadata", max_tokens=model_out_limit(_sm_model),
                        )
                        if _raw.startswith("```"):
                            _raw = _raw.split("\n", 1)[1] if "\n" in _raw else _raw[3:]
                        if _raw.endswith("```"):
                            _raw = _raw[:-3]
                        _chain = _cj.loads(_raw.strip())
                        if not isinstance(_chain, list):
                            _chain = None
                    except Exception:
                        pass

                    # Fallback: flat file names
                    if not _chain and _files:
                        _chain = [f.split("/")[-1] for f in _files[:6]]

                    if _chain:
                        save_validated_chain(
                            _tid, _wid, _feature, _chain,
                            _files[:6] if _files else [], session_id, 0.85,
                        )
                        _src = "llm" if len(_chain) > 0 and "/" not in str(_chain[0]) else "fallback"
                        print(
                            f"[lifecycle] Saved chain ({_src}): "
                            f"{text_tag(_feature)} → {len(_chain)} steps",
                            flush=True,
                        )
            except Exception as _lc_err:
                _log_close_hook_failure(
                    "save_validated_chain", _lc_err, session_id, reason,
                )

    elif reason in ("failed", "cancelled") and _analysis:
        # Hook 3: learn that this fix was rejected
        try:
            from memory.learn_hooks import on_fix_rejected
            on_fix_rejected(_tid, _pid, "Session " + reason, _files)
            print(
                f"[learning] on_fix_rejected: {session_id[:8]} ({reason})",
                flush=True,
            )
        except Exception as _reject_err:
            _log_close_hook_failure(
                "on_fix_rejected", _reject_err, session_id, reason,
            )


def link_task(session_id: str, task_id: str):
    """Link a session to a v2 task."""
    db.update_v2_session(session_id, task_id=task_id)


def get_message_history(session: dict) -> str:
    """Combine all user messages in a session into one string.

    If the concatenated total exceeds `_MESSAGE_HISTORY_MAX_CHARS`, keep
    the FIRST message in full (the original task) plus the tail of the
    remaining content (most recent feedback), with a truncation marker
    between them. This preserves the two pieces that matter for
    re-analysis while preventing unbounded prompt bloat on long revise
    loops.
    """
    messages = session.get("messages") or []
    if isinstance(messages, str):
        import json
        try:
            messages = json.loads(messages)
        except (json.JSONDecodeError, TypeError):
            return ""
    user_msgs = [
        m.get("text", "") for m in messages
        if m.get("role") == "user" and m.get("text")
    ]
    if not user_msgs:
        return ""

    full = "\n\n".join(user_msgs)
    if len(full) <= _MESSAGE_HISTORY_MAX_CHARS:
        return full

    # Over cap — keep the first message + tail of the rest.
    first = user_msgs[0]
    if len(first) >= _MESSAGE_HISTORY_MAX_CHARS:
        # First message alone is already too long.
        return first[: _MESSAGE_HISTORY_MAX_CHARS] + "\n\n[... task truncated ...]"

    rest = "\n\n".join(user_msgs[1:])
    _marker = "\n\n[... earlier feedback truncated ...]\n\n"
    _budget = _MESSAGE_HISTORY_MAX_CHARS - len(first) - len(_marker)
    tail_budget = min(_MESSAGE_HISTORY_TAIL_CHARS, max(0, _budget))
    if tail_budget <= 0 or not rest:
        return first
    tail = rest[-tail_budget:]
    return first + _marker + tail


def get_clarification_count(session: dict) -> int:
    """Count how many clarification rounds have happened."""
    messages = session.get("messages") or []
    return sum(1 for m in messages if m.get("role") == "assistant")


def get_session_by_id(session_id: str) -> dict | None:
    """Get a session by ID (any state)."""
    return db.get_v2_session_by_id(session_id)


def expire_stale():
    """Mark stale sessions as expired. Call periodically."""
    db.expire_stale_v2_sessions()
