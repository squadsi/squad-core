"""v2/todo_messages.py — one threaded message per todo during execution, with
that todo's status as ONE swapped emoji reaction ON the todo message.

Product-owner requirement (2026-10-21, overrides "all status as emoji on the
customer message" for the execution phase). Incident: session e0153239 had a
2-todo plan; once execution started the customer saw only "✅ تمام، بلّشت" and
then nothing — every per-todo line ("═ Todo 1/2 …", "🔧 Running …") is a
status bubble that v2.request_status turns into a reaction on the customer's
message, so there was no visible per-step progress at all.

Now, when a todo starts:

  * ONE reply is posted under the customer's original message (the existing
    request anchor — Slack thread / WhatsApp quote / Telegram reply):
        "⚙️ الخطوة 1 من 2: <the todo's FULL text>"
    in the request's language, rendered for the reader (v2.audience: plain
    business language for tech_support). Never truncated — a long text is
    split at paragraph boundaries by v2.message_split into continuation
    messages under the same anchor; the FIRST chunk carries the reactions.
  * the todo's status is ONE reaction on that message, swapped as it moves:
        ⚙️ working → 🧪 verifying → ✅ done | ❌ failed | ✋ manual step |
        ⏭️ skipped
  * the next todo's message is posted when it starts (serial: after the
    previous one reached a terminal state; DAG-parallel: each when it starts).

The customer's original message keeps the OVERALL request status
(v2.request_status). No other progress text is sent.

The message handle (Slack ts / wamid / Telegram id) and the current status
are stored on the todo row (todos.data.customer_msg) so a restart/recovery
re-run REUSES the message instead of posting a second one.

Reactions not available (Slack app without reactions:write, bridge failure,
a channel without reactions) → a terminal state falls back to a short text
reply ("✅ الخطوة 1 من 2") so the customer is never left without the outcome.

.
"""
from __future__ import annotations

import asyncio
import os
import re
from contextvars import ContextVar
from typing import Optional

from observability.log_privacy import sha8
from observability.logging import get_logger

_log = get_logger("squadcode.todo_messages")

WORKING, VERIFYING = "working", "verifying"
DONE, FAILED, MANUAL, SKIPPED = "done", "failed", "manual", "skipped"
# ⚠️ needs attention: the step shipped, but its change left a cross-service
# contract mismatch (v2/contracts/drift_explain.py) — never shown as ✅ done.
ATTENTION = "attention"
TERMINAL = frozenset({DONE, FAILED, MANUAL, SKIPPED, ATTENTION})
_RANK = {WORKING: 0, VERIFYING: 1, DONE: 2, FAILED: 2, MANUAL: 2, SKIPPED: 2, ATTENTION: 2}

# The reaction per step status is the channel's (ChannelAdapter.step_reactions,
# declared by the chat add-on). No table = no reactions (text only).


def reactions_for(channel: str) -> dict:
    import channels as _channels  # noqa: PLC0415
    return dict(_channels.attr(channel, "step_reactions", {}) or {})


# Glyph used in the text fallback (any channel can show it as text).
GLYPH = {WORKING: "⚙️", VERIFYING: "🧪", DONE: "✅", FAILED: "❌",
         MANUAL: "✋", SKIPPED: "⏭️", ATTENTION: "⚠️"}
HEADER_EMOJI = "⚙️"

STEP_LABEL: dict[str, str] = {
    "en": "Step {i} of {n}",
    "ar": "الخطوة {i} من {n}",
    "tr": "Adım {i}/{n}",
    "es": "Paso {i} de {n}",
    "fr": "Étape {i} sur {n}",
    "pt": "Etapa {i} de {n}",
    "de": "Schritt {i} von {n}",
    "fa": "مرحله {i} از {n}",
    "zh": "第 {i} 步（共 {n} 步）",
}

_REC_KEY = "customer_msg"
_CHUNK_GAP_S = 0.3   # pause between continuation chunks (keeps channel order)


def enabled() -> bool:
    return True


