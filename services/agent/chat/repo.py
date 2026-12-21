"""chat/repo.py — SQL for ui_actions + conversation_context (alembic 095/096).

The only module that touches the two tables. Every statement runs in its own
short transaction under SET LOCAL lock_timeout / statement_timeout, so a click
can never queue behind (or hold) a long lock: the decision itself is locked by
the domain code (initiatives.store / plan_store, decision_log FOR UPDATE).

Idempotency is a single conditional UPDATE (claim): state 'open' -> 'used'
RETURNING the row. Two concurrent clicks (two channels, a Slack retry, a
double tap) race on one row; exactly one wins, the other gets None.

Keys are (tenant_id, user_id) — the Squad user, never a phone (2026-05-11
cross-tenant incident).
"""
from __future__ import annotations

import json
import secrets
import string
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_ALPHABET = string.ascii_letters + string.digits
_TIMEOUTS = ("SET LOCAL lock_timeout = '2s'", "SET LOCAL statement_timeout = '5s'")
ACTION_TTL_DAYS = 14


def new_action_id() -> str:
    """12-char base62 (~71 bits): unguessable, fits 'sqa:<id>:<key>' in
    Telegram's 64-byte callback_data and Slack's button value."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(12))


def _db():
    import db  # noqa: PLC0415
    return db


def _load(v: Any) -> Any:
    if isinstance(v, (str, bytes)):
        try:
            return json.loads(v)
        except ValueError as e:
            log.debug("chat_repo_bad_json", error=str(e)[:120])
            return None
    return v


def _row(r) -> Optional[dict]:
    if not r:
        return None
    d = dict(r)
    for k in ("subject_json", "options_json", "deliveries_json", "pending_input",
              "numbered_map"):
        if k in d:
            d[k] = _load(d[k])
    return d


def _exec(sql: str, params: tuple = (), *, fetch: str = "") -> Any:
    with _db().get_cursor() as cur:
        for s in _TIMEOUTS:
            cur.execute(s)
        cur.execute(sql, params)
        if fetch == "one":
            return _row(cur.fetchone())
        if fetch == "all":
            return [_row(r) for r in cur.fetchall()]
        return cur.rowcount


# ── ui_actions ───────────────────────────────────────────────────────────

def create_action(*, tenant_id: str, actor_user_id: str, kind: str, initiative_id: str,
                  decision_id: Optional[int], subject: dict, options: list) -> str:
    aid = new_action_id()
    _exec("INSERT INTO ui_actions (id, tenant_id, actor_user_id, kind, initiative_id, "
          "decision_id, subject_json, options_json, expires_at) VALUES "
          "(%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, "
          f"now() + interval '{ACTION_TTL_DAYS} days')",
          (aid, tenant_id, actor_user_id or None, kind, initiative_id or None,
           int(decision_id) if decision_id else None,
           json.dumps(subject, ensure_ascii=False), json.dumps(options, ensure_ascii=False)))
    return aid


def add_delivery(action_id: str, delivery: dict) -> None:
    _exec("UPDATE ui_actions SET deliveries_json = deliveries_json || %s::jsonb, "
          "updated_at = now() WHERE id = %s",
          (json.dumps([delivery]), action_id))


def get_action(action_id: str) -> Optional[dict]:
    return _exec("SELECT *, (expires_at < now()) AS is_expired FROM ui_actions WHERE id = %s",
                 (action_id,), fetch="one")


def claim(action_id: str, *, user_id: str, option: str, channel: str) -> Optional[dict]:
    """open -> used, atomically, at DECISION level. None = somebody/something
    else got there first (used / superseded / expired).

    One decision can have several cards (the A's, the escalation target's,
    on several channels). Every decision card of that decision is locked
    (FOR UPDATE, tiny transaction, lock_timeout 2s) and the claim fails when
    any of them is already 'used' — a concurrent click on another copy waits
    for the first commit, then sees it. A consult note (C) never blocks or
    is blocked by the decision itself."""
    with _db().get_cursor() as cur:
        for s in _TIMEOUTS:
            cur.execute(s)
        cur.execute("SELECT kind, tenant_id, decision_id FROM ui_actions WHERE id = %s",
                    (action_id,))
        me = cur.fetchone()
        if not me:
            return None
        if me["kind"] != "consult" and me["decision_id"]:
            cur.execute("SELECT id, state FROM ui_actions WHERE tenant_id = %s AND "
                        "decision_id = %s AND kind <> 'consult' ORDER BY id FOR UPDATE",
                        (me["tenant_id"], me["decision_id"]))
            if any(r["state"] == "used" for r in cur.fetchall()):
                return None
        cur.execute("UPDATE ui_actions SET state = 'used', used_by = %s, used_option = %s, "
                    "used_at = now(), used_channel = %s, updated_at = now() "
                    "WHERE id = %s AND state = 'open' AND expires_at > now() RETURNING *",
                    (user_id, option, channel, action_id))
        return _row(cur.fetchone())


def release(action_id: str, *, user_id: str) -> None:
    """Undo our own claim when the domain refused (nothing was decided)."""
    _exec("UPDATE ui_actions SET state = 'open', used_by = NULL, used_option = NULL, "
          "used_at = NULL, used_channel = NULL, updated_at = now() "
          "WHERE id = %s AND state = 'used' AND used_by = %s", (action_id, user_id))


def open_for_decision(tenant_id: str, decision_id: int) -> list:
    return _exec("SELECT * FROM ui_actions WHERE tenant_id = %s AND decision_id = %s "
                 "AND state = 'open'", (tenant_id, int(decision_id)), fetch="all")


def for_decision(tenant_id: str, decision_id: int) -> list:
    """Every card of a decision, any state (closing duplicates in place)."""
    return _exec("SELECT * FROM ui_actions WHERE tenant_id = %s AND decision_id = %s "
                 "ORDER BY created_at, id", (tenant_id, int(decision_id)), fetch="all") or []


def open_copies(tenant_id: str, decision_id: int, user_id: str, *, consult: bool = False) -> list:
    """Open cards of ONE decision for ONE person (the A's copies, or a C's
    consult copies), oldest first, with their age in seconds — the dedupe
    key of chat/actions.deliver_card / present_here (2026-10-29)."""
    op = "=" if consult else "<>"
    return _exec("SELECT *, EXTRACT(EPOCH FROM (now() - created_at))::int AS age_s "
                 "FROM ui_actions WHERE tenant_id = %s AND decision_id = %s AND "
                 f"actor_user_id = %s AND state = 'open' AND kind {op} 'consult' "
                 "ORDER BY created_at, id", (tenant_id, int(decision_id), user_id),
                 fetch="all") or []


def open_for_initiative(tenant_id: str, initiative_id: str) -> list:
    return _exec("SELECT * FROM ui_actions WHERE tenant_id = %s AND initiative_id = %s "
                 "AND state = 'open' ORDER BY created_at", (tenant_id, initiative_id),
                 fetch="all")


def supersede(action_id: str, state: str = "superseded") -> bool:
    """open -> superseded | expired. True when this call closed it."""
    return bool(_exec("UPDATE ui_actions SET state = %s, updated_at = now() "
                      "WHERE id = %s AND state = 'open'", (state, action_id)))


def refresh_card(action_id: str, *, body: str, options: list, footer: Optional[str] = None,
                 ui: Optional[dict] = None) -> bool:
    """Re-write an OPEN card's text + buttons in place (2026-10-27: the short
    architecture card replaces the long one on the same message). The state,
    claim and deliveries never change. True when the open card was updated."""
    patch = {"body": body[:12000]}
    if footer is not None:
        patch["footer"] = footer
    if ui is not None:      # 2026-11-02: a ui card whose list changed (merge card) keeps its data true
        patch["ui"] = ui
    return bool(_exec("UPDATE ui_actions SET subject_json = subject_json || %s::jsonb, "
                      "options_json = %s::jsonb, updated_at = now() "
                      "WHERE id = %s AND state = 'open'",
                      (json.dumps(patch, ensure_ascii=False),
                       json.dumps(options, ensure_ascii=False), action_id)))


def open_for_user(tenant_id: str, user_id: str, limit: int = 20) -> list:
    """The user's open, unexpired decision cards (newest first) — typed
    replies ('approve', '1', …) resolve against these (CHAT-UX P2)."""
    return _exec("SELECT * FROM ui_actions WHERE tenant_id = %s AND actor_user_id = %s "
                 "AND state = 'open' AND expires_at > now() ORDER BY created_at DESC LIMIT %s",
                 (tenant_id, user_id, int(limit)), fetch="all")


CLEANUP_KEEP_DAYS = 90


def cleanup(keep_days: int = CLEANUP_KEEP_DAYS, batch: int = 500) -> dict:
    """Scheduled hygiene (worker cron): open cards past expires_at -> 'expired'
    (the buttons then answer 'expired' without a DB race), closed cards older
    than keep_days are deleted (decision_log keeps the audit of who decided),
    and stale pending_input / numbered_map entries are dropped. Bounded
    batches, short timeouts — never a long lock."""
    out = {}
    out["expired"] = _exec(
        "UPDATE ui_actions SET state = 'expired', updated_at = now() WHERE id IN ("
        "SELECT id FROM ui_actions WHERE state = 'open' AND expires_at < now() LIMIT %s)",
        (int(batch),))
    out["deleted"] = _exec(
        "DELETE FROM ui_actions WHERE id IN (SELECT id FROM ui_actions WHERE state <> 'open' "
        "AND updated_at < now() - make_interval(days => %s) LIMIT %s)",
        (int(keep_days), int(batch)))
    out["ctx_cleared"] = _exec(
        "UPDATE conversation_context SET pending_input = CASE WHEN "
        "(pending_input->>'expires_at')::timestamptz < now() THEN NULL ELSE pending_input END, "
        "numbered_map = CASE WHEN (numbered_map->>'expires_at')::timestamptz < now() "
        "THEN NULL ELSE numbered_map END, updated_at = now() "
        "WHERE (pending_input IS NOT NULL AND (pending_input->>'expires_at')::timestamptz < now()) "
        "OR (numbered_map IS NOT NULL AND (numbered_map->>'expires_at')::timestamptz < now())")
    return out


# ── conversation_context ────────────────────────────────────────────────

def ctx_get(tenant_id: str, user_id: str) -> Optional[dict]:
    return _exec("SELECT * FROM conversation_context WHERE tenant_id = %s AND user_id = %s",
                 (tenant_id, user_id), fetch="one")


def ctx_set_pending(tenant_id: str, user_id: str, pending: Optional[dict]) -> None:
    _exec("INSERT INTO conversation_context (tenant_id, user_id, pending_input) "
          "VALUES (%s, %s, %s::jsonb) ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
          "pending_input = EXCLUDED.pending_input, updated_at = now()",
          (tenant_id, user_id, json.dumps(pending, ensure_ascii=False) if pending else None))


def ctx_clear_pending(tenant_id: str, user_id: str, action_id: str = "") -> None:
    """Clear the pending input (only when it still points at action_id, if given)."""
    if action_id:
        _exec("UPDATE conversation_context SET pending_input = NULL, updated_at = now() "
              "WHERE tenant_id = %s AND user_id = %s AND pending_input->>'action_id' = %s",
              (tenant_id, user_id, action_id))
    else:
        _exec("UPDATE conversation_context SET pending_input = NULL, updated_at = now() "
              "WHERE tenant_id = %s AND user_id = %s AND pending_input IS NOT NULL",
              (tenant_id, user_id))


def ctx_set_numbered(tenant_id: str, user_id: str, numbered: Optional[dict]) -> None:
    """The numbered-reply map (newest card / pick list wins)."""
    _exec("INSERT INTO conversation_context (tenant_id, user_id, numbered_map) "
          "VALUES (%s, %s, %s::jsonb) ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
          "numbered_map = EXCLUDED.numbered_map, updated_at = now()",
          (tenant_id, user_id, json.dumps(numbered, ensure_ascii=False) if numbered else None))


def ctx_clear_numbered(tenant_id: str, user_id: str, token: str = "") -> None:
    """Clear the numbered map (only when it is still the given one, if given)."""
    if token:
        _exec("UPDATE conversation_context SET numbered_map = NULL, updated_at = now() "
              "WHERE tenant_id = %s AND user_id = %s AND numbered_map->>'token' = %s",
              (tenant_id, user_id, token))
    else:
        _exec("UPDATE conversation_context SET numbered_map = NULL, updated_at = now() "
              "WHERE tenant_id = %s AND user_id = %s AND numbered_map IS NOT NULL",
              (tenant_id, user_id))


def spec_waiting_for(tenant_id: str, phone: str) -> bool:
    """True when this chat identity has a spec session waiting for its
    approval — then typed words ('approve', 'موافق', …) stay with the spec
    flow (legacy behaviour) and are never taken by a card."""
    if not phone:
        return False
    r = _exec("SELECT 1 AS x FROM v2_sessions WHERE tenant_id = %s AND phone = %s AND state IN "
              "('spec_pending_approval', 'spec_pending_confirmation', "
              "'spec_todos_pending_approval') AND updated_at > now() - interval '3 days' LIMIT 1",
              (tenant_id, phone), fetch="one")
    return bool(r)


def ctx_touch(tenant_id: str, user_id: str, *, channel: str = "", chat: str = "",
              project_id: str = "", lang: str = "") -> None:
    """Last channel the user wrote on (cards go there), current project, lang."""
    _exec("INSERT INTO conversation_context (tenant_id, user_id, last_channel, last_chat, "
          "last_seen_at, current_project_id, lang) VALUES (%s, %s, NULLIF(%s, ''), "
          "NULLIF(%s, ''), CASE WHEN %s = '' THEN NULL ELSE now() END, NULLIF(%s, ''), "
          "NULLIF(%s, '')) "
          "ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
          "last_channel = COALESCE(EXCLUDED.last_channel, conversation_context.last_channel), "
          "last_chat = COALESCE(EXCLUDED.last_chat, conversation_context.last_chat), "
          "last_seen_at = COALESCE(EXCLUDED.last_seen_at, conversation_context.last_seen_at), "
          "current_project_id = COALESCE(EXCLUDED.current_project_id, "
          "conversation_context.current_project_id), "
          "lang = COALESCE(EXCLUDED.lang, conversation_context.lang), updated_at = now()",
          (tenant_id, user_id, channel or "", chat or "", channel or "", project_id or "",
           lang or ""))


def user_in_tenant(tenant_id: str, ref: str, *, phones: tuple = ()) -> Optional[dict]:
    """The Squad user in THIS tenant for an inbound 'phone' (Slack passes
    the Squad user id; WhatsApp / Telegram a phone). Never crosses tenants."""
    ids = [p for p in (ref, *phones) if p]
    if not ids:
        return None
    return _exec("SELECT id, role, name, lang FROM users WHERE tenant_id = %s AND "
                 "(id = %s OR phone = ANY(%s)) ORDER BY (id = %s) DESC LIMIT 1",
                 (tenant_id, ref, ids, ref), fetch="one")