def step_label(idx: int, total: int, lang: str) -> str:
    tpl = STEP_LABEL.get((lang or "en").lower()) or STEP_LABEL["en"]
    return tpl.format(i=int(idx) + 1, n=max(int(total or 0), int(idx) + 1))


def _strip_ids(text: str) -> str:
    """Internal ids out, line structure (paragraphs) kept."""
    try:
        from v2.orchestration.spec_pipeline_v2 import _strip_internal_ids
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.strip_ids_unavailable", error=str(e)[:80])
        return text
    return "\n".join(_strip_internal_ids(ln) if ln.strip() else "" for ln in text.split("\n"))


def _todo_data(todo: Optional[dict]) -> dict:
    d = (todo or {}).get("data") or {}
    if isinstance(d, str):
        import json
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("todo_msg.bad_todo_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def todo_parts(todo: Optional[dict]) -> tuple[str, str]:
    """(title, description) of a todo — both WHOLE (never shortened), ids
    stripped. The title is spec_gen's one-liner (todos.data.title), the
    description the full step text; either may be empty."""
    t = todo or {}
    title = str(t.get("title") or _todo_data(t).get("title") or "").strip()
    desc = str(t.get("description") or t.get("original_text") or "").strip()
    title, desc = _strip_ids(title).strip(), _strip_ids(desc).strip()
    if title and desc and (title == desc or desc.startswith(title)):
        title = ""
    return title, desc


def todo_text(todo: Optional[dict]) -> str:
    """The todo's FULL customer-facing text: title, then the description as
    its own paragraph. NEVER shortened."""
    title, desc = todo_parts(todo)
    return "\n\n".join(x for x in (title, desc) if x)


def compose(body: str, idx: int, total: int, lang: str, header: str = HEADER_EMOJI) -> str:
    return f"{header} {step_label(idx, total, lang)}: {body}".rstrip()


def status_for_result(result: Optional[dict], todo: Optional[dict] = None,
                      *, any_complete: Optional[bool] = None) -> str:
    """Terminal todo status for a recorded todo result."""
    r = result or {}
    d = _todo_data(todo)
    if (r.get("manual") or r.get("manual_step") or r.get("kind") == "manual"
            or d.get("manual") or d.get("manual_step") or d.get("kind") == "manual"):
        return MANUAL
    try:
        from v2.orchestration import planner_park as _pp
        if _pp.parked_kind(r):
            return MANUAL
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.parked_check_failed", error=str(e)[:80])
    if r.get("skipped"):
        return SKIPPED
    if r.get("ok"):
        if r.get("note") == "no executable milestones" and not r.get("milestones"):
            return DONE if any_complete else SKIPPED
        return DONE
    return FAILED


# ── context: which todo the current task works on ────────────────────────
_current: ContextVar[Optional[dict]] = ContextVar("sq_todo_msg_current", default=None)


def bind_current(session: dict, spec_id: str, todo_id: str, idx: int, total: int) -> None:
    _current.set({"session": session, "spec_id": spec_id, "todo_id": todo_id,
                  "idx": int(idx), "total": int(total or 0)})


def current() -> Optional[dict]:
    """The todo the current task works on ({idx, todo_id, announced, …}) or None."""
    return _current.get()


def _announced(rec: dict) -> None:
    """The todo's start is on screen: its message was posted / reused, or it
    went to the epic sink (a project step's thread — no message handle)."""
    cur = _current.get()
    if cur is not None and (rec.get("ts") or rec.get("channel") == "epic"):
        cur["announced"] = True


# ── persistence (todos.data.customer_msg) ────────────────────────────────

def epic_posted(rec: dict, attempt: str, what: str) -> bool:
    """PURE. 2026-11-03 (Alex, epic 31): a project step's todo line («⚙️ الخطوة N من M» /
    its outcome line) already went to the epic sink for THIS attempt (spec) — the sink has no
    message handle, so before this a retry / resume / restart posted it again (step 119 got
    «⚙️ الخطوة 2 من 4» three times). Deduped per todo per attempt key; a new attempt (a redo =
    a new spec) posts again."""
    return (rec or {}).get("channel") == "epic" and str((rec or {}).get("attempt") or "") ==         str(attempt or "") and what in ((rec or {}).get("posted") or [])


def _epic_mark(rec: dict, attempt: str, what: str) -> dict:
    same = str(rec.get("attempt") or "") == str(attempt or "")
    posted = list(rec.get("posted") or []) if same else []
    return {**rec, "channel": "epic", "attempt": str(attempt or ""),
            "posted": posted + ([what] if what not in posted else [])}


def _load_record_sync(todo_id: str) -> dict:
    if not todo_id:
        return {}
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT data FROM todos WHERE id = %s", (todo_id,))
        row = cur.fetchone()
    data = dict(row).get("data") if row else None
    if isinstance(data, str):
        import json
        try:
            data = json.loads(data)
        except ValueError as e:
            _log.debug("todo_msg.bad_todo_data", error=str(e)[:80])
            data = {}
    rec = data.get(_REC_KEY) if isinstance(data, dict) else None
    return dict(rec) if isinstance(rec, dict) else {}


def _save_record_sync(todo_id: str, rec: dict) -> None:
    if not todo_id:
        return
    from v2.spec import update_todo
    update_todo(todo_id, data={_REC_KEY: rec})


async def _load_record(todo_id: str) -> dict:
    try:
        return await asyncio.to_thread(_load_record_sync, todo_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.load_failed", todo=str(todo_id)[:14], error=str(e)[:120])
        return {}


async def _save_record(todo_id: str, rec: dict) -> None:
    try:
        await asyncio.to_thread(_save_record_sync, todo_id, rec)
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.save_failed", todo=str(todo_id)[:14], error=str(e)[:120])


_locks: dict[tuple, asyncio.Lock] = {}


def _lock(key: str) -> asyncio.Lock:
    """Per-todo lock (no double post when two paths start the same todo).
    Keyed by event loop too — a lock must never cross loops."""
    k = (id(asyncio.get_running_loop()), key)
    lk = _locks.get(k)
    if lk is None:
        if len(_locks) > 5000:
            _locks.clear()
        lk = _locks[k] = asyncio.Lock()
    return lk


# ── channel I/O ──────────────────────────────────────────────────────────

def _route(session: dict) -> tuple[str, str, str]:
    phone = str(session.get("phone") or "")
    channel = (session.get("channel") or "web").lower()
    chat_id = str(session.get("chat_id") or phone)
    return phone, channel, chat_id


def _anchor_sync(session: dict) -> Optional[dict]:
    from v2 import request_anchor as _ra
    a = _ra.anchor_of(session)
    if not a and session.get("id"):
        import db
        a = _ra.anchor_of(db.get_v2_session_by_id(session["id"]))
    return a


def _shadow() -> bool:
    return (os.getenv("LOCAL_SHADOW_MODE", "") or "").strip().lower() == "true"


async def _send_text(session: dict, text: str) -> Optional[str]:
    """Post text as a reply under the request anchor, split at paragraph
    boundaries (never truncated). Returns the FIRST chunk's handle. Bypasses
    the status-bubble policy on purpose: this IS the visible step message."""
    import shared
    phone, channel, chat_id = _route(session)
    import channels as _channels
    if not _channels.capability(channel, "person_chat"):
        return await shared.wa_send(phone, text, channel, chat_id)
    from v2 import (
        owner_minimal as _om,  # step posts AFTER the work live on the PR; during it → chat
    )
    if await _om.divert_session(session, text, "step"):
        return None
    if _shadow():
        _log.info("todo_msg.shadow_send", channel=channel, chars=len(text),
                  text_sha=sha8(text))
        return None
    anchor = None
    try:
        anchor = await asyncio.to_thread(_anchor_sync, session)
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.anchor_failed", error=str(e)[:120])
    reply_to = (anchor or {}).get("root") or (anchor or {}).get("msg_id") or None
    from v2.message_split import split_for_channel
    first = None
    for i, chunk in enumerate(split_for_channel(text, channel) or [text]):
        if i:
            await asyncio.sleep(_CHUNK_GAP_S)
        h = await shared._wa_send_raw(phone, chunk, channel, chat_id,
                                      reply_to=reply_to, session=session)
        if first is None:
            first = h
    return str(first) if first else None


async def _react(session: dict, rec: dict, status: str, prev: Optional[str]) -> bool:
    phone, channel, chat_id = _route(session)
    table = reactions_for(channel)
    handle = rec.get("ts")
    if not table or not handle or status not in table:
        return False
    if _shadow():
        _log.info("todo_msg.shadow_react", status=status, handle=str(handle)[:20])
        return False
    chat = str(rec.get("chat_id") or chat_id)
    from v2 import request_status as _rs
    # the channel adapter swaps the status reaction (one per message)
    return await _rs._bridge_reaction(phone, channel, chat, str(handle), table[status])


async def _render(session: dict, body: str) -> tuple[str, str]:
    """(rendered body, lang) for the todo text."""
    from v2 import audience as _aud
    from v2 import customer_outbound as _co
    lang = "en"
    try:
        lang = _co.session_lang(session)
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.lang_failed", error=str(e)[:80])
    try:
        tenant_id = session.get("tenant_id") or ""
        level = await asyncio.to_thread(_aud.level_for, session.get("phone") or "",
                                        tenant_id or None)
        out = await _aud.render(body, lang=lang, level=level,
                                project_names=_co._project_names(tenant_id))
        return (out or body).strip(), lang
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.render_failed", error=str(e)[:120])
        return body, lang


# ── step posts in step order ────────────────────────
def _spo_gate():
    from v2 import step_post_owner as _spo  # noqa: PLC0415
    return _spo.GATE


def _gate_on(session: Optional[dict], spec_id: str) -> bool:
    if not spec_id or not isinstance(session, dict):
        return False
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.order_flag_failed", error=str(e)[:80])
        return False


def _seed_sync(spec_id: str) -> list:
    """Step numbers of this spec already on screen / settled (a restart keeps the order it had)."""
    from v2.spec import list_todos_for_spec  # noqa: PLC0415
    out = []
    for i, t in enumerate(list_todos_for_spec(spec_id) or []):
        rec = _todo_data(t).get(_REC_KEY)
        rec = rec if isinstance(rec, dict) else {}
        if rec.get("ts") or rec.get("status") in TERMINAL or epic_posted(rec, spec_id, "start"):
            out.append(i)
    return out


async def _gate_seed(spec_id: str) -> None:
    g = _spo_gate()
    if g.known(spec_id):
        return
    seeded: list = []
    try:
        seeded = await asyncio.to_thread(_seed_sync, spec_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.order_seed_failed", error=str(e)[:120])
    g.seed(spec_id, seeded)


def _held_for_order(session: dict, spec_id: str, todo: dict, idx: int, total: int, status: str) -> bool:
    """A post about to go out for a todo that never had one: wait when a lower step is not on screen yet."""
    g = _spo_gate()
    if g.may_post(spec_id, idx):
        return False
    g.hold(spec_id, {"idx": int(idx), "todo_id": str(todo.get("id") or ""), "todo": todo, "session": session,
                     "total": int(total or 0), "status": status})
    _log.info("todo_msg.held_for_order", todo=str(todo.get("id") or "")[:14], idx=idx, status=status)
    return True


async def _post_held(spec_id: str, it: dict) -> bool:
    """Post one released step (with ⚙️), then show the newest status it reached while it waited."""
    session, todo = it.get("session") or {}, it.get("todo") or {}
    todo_id, idx, total = str(it.get("todo_id") or ""), int(it.get("idx") or 0), int(it.get("total") or 0)
    status = it.get("status") or WORKING
    if not todo_id or not session:
        _spo_gate().settle(spec_id, idx)
        return False
    posted = False
    try:
        async with _lock(todo_id):
            rec = await _load_record(todo_id)
            if not (rec.get("ts") or epic_posted(rec, spec_id, "start")):   # never twice (another path posted it)
                rec = await _post(session, todo, idx, total)
                posted = True
                if rec.get("channel") == "epic":
                    await _save_record(todo_id, _epic_mark(rec, spec_id, "start"))
    finally:
        _spo_gate().settle(spec_id, idx)                   # on screen (or failed): the next step may follow
    _log.info("todo_msg.released_in_order", todo=todo_id[:14], idx=idx, status=status, did_post=posted)
    if status == WORKING and rec.get("ts") and posted:
        await _react(session, rec, WORKING, None)
        rec["status"] = WORKING                       # (header ⚙️ shows it even without a reaction)
        await _save_record(todo_id, rec)
    elif status != WORKING:
        await _set_status(session, spec_id, todo, idx, status, total=total, force=False,
                          post_if_missing=status in TERMINAL, gate=False)
    return posted


async def _flush(spec_id: str, *, everything: bool = False) -> int:
    """Post every waiting step that may go out now, in step order (one flusher per spec at a time)."""
    n = 0
    try:
        async with _lock("flush:" + spec_id):
            while True:
                items = _spo_gate().release(spec_id, everything=everything)
                if not items:
                    break
                for it in items:
                    try:
                        n += bool(await _post_held(spec_id, it))
                    except Exception as e:  # noqa: BLE001
                        _spo_gate().settle(spec_id, int(it.get("idx") or 0))
                        _log.warning("todo_msg.release_failed", idx=it.get("idx"), error=str(e)[:160])
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.flush_failed", error=str(e)[:160])
    return n


_BG: set = set()


def _kick(spec_id: str) -> None:
    """Waiting posts that became free go out in the background — a step never waits for another step's post."""
    try:
        if not _spo_gate().has_held(spec_id):
            return
        t = asyncio.get_running_loop().create_task(_flush(spec_id))
        _BG.add(t)
        t.add_done_callback(_BG.discard)
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.kick_failed", error=str(e)[:160])


async def drain() -> None:
    """Wait for the background releases of this loop (tests; flush())."""
    loop = asyncio.get_running_loop()
    while True:
        mine = [t for t in list(_BG) if t.get_loop() is loop and not t.done()]
        if not mine:
            return
        await asyncio.gather(*mine, return_exceptions=True)


async def flush(spec_id: str) -> int:
    """The run of this spec ended (DAG driver / finalize): every post still waiting goes out, in step order.
    Returns how many were posted. Never raises."""
    if not spec_id:
        return 0
    try:
        await drain()
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.drain_failed", error=str(e)[:160])
    return await _flush(spec_id, everything=True)


# ── public API ───────────────────────────────────────────────────────────

_AR_LETTERS = re.compile("[\u0621-\u064A]")


def _session_lang(session: dict) -> str:
    try:
        from v2 import customer_outbound as _co  # noqa: PLC0415
        return _co.session_lang(session) or "en"
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.lang_failed", error=str(e)[:80])
        return "en"


async def _owner_text(session: dict, todo: dict, title: str, desc: str) -> tuple[list, str]:
    """(rendered parts, lang) — one short plain sentence, in the reader's chat register."""
    from v2 import owner_internals as _oi  # noqa: PLC0415
    from v2 import step_post_owner as _spo  # noqa: PLC0415
    title, body = _spo.owner_parts(title, desc, todo, _oi.session_terms(session))
    lang = _session_lang(session)
    parts: list = []
    for part in (title, body):
        if not part:
            continue
        if lang.lower().startswith("ar") and _AR_LETTERS.search(part):
            parts.append(part)              # already Arabic: the register pass below, never the translator
        else:
            out, lang = await _render(session, part)
            parts.append(out)
    if lang.lower().startswith("ar") and parts:
        parts = await _spo.in_register(parts, _spo.dialect_for(session))
    return parts, lang


async def _post(session: dict, todo: dict, idx: int, total: int,
                header: str = HEADER_EMOJI) -> dict:
    title, desc = todo_parts(todo)
    from v2 import step_plain as _sp  # noqa: PLC0415 — what changes, not the code
    from v2 import step_post_owner as _spo  # noqa: PLC0415 — plain, in the owner's dialect
    tenant_id = str((session or {}).get("tenant_id") or "")
    title, desc = _sp.for_owner(title, desc, todo, tenant_id)
    parts, lang = [], "en"
    parts, lang = await _owner_text(session, todo, title, desc)
    text = compose("\n\n".join(parts) or f"#{int(idx) + 1}", idx, total, lang, header)
    text = _spo.owner_words(text, session)
    handle = await _send_text(session, text)
    _phone, channel, chat_id = _route(session)
    rec = {"ts": handle, "chat_id": chat_id, "channel": channel, "idx": int(idx),
           "total": int(total or 0), "lang": lang, "status": None}
    if handle:
        await _save_record(str(todo.get("id") or ""), rec)
        _log.info("todo_msg.posted", todo=str(todo.get("id") or "")[:14], idx=idx,
                  chars=len(text), channel=channel)
    else:
        _log.warning("todo_msg.post_failed", idx=idx, channel=channel)
    return rec


async def start(session: dict, spec_id: str, todo: dict, idx: int, total: int) -> Optional[str]:
    """A todo starts (or restarts): make sure its message exists — reuse the
    stored one after a restart/retry, else post it — and show ⚙️ on it.
    Returns the message handle, or None (flag off / send failed / held for
    step order). Never raises."""
    out = await _start(session, spec_id, todo, idx, total)
    if _gate_on(session, spec_id):
        _kick(spec_id)      # the posts this one was the last missing step for
    return out


async def _start(session: dict, spec_id: str, todo: dict, idx: int, total: int) -> Optional[str]:
    if not session or not todo:
        return None
    todo_id = str(todo.get("id") or "")
    if not todo_id:
        return None
    gate = _gate_on(session, spec_id)
    try:
        bind_current(session, spec_id, todo_id, idx, total)
        if gate:
            await _gate_seed(spec_id)
        async with _lock(todo_id):
            rec = await _load_record(todo_id)
            reused = bool(rec.get("ts")) or epic_posted(rec, spec_id, "start")
            if reused and gate:
                _spo_gate().settle(spec_id, idx)
            if reused and not rec.get("ts"):    # a project step: already in its thread
                _announced(rec)
                _log.info("todo_msg.epic_dedup", todo=todo_id[:14], idx=idx)
                return None
            if not reused and gate and not _spo_gate().may_post(spec_id, idx):
                # a lower-numbered step is not on screen yet — this post waits for it
                _spo_gate().hold(spec_id, {"idx": int(idx), "todo_id": todo_id, "todo": todo, "session": session,
                                           "total": int(total or 0), "status": WORKING})
                _log.info("todo_msg.held_for_order", todo=todo_id[:14], idx=idx)
                return None
            if not reused:
                rec = await _post(session, todo, idx, total)
                if gate:
                    _spo_gate().settle(spec_id, idx)
                _announced(rec)
                if rec.get("channel") == "epic":
                    await _save_record(todo_id, _epic_mark(rec, spec_id, "start"))
                if not rec.get("ts"):
                    return None
            _announced(rec)
            prev = rec.get("status")
            if prev != WORKING:
                if await _react(session, rec, WORKING, prev) or prev is None:
                    rec["status"] = WORKING   # (header ⚙️ shows it even without a reaction)
                await _save_record(todo_id, rec)
            _log.info("todo_msg.started", todo=todo_id[:14], idx=idx, reused=reused,
                      prev=prev or "-")
        try:
            from v2 import request_status as _rs
            await _rs.mark(session.get("id"), _rs.WORKING)
        except Exception as e:  # noqa: BLE001
            _log.debug("todo_msg.request_mark_failed", error=str(e)[:80])
        return rec.get("ts")
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.start_failed", todo=todo_id[:14], error=str(e)[:160])
        return None


async def set_status(session: dict, spec_id: str, todo, idx: int,
                     status: str, *, total: int = 0, force: bool = False,
                     post_if_missing: bool = False) -> bool:
    """Swap the todo's status reaction on its own message. Monotone (a late
    beat never drags ✅ back to ⚙️) unless force. A terminal state the channel
    cannot show as a reaction is sent as a short text reply. A todo whose post
    waits for step order keeps the newest status on the
    waiting post; it is shown when the post goes out. Never raises."""
    if not session or status not in _RANK:
        return False
    if isinstance(todo, str):
        todo = {"id": todo}
    todo_id = str((todo or {}).get("id") or "")
    if not todo_id:
        return False
    gate = _gate_on(session, spec_id)
    if gate:
        it = _spo_gate().held(spec_id, todo_id=todo_id)
        if it is not None:
            prev = it.get("status")
            if force or prev not in TERMINAL:
                richer = todo if todo_text(todo) else it.get("todo")
                _spo_gate().hold(spec_id, {**it, "status": status, "todo": richer or it.get("todo")})
            _log.info("todo_msg.held_status", todo=todo_id[:14], idx=idx, status=status)
            return True
    ok = await _set_status(session, spec_id, todo, idx, status, total=total, force=force,
                           post_if_missing=post_if_missing, gate=gate)
    if gate:
        _kick(spec_id)
    return ok


async def _set_status(session: dict, spec_id: str, todo: dict, idx: int, status: str, *, total: int,
                      force: bool, post_if_missing: bool, gate: bool) -> bool:
    todo_id = str((todo or {}).get("id") or "")
    try:
        async with _lock(todo_id):
            rec = await _load_record(todo_id)
            if not rec.get("ts") and _route(session)[1] == "epic":
                # a project step (epic sink, no handle): its outcome line once per attempt
                if epic_posted(rec, spec_id, status):
                    return True
                if status not in TERMINAL or not (post_if_missing and todo_text(todo)):
                    if gate and status in TERMINAL:
                        _spo_gate().settle(spec_id, idx)      # never posted: no longer a step to wait for
                    return False
                if gate and _held_for_order(session, spec_id, todo, idx, total, status):
                    return True
                rec2 = await _post(session, todo, idx, total, header=GLYPH.get(status, HEADER_EMOJI))
                if gate:
                    _spo_gate().settle(spec_id, idx)
                await _save_record(todo_id, {**_epic_mark({**rec, **rec2}, spec_id, status),
                                             "status": status})
                return True
            if not rec.get("ts"):
                if not (post_if_missing and todo_text(todo)):
                    if gate and status in TERMINAL:
                        _spo_gate().settle(spec_id, idx)      # never posted: no longer a step to wait for
                    return False
                if gate and _held_for_order(session, spec_id, todo, idx, total, status):
                    return True
                # a todo that never ran (manual step / nothing to do) is
                # posted with its outcome glyph instead of ⚙️
                rec = await _post(session, todo, idx, total, header=GLYPH.get(status, HEADER_EMOJI))
                if gate:
                    _spo_gate().settle(spec_id, idx)
                if not rec.get("ts"):
                    return False
            prev = rec.get("status")
            if prev == status:
                return True
            if prev in TERMINAL and not force:
                return False
            if (prev and not force and status not in TERMINAL
                    and _RANK.get(status, 0) < _RANK.get(prev, 0)):
                return False
            ok = await _react(session, rec, status, prev)
            if not ok and status in TERMINAL:
                lang = rec.get("lang") or "en"
                label = step_label(rec.get("idx", idx), rec.get("total") or total, lang)
                ok = bool(await _send_text(session, f"{GLYPH[status]} {label}"))
                rec["fallback_text"] = ok
            if ok or status in TERMINAL:
                rec["status"] = status
                await _save_record(todo_id, rec)
            _log.info("todo_msg.status", todo=todo_id[:14], idx=idx, status=status,
                      prev=prev or "-", reacted=ok)
            return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.status_failed", todo=todo_id[:14], error=str(e)[:160])
        return False


async def mark_current(status: str) -> bool:
    """Status for the todo the current task works on (bound by start()).
    Used where only the executor knows the stage (validation → 🧪)."""
    cur = _current.get()
    if not cur:
        return False
    return await set_status(cur["session"], cur["spec_id"], cur["todo_id"], cur["idx"],
                            status, total=cur.get("total") or 0)


def _any_milestone_complete(todo_id: str) -> bool:
    try:
        from v2.spec import list_milestones_for_todo
        return any((m.get("status") or "").lower() == "complete"
                   for m in (list_milestones_for_todo(todo_id) or []))
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.ms_lookup_failed", error=str(e)[:80])
        return False


async def finish(session: dict, spec_id: str, todo: dict, idx: int, total: int,
                 result: Optional[dict], *, status: Optional[str] = None) -> bool:
    """A todo reached its terminal state: show it on the todo's message
    (posting the message first if this todo never got one — every todo gets
    exactly one message). Never raises."""
    if not todo:
        return False
    try:
        if status is None:
            any_complete = None
            r = result or {}
            if r.get("ok") and r.get("note") == "no executable milestones":
                any_complete = await asyncio.to_thread(
                    _any_milestone_complete, str(todo.get("id") or ""))
            status = status_for_result(result, todo, any_complete=any_complete)
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_msg.finish_status_failed", error=str(e)[:80])
        status = DONE if (result or {}).get("ok") else FAILED
    return await set_status(session, spec_id, todo, idx, status, total=total,
                            post_if_missing=True)


async def attention(session: dict, todo_id: str, idx: int, total: int, note: str,
                    *, react: bool = True) -> bool:
    """A finished step whose change left a cross-service contract mismatch:
    swap its reaction to ⚠️ (even over ✅ — the honest state) and post `note`
    (what differs / where / what to do) under the request anchor, rendered for
    the reader. Returns True when the customer can see it. Never raises."""
    if not session or not todo_id:
        return False
    try:
        shown = False
        async with _lock(todo_id):
            rec = await _load_record(todo_id)
            prev = rec.get("status")
            if react and rec.get("ts") and prev != ATTENTION:
                shown = await _react(session, rec, ATTENTION, prev)
                rec["status"] = ATTENTION
                await _save_record(todo_id, rec)
            elif prev == ATTENTION:
                shown = True
        if note and note.strip():
            body, _lang = await _render(session, note)
            shown = bool(await _send_text(session, body)) or shown
        _log.info("todo_msg.attention", todo=str(todo_id)[:14], idx=idx, total=total,
                  reacted=react, noted=bool(note))
        return shown
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.attention_failed", todo=str(todo_id)[:14], error=str(e)[:160])
        return False


async def close_out(session: dict, spec_id: str, todo_ids: list, completed: list,
                    *, exclude_idx: Optional[int] = None, total: int = 0,
                    final: bool = False, flush_all: bool = False) -> int:
    """Safety net (serial driver: next todo's kickoff + finalize): a todo
    message still showing ⚙️/🧪 whose todo already has a recorded result gets
    its terminal emoji. At finalize (final=True) a message with no result at
    all (cancelled mid-run) shows ⏭️. Only todos that HAVE a message are
    touched. Returns how many were updated. Never raises."""
    if not session:
        return 0
    if flush_all and _gate_on(session, spec_id):
        await flush(spec_id)         # nothing stays waiting past the end of the run
    last: dict[int, dict] = {}
    for r in completed or []:
        if isinstance(r, dict) and isinstance(r.get("idx"), int):
            last[r["idx"]] = r
    n = 0
    try:
        for i, tid in enumerate(todo_ids or []):
            if not tid or i == exclude_idx:
                continue
            rec = await _load_record(str(tid))
            if not rec.get("ts") or rec.get("status") in TERMINAL:
                continue
            if i in last:
                st = status_for_result(last[i], None, any_complete=True)
            elif final:
                st = SKIPPED
            else:
                continue
            await set_status(session, spec_id, str(tid), i, st, total=total)
            n += 1
    except Exception as e:  # noqa: BLE001
        _log.warning("todo_msg.close_out_failed", error=str(e)[:160])
    return n
