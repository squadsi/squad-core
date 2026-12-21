"""initiatives/threads.py — ONE thread per project per chat (owner ask 2026-10-30).

Alex: "the project's steps come back as new messages — make everything related
to the project a thread under it, cleaner and more organized."

Every outbound message of a Projects PROJECT (kickoff chat, sheet, inventory,
decision / question / plan / diff cards, check-ins, step progress, PR cards,
merge notices, goal-run / design reports, done cards, pause / resume, errors)
is posted as a REPLY under one root message per (project, channel, chat):

    📁 *مشروع <name>*
    <the stage tracker>
    🎯 الهدف 2 من 3 · الخطوة 4 من 9 — <step>
    ❓ ناطرك: 1
    🧵 كل رسائل المشروع بهالسلسلة

The root's status lines are edited in place (chat.update / editMessageText)
whenever they change — checked after every threaded post.

Mechanics — a ContextVar "project scope", set by the project entry points
(notify.send, chat.actions.deliver_card / present_here / click, guide pushes,
progress flushes + merge notices, greenfield, ops_pr) or derived from a
Projects chat session (kickoff / review), and read by the lowest senders:

  * Slack — v2/approver_delivery._slack (every chat.postMessage of the card /
    notice paths) and shared._slack_send (session chats): thread_ts = root.
    The root is created on the FIRST message after deploy (existing projects
    included; history is never re-posted). Never reply_broadcast.
  * Telegram — chat/telegram/sender.send_html: reply_parameters = the root
    (private chats have no topics; every bot message notifies anyway).
  * WhatsApp — no threads: the text is prefixed with "📁 *<name>*" unless its
    first line already names the project (guided cards carry that header).

Inbound — a Slack message typed IN a project thread (thread_ts = a root) binds
the scope for that request (replies stay in the thread) and route_typed()
lets a typed reply answer the ONE open question card of THAT project on
screen (the same checks + handler as "✏️ Answer" → typed text; the gate
invariant d248e8fd / 2572ef4d keeps one card on screen; never a guess when
several are open). A kickoff / review chat and a spec waiting for approval
still own plain replies.

Notifications (Slack help "Use threads to organize discussions" → Manage
thread notifications): "By default, you'll be notified of new replies to all
threads in one-to-one DMs. In channels or DMs with multiple people, you'll be
notified of new replies if you started the thread, replied to it, or were
mentioned." The owner's chat with Squad is a one-to-one DM → every thread
reply notifies them; no extra message. In a channel the bot starts the root,
so the owner does not follow it until they write in it: for a message that
NEEDS the owner (decision / question cards, blocking failures) and while the
owner has not written in the thread (owner_replied_at), one short top-level
ping «⏳ مشروع X بحاجة جوابك» with a link to the message is posted — at most
one per 30 min per project and chat; the previous ping is deleted, and the
ping is removed once nothing waits. SQ_PROJECT_THREADS_PING = auto (default:
channels only) | always (DMs too — if a person's DM notifications prove
otherwise) | off. Messages are never reply_broadcast.

2026-11-01 (Alex: "no Slack update since 15:45" — 7 updates had gone into a
thread whose root was from 10-31 08:57): in practice a one-to-one DM does NOT
surface thread replies (they sit in Threads, the DM shows nothing new), so a
thread-only update is an invisible update. Now:
  * ATTENTION events — PR ready for review, question / decision cards, step
    blocked / stalled / failed, CI done, goal done, project done (needs_owner
    scopes + the attention() context: progress PR cards, goal-completing
    merges, step_watch notices) — also get ONE short top-level pointer
    «📁 *<project>*: <one line> → شوف الثريد» linking to the message. At most
    one pointer per POINTER_EVERY_S (10 min) per project and chat; events inside
    the window are COLLAPSED into that pointer (edited in place: a bullet list).
    Pointers are never deleted (they are the visible history).
  * SQ_PROJECT_THREADS_PING: auto now pings in 1:1 DMs too (= always for
    attention events); the owner having written in the thread no longer
    suppresses it; off = thread only (as before).
  * The thread root is older than REROOT_AFTER_S (12 h) when an attention event
    comes → a FRESH root (status + a link to the previous thread) is posted
    at the bottom of the chat and the project re-roots there, so updates are
    never buried under a day-old message.
  * Routine progress (started, merged mid-goal, restarts) stays thread-only.
  * Telegram: a reply_parameters reply is a NEW message at the bottom of the
    chat and notifies — already visible; WhatsApp has no threads (every message
    is top level). No change needed there.

2026-11-03 (Alex, Acme channel «فوضى!!!» — 7 top-level pointer lines in ~10 h:
a digest, «قبل الهدف 6», a question, two «PR كمسودة», «ناطرين جوابك», «غيّرت الخطة»):
project-ping-live on (default) → ONE LIVE pointer per project per chat:
  * the pointer is STATE, not an event log: what waits on the owner right now
    («📁 *X*: ❓ سؤال واحد بانتظارك · 🔀 PR جاهز للمراجعة → شوف الثريد»), recomputed
    after every project post (open decision cards from decision_log, ready PRs
    still open, a stuck step, a finished goal); nothing waiting → the same
    message turns into «✅ ما في شي بانتظارك — الشغل ماشي» (never a new post).
  * only OWNER-ACTIONABLE events may create / bump it (pointer_role): an open
    question / decision / plan-diff card, a PR READY for review, a failed /
    blocked step, goal / project done. Draft PRs («build not tested»),
    check-ins («قبل الهدف N»), «paused waiting your answer», CI failed,
    replan-applied notices → thread only + an in-place update of an existing
    pointer. The question count comes from the open cards, so a card and its
    «paused waiting» line are ONE mention.
  * bump = chat.update in place; only when newer top-level messages pushed it
    away (conversations.history after its ts) a fresh one is posted and the
    previous one (ours: project_threads.ping_ts) is chat.delete'd — never two
    pointer lines of one project in a chat. Same rule in 1:1 DMs.
  * project-ping-cleanup on (default OFF — the owner decides): once per
    project+chat per process, delete the older pointer messages of the project
    (our sq_project_pointer metadata) and keep only the live one.
  Storage: code-only (Slack message metadata + ping_ts) → the previous image
  redeploys as is. project-ping-live off → the 2026-11-01 behavior.

2026-11-03 (Alex, 06:55 «كل تحديثات المشروع جوّا الثريد»): project-thread-only on
(default) → THREAD ONLY, in channels AND 1:1 DMs: no top-level pointer (live or
collapsed), no digest line, and a buried (> 12 h) root is NOT re-rooted — every
project message keeps replying in the existing project thread; only the root's
status line is edited in place. The project's very first root (created when the
project starts / first speaks in a chat) is unchanged. The live-pointer code
stays (unreachable while on); project-thread-only off → the live-pointer
behavior above, project-ping-cleanup stays OFF.

Store: project_threads (alembic 106). on | off
(feature_flags tenant > global, then env; default on). Any failure → the
message goes out exactly as before (top level) — a thread is never worth a
lost message.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

PING_FLAG = "SQ_PROJECT_THREADS_PING"
PING_EVERY_S = 1800        # legacy name (kept for callers); pointers use POINTER_EVERY_S
POINTER_EVERY_S = 600      # ≤ 1 top-level pointer / 10 min / project+chat (collapsed)
REROOT_AFTER_S = 12 * 3600  # a root older than this is buried → re-root on attention
POINTER_MAX_LINES = 6
FIRST_POST_GUARD_S = 30    # cross-process guard for the very first live pointer
FAIL_TTL_S = 6 * 3600      # a stuck-step mention stays this long (unless a card covers it)
DONE_TTL_S = 12 * 3600     # «goal done» stays on the pointer this long
_OFF = ("off", "false", "0", "no", "disabled")
_SESSION_STATES = ("project_kickoff", "project_review")
# notify / push kinds that wait for the owner (besides every decision card)
NEEDS_OWNER_KINDS = frozenset({
    "question", "architecture", "choice", "charter", "plan_approval", "plan_failed",
    "milestone_checkin", "milestone_done", "escalation", "escalation_notice",
    "decision_stale", "decision_change", "correction_confirm", "approval_request",
    "budget_blocked", "greenfield_expired", "greenfield_empty_repo", "inventory_ready",
    "attach_suggestion", "spec_no_pr", "spec_retry", "spec_fix", "spec_hold", "spec_run",
    # 2026-11-01 milestones the owner must SEE (top-level pointer)
    "project_done", "goal_done", "pr_ready", "step_stalled", "step_blocked",
})
# 2026-11-03 — what may CREATE / BUMP the live pointer (owner-actionable) …
POINTER_POST_KINDS = frozenset({
    "question", "qchoice", "choice", "consult", "arch", "architecture", "reuse", "replan",
    "plan", "plan_approval", "plan_failed", "charter", "decision_change", "correction_confirm",
    "approval_request", "budget_blocked", "escalation", "spec_fix", "spec_hold", "spec_run",
    "spec_retry", "spec_no_pr", "inventory_ready", "attach_suggestion", "milestone_done",
    "greenfield_expired", "greenfield_empty_repo",
    "pr_ready", "step_failed", "step_blocked", "step_stalled", "goal_done", "project_done",
})
# … and what only UPDATES an existing pointer (thread-only otherwise)
POINTER_UPDATE_KINDS = frozenset({
    "pr_draft", "checkin", "milestone_checkin", "paused_waiting", "prs_waiting", "ci_failed",
    "replan_applied", "replanned", "decision_stale", "stale_decision", "escalation_notice",
    "spec_cleared", "progress", "inform", "digest",
})
_DRAFT_RX = re.compile(r"كمسودة|as a draft|build not (verified|tested)|البناء ما تجرّب|لم يُتحقَّق من البناء|لم يتحقق من البناء", re.I)
_CHECKIN_RX = re.compile(r"قبل الهدف|before (the next )?goal|before milestone", re.I)
_PAUSED_RX = re.compile(r"ناطرين جوابك|ناطرين الدمج|waiting for your answer|waiting for merges",
                        re.I)
_REPLANNED_RX = re.compile(r"الخطة اتعدّلت|طبّقت الخطة|plan (was )?updated|re-?plan applied", re.I)


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    initiative_id: str
    user: Optional[dict] = field(default=None, compare=False, hash=False)
    needs_owner: bool = False
    inbound: bool = False     # the person typed in this project's thread
    kind: str = field(default="", compare=False, hash=False)   # 2026-11-03: message kind


_scope: ContextVar[Optional[Scope]] = ContextVar("sq_project_thread_scope", default=None)
_raw: ContextVar[bool] = ContextVar("sq_project_thread_raw", default=False)
# None = routine; a str = attention ('' → the pointer line is derived from the text)
_attn: ContextVar[Optional[str]] = ContextVar("sq_project_thread_attention", default=None)
# 2026-11-03: the attention event's kind (pointer_role) + its reference (a PR url)
_attn_kind: ContextVar[str] = ContextVar("sq_project_thread_attention_kind", default="")
_attn_ref: ContextVar[str] = ContextVar("sq_project_thread_attention_ref", default="")
_live: dict = {}       # row id → {"ts", "state", "text"} (live pointer; Slack metadata = truth)
_cleaned: set = set()  # row ids whose older pointers were cleaned
_pointers: dict = {}   # row id → {"ts", "lines", "link"} (this process; Slack metadata = truth)
_BG: set = set()
_locks: dict = {}


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def enabled(tenant_id: str) -> bool:
    """feature_flags (tenant > global) → env → on."""
    if not tenant_id:
        return False
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down → env
        log.debug("project_threads_flag_read_failed", error=str(e)[:160])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in _OFF


def ping_mode() -> str:
    """SQ_PROJECT_THREADS_PING: auto | always (same since 2026-11-01: DMs too) | off."""
    v = (os.getenv(PING_FLAG, "auto") or "auto").strip().lower()
    return v if v in ("auto", "always", "off") else "auto"


def live_on() -> bool:
    """project-ping-live (env, default on): one live STATE pointer per project+chat."""
    return True


def top_level_allowed(*, first_root: bool = False) -> bool:
    """PURE-ish. May a project post a TOP-LEVEL message now? Only the project's
    first root while thread-only is on."""
    return first_root or False


def cleanup_on() -> bool:
    """project-ping-cleanup (env, default OFF): delete the project's older pointers."""
    return "off" not in _OFF + ("",)


def ping_why_not(channel: str, row: dict) -> str:
    """PURE-ish. '' = a top-level pointer for an attention event; else why not.
    2026-11-01: a 1:1 DM does not surface thread replies (Alex saw nothing for
    1.5 h) → 'auto' behaves like 'always' in DMs, and having written in the
    thread does not make a reply visible either."""
    if ping_mode() == "off":
        return "off"
    return ""


@contextlib.contextmanager
def attention(line: str = "", kind: str = "", ref: str = ""):
    """Messages sent inside are ATTENTION events (top-level pointer, re-root
    of a stale thread). line = the pointer's one line (default: derived from
    the message); kind = what happened (pointer_role: may it create / bump the
    live pointer); ref = e.g. the PR url. Routine progress stays outside."""
    tok = _attn.set(str(line or ""))
    tk = _attn_kind.set(str(kind or ""))
    tr = _attn_ref.set(str(ref or ""))
    try:
        yield
    finally:
        _attn_ref.reset(tr)
        _attn_kind.reset(tk)
        _attn.reset(tok)


def is_attention(sc: Optional["Scope"] = None) -> bool:
    sc = sc or _scope.get()
    if sc is not None and sc.inbound:
        return False          # the person is in the thread right now
    return _attn.get() is not None or (sc is not None and sc.needs_owner)


def needs_owner_kind(kind: str) -> bool:
    k = (kind or "").lower()
    return (k in NEEDS_OWNER_KINDS or "fail" in k or "error" in k or "blocked" in k
            or "stall" in k or k.endswith("_done"))


# ── scope ────────────────────────────────────────────────────────────────

def current() -> Optional[Scope]:
    return _scope.get()


def _iid_of(v: Any) -> str:
    if isinstance(v, dict):
        return str(v.get("id") or "")
    return str(v or "")


def enter(tenant_id: str, initiative: Any, *, user: Optional[dict] = None,
          needs_owner: bool = False, inbound: bool = False, kind: str = ""):
    """Set the scope; returns the reset token (None when nothing was set)."""
    iid = _iid_of(initiative)
    if not tenant_id or not iid:
        return None
    prev = _scope.get()
    if prev and prev.initiative_id == iid and prev.tenant_id == tenant_id:
        # same project: keep the inbound marker, OR the owner need
        needs_owner = needs_owner or (prev.needs_owner and not inbound)
        inbound = inbound or prev.inbound
        user = user or prev.user
        kind = kind or prev.kind
    return _scope.set(Scope(tenant_id, iid, user, bool(needs_owner), bool(inbound),
                            str(kind or "")))


def leave(token) -> None:
    if token is not None:
        try:
            _scope.reset(token)
        except ValueError as e:   # a token from another context — keep going
            log.debug("project_threads_reset_failed", error=str(e)[:120])


def scoped(*, iid_arg: str = "initiative_id", user_arg: str = "user",
           needs_owner: Any = False) -> Callable:
    """Decorator for an async project entry point: the scope is set for the
    call (tenant_id / <iid_arg> / <user_arg> read from its arguments).
    needs_owner: bool or callable(bound_arguments) -> bool. Never raises."""
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrap(*a, **kw):
            tok = None
            try:
                b = sig.bind_partial(*a, **kw).arguments
                need = needs_owner(b) if callable(needs_owner) else bool(needs_owner)
                u = b.get(user_arg)
                k = b.get("kind")
                tok = enter(str(b.get("tenant_id") or ""), b.get(iid_arg),
                            user=u if isinstance(u, dict) else None, needs_owner=need,
                            kind=k if isinstance(k, str) else "")
            except Exception as e:  # the call itself still runs, unthreaded
                log.debug("project_threads_scope_failed", fn=fn.__name__, error=str(e)[:160])
            try:
                return await fn(*a, **kw)
            finally:
                leave(tok)
        return wrap
    return deco


def scope_of_session(session: Optional[dict]) -> Optional[Scope]:
    """A Projects chat (kickoff / review session) → its project's scope."""
    if not isinstance(session, dict) or (session.get("state") or "") not in _SESSION_STATES:
        return None
    data = session.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as e:
            log.debug("project_threads_session_data_bad", error=str(e)[:80])
            data = {}
    iid = (data or {}).get("initiative_id") if isinstance(data, dict) else ""
    tid = session.get("tenant_id") or ""
    return Scope(tid, iid) if tid and iid else None


def _effective(session: Optional[dict] = None) -> Optional[Scope]:
    if _raw.get():
        return None
    sc = _scope.get() or scope_of_session(session)
    if not sc or not enabled(sc.tenant_id):
        return None
    return sc


# ── store (sync; project_threads, alembic 106) ──────────────────────────

def get_row(tenant_id: str, iid: str, channel: str, chat_id: str) -> Optional[dict]:
    return _db().fetch_one(
        "SELECT * FROM project_threads WHERE tenant_id = %s AND initiative_id = %s "
        "AND channel = %s AND chat_id = %s", (tenant_id, iid, channel, str(chat_id)))


def find_by_root(tenant_id: str, channel: str, chat_id: str, root: str) -> Optional[dict]:
    """tenant_id '' = any (Socket Mode posts /message without a tenant; a Slack
    channel id + message ts identify one thread in one workspace)."""
    if not tenant_id:
        return _db().fetch_one(
            "SELECT * FROM project_threads WHERE channel = %s AND chat_id = %s AND root_ts = %s",
            (channel, str(chat_id), str(root)))
    return _db().fetch_one(
        "SELECT * FROM project_threads WHERE channel = %s AND chat_id = %s AND root_ts = %s "
        "AND tenant_id = %s", (channel, str(chat_id), str(root), tenant_id))


def insert_row(*, tenant_id: str, iid: str, channel: str, chat_id: str, root_ts: str,
               status_text: str, lang: str) -> Optional[dict]:
    """The row in effect: ours, or the one another process created first."""
    row = _db().fetch_one(
        "INSERT INTO project_threads (tenant_id, initiative_id, channel, chat_id, root_ts, "
        "status_text, lang) VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, initiative_id, channel, chat_id) DO NOTHING RETURNING *",
        (tenant_id, iid, channel, str(chat_id), str(root_ts), status_text, lang))
    return row or get_row(tenant_id, iid, channel, chat_id)


def update_row(row_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = %s" for k in fields)
    _db().execute(f"UPDATE project_threads SET {cols}, updated_at = now() WHERE id = %s",
                  (*fields.values(), int(row_id)))


def forget(row_id: int) -> None:
    """The root is gone (deleted in Slack) — the next message makes a new one."""
    _db().execute("DELETE FROM project_threads WHERE id = %s", (int(row_id),))


def mark_owner_replied(row_id: int) -> None:
    _db().execute("UPDATE project_threads SET owner_replied_at = now(), updated_at = now() "
                  "WHERE id = %s AND owner_replied_at IS NULL", (int(row_id),))


def reroot_row(row_id: int, old_root: str, new_root: str, status_text: str) -> Optional[dict]:
    """Compare-and-set the root (another process may have re-rooted first)."""
    return _db().fetch_one(
        "UPDATE project_threads SET root_ts = %s, status_text = %s, ping_ts = NULL, "
        "ping_at = NULL, updated_at = now() WHERE id = %s AND root_ts = %s RETURNING *",
        (str(new_root), status_text, int(row_id), str(old_root)))


def claim_ping(row_id: int, every_s: int = POINTER_EVERY_S) -> Optional[dict]:
    """Atomic rate limit across processes: the row (with the PREVIOUS ping_ts)
    when a ping may go out now, else None."""
    return _db().fetch_one(
        "UPDATE project_threads SET ping_at = now(), updated_at = now() WHERE id = %s "
        "AND (ping_at IS NULL OR ping_at < now() - make_interval(secs => %s)) RETURNING *",
        (int(row_id), int(every_s)))


def open_count(tenant_id: str, iid: str) -> int:
    row = _db().fetch_one(
        "SELECT count(*) AS n FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND status = 'proposed' AND " + __import__("initiatives.self_close", fromlist=["_"]).open_sql(),
        (tenant_id, iid)) or {}
    return int(row.get("n") or 0)


# ── the root's text ──────────────────────────────────────────────────────

def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


_DONE = ("merged", "skipped")
_RUNNING = ("dispatched", "executing", "pr_open")


def position(ms: list) -> Optional[dict]:
    """PURE. {goal, goals, step, steps, title, state} of the current step, None
    without a plan. The current goal = the first one with unfinished steps."""
    if not ms:
        return None
    goals = len(ms)
    for gi, m in enumerate(ms, start=1):
        specs = m.get("specs") or []
        if specs and all((s.get("status") or "") in _DONE for s in specs):
            continue
        if not specs and (m.get("status") or "") == "done":
            continue
        cur = next((s for s in specs if (s.get("status") or "") in _RUNNING), None) \
            or next((s for s in specs if (s.get("status") or "") not in _DONE), None)
        si = specs.index(cur) + 1 if cur else 0
        return {"goal": gi, "goals": goals, "step": si, "steps": len(specs),
                "title": ((cur or {}).get("title") or m.get("title") or "")[:80],
                "state": (cur or {}).get("status") or ""}
    return {"goal": goals, "goals": goals, "step": 0, "steps": 0, "title": "", "state": "done"}


def position_line(pos: Optional[dict], lang: str) -> str:
    if not pos:
        return ""
    if pos["state"] == "done":
        return _t(f"🎯 All {pos['goals']} goals built", f"🎯 كل الأهداف ({pos['goals']}) انبنت", lang)
    icon = {"executing": "⚙️", "dispatched": "⚙️", "pr_open": "🔀"}.get(pos["state"], "🎯")
    g = _t(f"Goal {pos['goal']} of {pos['goals']}", f"الهدف {pos['goal']} من {pos['goals']}",
           lang)
    s = _t(f" · Step {pos['step']} of {pos['steps']}", f" · الخطوة {pos['step']} من {pos['steps']}",
           lang) if pos["step"] else ""
    title = f" — {pos['title']}" if pos["title"] else ""
    return f"{icon} {g}{s}{title}"


def root_text(tenant_id: str, ini: dict, lang: str) -> str:
    """SYNC (DB). The root message: name, tracker, current goal/step, open count."""
    name = ini.get("name") or ""
    lines = [_t(f"📁 *Project {name}*", f"📁 *مشروع {name}*", lang)]
    try:
        from initiatives import guide  # noqa: PLC0415
        tr = guide.tracker_for(tenant_id, ini, lang)
        if tr:
            lines.append(tr)
    except Exception as e:
        log.debug("project_threads_tracker_failed", error=str(e)[:160])
    try:
        from initiatives import plan_store  # noqa: PLC0415
        pl = position_line(position(plan_store.tree(tenant_id, ini["id"])), lang)
        if pl:
            lines.append(pl)
    except Exception as e:
        log.debug("project_threads_position_failed", error=str(e)[:160])
    try:
        n = open_count(tenant_id, ini["id"])
        lines.append(_t(f"❓ Waiting for you: {n}", f"❓ ناطرك: {n}", lang) if n else
                     _t("✅ Nothing waits for you", "✅ ما في شي ناطرك", lang))
    except Exception as e:
        log.debug("project_threads_open_count_failed", error=str(e)[:160])
    lines.append(_t("🧵 Every message of this project is in this thread",
                    "🧵 كل رسائل المشروع بهالسلسلة", lang))
    return "\n".join(lines)


def _lang(sc: Scope, ini: dict) -> str:
    try:
        from initiatives import lang as ilang  # noqa: PLC0415
        return ilang.resolve(sc.tenant_id, sc.user, ini)
    except Exception as e:  # noqa: BLE001
        log.debug("project_threads_lang_failed", error=str(e)[:120])
        return "en"


def _lock(key: tuple) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    k = (id(loop),) + key
    if len(_locks) > 2000:
        _locks.clear()
    lk = _locks.get(k)
    if lk is None:
        lk = _locks[k] = asyncio.Lock()
    return lk


def _bg(coro, what: str) -> None:
    async def _run():
        try:
            await coro
        except Exception as e:  # never break the sender
            log.warning("project_threads_bg_failed", what=what, error=str(e)[:300])
    try:
        t = asyncio.get_running_loop().create_task(_run())
    except RuntimeError as e:
        log.debug("project_threads_bg_no_loop", what=what, error=str(e)[:120])
        coro.close()
        return
    _BG.add(t)
    t.add_done_callback(_BG.discard)


# ── Slack ────────────────────────────────────────────────────────────────

@dataclass
class Posted:
    scope: Scope
    row: dict
    channel: str
    token: str
    attention: bool = False
    text: str = ""
    kind: str = ""      # 2026-11-03: attention kind (attention(kind=) > the scope's kind)
    ref: str = ""


_GONE = ("thread_not_found", "message_not_found", "invalid_thread_ts")


# ── attention: stale root → re-root; top-level pointer (2026-11-01) ───────

def root_stale(row: dict, now: Optional[float] = None) -> bool:
    """PURE. A Slack root (ts = epoch seconds) older than REROOT_AFTER_S."""
    try:
        return (now or time.time()) - float(str(row.get("root_ts") or "0")) > REROOT_AFTER_S
    except ValueError as e:
        log.debug("project_threads_root_ts_bad", error=str(e)[:120])
        return False


def reroot_text(root: str, old_link: str, lang: str) -> str:
    if not old_link:
        return root
    return root + "\n" + _t(f"↩️ Earlier messages: <{old_link}|previous thread>",
                            f"↩️ الرسائل الأقدم: <{old_link}|الثريد السابق>", lang)


_LINK = re.compile(r"<(https?://[^|>]+)\|([^>]+)>")
_URL = re.compile(r"<(https?://[^>]+)>")


def one_line(text: str, name: str = "", limit: int = 140) -> str:
    """PURE. The first meaningful line of a project message, without the
    «📁 <project>» header, Slack link markup or emoji-shortcode clutter."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) > 1 and "📁" in lines[0]:
        lines = lines[1:]
    s = lines[0] if lines else ""
    s = s.replace("📁", "").strip()
    if name:
        s = s.replace(f"*{name}*", "").replace(name, "").strip()
    s = s.lstrip(" -—:·").strip()
    s = _LINK.sub(r"\2", s)
    s = _URL.sub(r"\1", s)
    s = re.sub(r"\s*—?\s*https?://\S+", "", s).strip()
    s = s.replace("*", "")
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def pointer_text(name: str, lines: list, link: str, lang: str) -> str:
    """PURE. «📁 *X*: <line> → شوف الثريد» / a bullet list when collapsed."""
    see = _t("see the thread", "شوف الثريد", lang)
    go = f"<{link}|{see}>" if link else see
    lines = [ln for ln in lines if ln][-POINTER_MAX_LINES:]
    if len(lines) <= 1:
        return f"📁 *{name}*: {(lines or [''])[0]} → {go}"
    head = _t(f"📁 *{name}* — {len(lines)} updates in the thread:",
              f"📁 *{name}* — {len(lines)} تحديثات بالثريد:", lang)
    return head + "\n" + "\n".join(f"• {ln}" for ln in lines) + f"\n→ {go}"


def _pointer_meta(lines: list) -> dict:
    return {"event_type": "sq_project_pointer", "event_payload": {"lines": lines[-12:]}}


# ── the LIVE state pointer ────────────

def pointer_role(kind: str, text: str, attention: bool) -> str:
    """PURE. 'post' = an owner-actionable event (may create / bump the live
    pointer); 'update' = only refresh an existing pointer, never a new post."""
    if not attention:
        return "update"
    k = (kind or "").strip().lower()
    if k in POINTER_UPDATE_KINDS:
        return "update"
    if k in POINTER_POST_KINDS:
        return "post"
    t = text or ""
    if _DRAFT_RX.search(t) or _CHECKIN_RX.search(t) or _PAUSED_RX.search(t) \
            or _REPLANNED_RX.search(t):
        return "update"
    return "post"


def apply_event(state: dict, kind: str, ref: str, text: str, now: float) -> dict:
    """PURE. The pointer state after one attention event."""
    st = dict(state or {})
    prs = [str(u) for u in st.get("prs") or [] if u]
    k = (kind or "").strip().lower()
    role = pointer_role(k, text, True)
    if k == "pr_ready":
        if ref and ref not in prs:
            prs.append(ref)
        elif not ref:
            st["note"], st["note_at"] = one_line(text), int(now)
    elif k in ("ci_failed", "pr_draft") and ref in prs:
        prs.remove(ref)                       # not ready (any more)
    elif k == "project_done":
        st["done_kind"], st["done_at"] = "project", int(now)
    elif k == "goal_done":
        st["done_kind"], st["done_at"] = "goal", int(now)
    elif role == "post" and (k in ("step_failed", "step_blocked", "step_stalled")
                             or any(w in k for w in ("fail", "blocked", "stall", "error"))):
        st["fail_at"] = int(now)
    elif role == "post" and k not in POINTER_POST_KINDS:
        st["note"], st["note_at"] = one_line(text), int(now)   # e.g. an ops PR card
    st["prs"] = prs[-20:]
    return st


def state_items(state: dict, open_n: int, now: float, lang: str) -> list:
    """PURE. What waits on the owner right now (one mention per thing; the
    question count comes from the open cards, so a card + its «paused waiting»
    line are one)."""
    st = state or {}
    out = []
    n = int(open_n or 0)
    if n == 1:
        out.append(_t("❓ 1 question waiting for you", "❓ سؤال واحد بانتظارك", lang))
    elif n > 1:
        out.append(_t(f"❓ {n} questions waiting for you", f"❓ {n} أسئلة بانتظارك", lang))
    p = len([u for u in st.get("prs") or [] if u])
    if p == 1:
        out.append(_t("🔀 PR ready for review", "🔀 PR جاهز للمراجعة", lang))
    elif p > 1:
        out.append(_t(f"🔀 {p} PRs ready for review", f"🔀 {p} PRs جاهزين للمراجعة", lang))
    if n == 0 and now - float(st.get("fail_at") or 0) < FAIL_TTL_S:
        out.append(_t("⚠️ a step is stuck — it needs you", "⚠️ في خطوة واقفة — بدها إياك", lang))
    if now - float(st.get("done_at") or 0) < DONE_TTL_S:
        out.append(_t("🎉 the project is done", "🎉 المشروع خلص", lang)
                   if st.get("done_kind") == "project"
                   else _t("🎉 a goal is done", "🎉 خلص هدف", lang))
    if not out and st.get("note") and now - float(st.get("note_at") or 0) < FAIL_TTL_S:
        out.append(str(st["note"]))
    return out


def quiet_line(lang: str) -> str:
    return _t("✅ nothing waiting for you — work is going on",
              "✅ ما في شي بانتظارك — الشغل ماشي", lang)


def live_text(name: str, items: list, link: str, lang: str) -> str:
    """PURE. «📁 *X*: ❓ سؤال واحد بانتظارك · 🔀 PR جاهز للمراجعة → شوف الثريد»."""
    see = _t("see the thread", "شوف الثريد", lang)
    go = f"<{link}|{see}>" if link else see
    body = " · ".join(i for i in items if i) or quiet_line(lang)
    return f"📁 *{name}*: {body} → {go}"


def _live_meta(iid: str, state: dict, line: str) -> dict:
    st = state or {}
    pl = {"v": 2, "iid": str(iid), "lines": [line], "prs": [str(u) for u in st.get("prs") or []],
          "link": str(st.get("link") or "")}
    for k in ("fail_at", "done_at", "note_at"):
        if st.get(k):
            pl[k] = int(st[k])
    for k in ("done_kind", "note"):
        if st.get(k):
            pl[k] = str(st[k])
    return {"event_type": "sq_project_pointer", "event_payload": pl}


def ready_prs_still_open(tenant_id: str, iid: str, urls: list) -> Optional[list]:
    """The ready PRs that are still open (product records: the steps' PRs minus
    merged / closed). None when unknown (the list is kept as is)."""
    if not urls:
        return []
    from initiatives import merge_batch_card as mbc  # noqa: PLC0415
    from initiatives import plan_store  # noqa: PLC0415
    eids = [e["id"] for e in plan_store.epics_of(tenant_id, iid)]
    if not eids:
        return None
    ms = plan_store.tree(tenant_id, iid)
    cand = mbc.open_prs(ms)
    prs = mbc.open_prs(ms, mbc.gone(tenant_id, eids, [p["url"] for p in cand])) if cand else []
    keys = {mbc.pr_key(p["url"]) for p in prs}
    return [u for u in urls if mbc.pr_key(u) in keys]


_UPD_GONE = ("message_not_found", "cant_update_message")


# ── Telegram ─────────────────────────────────────────────────────────────







# ── WhatsApp (no threads) ────────────────────────────────────────────────

async def name_prefix(text: str, session: Optional[dict] = None) -> str:
    """'📁 *<name>*' on top of a project message, unless its first line
    already names the project. Never raises."""
    try:
        sc = _effective(session)
        if not sc or not text:
            return text
        first = text.lstrip().split("\n", 1)[0]
        if "📁" in first:
            return text
        from initiatives import store  # noqa: PLC0415
        name = ((await asyncio.to_thread(store.get, sc.tenant_id, sc.initiative_id)) or {}).get(
            "name") or ""
        if not name or name in first:
            return text
        return f"📁 *{name}*\n{text}"
    except Exception as e:
        log.debug("project_threads_name_prefix_failed", error=str(e)[:160])
        return text


# ── inbound (Slack) ──────────────────────────────────────────────────────

def bind_inbound(tenant_id: str, channel: str, chat_id: str, thread_ts: str,
                 message_id: str = "", *, typed: bool = True) -> str:
    """main /message: a Slack message typed in a project thread → the scope
    for this request (inbound=True). typed=False: the Slack adapter about to
    forward /message's reply for something done in that thread (a typed
    message or a click) — the scope only, no "the person wrote here". Returns
    the initiative id or ''. SYNC."""
    try:
        th = str(thread_ts or "").strip()
        import channels as _channels  # noqa: PLC0415
        if not _channels.capability(channel or "", "threads") or not th or th == str(message_id or "") \
                or not chat_id:
            return ""
        row = find_by_root(tenant_id or "", channel, chat_id, th)
        if not row or not enabled(row["tenant_id"]):
            return ""
        tenant_id = row["tenant_id"]
        _scope.set(Scope(tenant_id, row["initiative_id"], inbound=typed))
        if typed and not row.get("owner_replied_at"):
            mark_owner_replied(row["id"])
        log.info("project_thread_inbound", tenant_id=tenant_id,
                 initiative_id=row["initiative_id"])
        return row["initiative_id"]
    except Exception as e:
        log.warning("project_threads_inbound_failed", error=str(e)[:200])
        return ""


def bind_for_action(tenant_id: str, action: Optional[dict]) -> str:
    """A card click: the action's project becomes the scope for the rest of
    the click (its reply + follow-up cards land in the thread). SYNC."""
    try:
        a = action or {}
        iid = a.get("initiative_id") or ""
        if not iid:
            ui = ((a.get("subject_json") or {}).get("ui") or {})
            iid = ui.get("iid") if isinstance(ui, dict) else ""
        if not tenant_id or not iid:
            return ""
        prev = _scope.get()
        if prev and prev.initiative_id == iid:
            return iid
        _scope.set(Scope(tenant_id, iid))
        return iid
    except Exception as e:
        log.debug("project_threads_click_bind_failed", error=str(e)[:160])
        return ""


async def route_typed(*, tenant_id: str, user: dict, text: str, phone: str, channel: str,
                      chat_id: str) -> Optional[str]:
    """A plain message typed IN a project thread answers that project's ONE
    open question card (same checks + handler as ✏️ Answer → text). None =
    not ours (the message continues as before). Never raises."""
    sc = _scope.get()
    if not sc or not sc.inbound or not text or text.strip().startswith("/"):
        return None
    try:
        from chat import actions, cards, typed  # noqa: PLC0415
        from chat import repo as chat_repo  # noqa: PLC0415
        # 2026-10-31: the project's open inventory-review card takes «اعتمد» / «ok all» /
        # «2 ما نلمسه» first (before the approve-token path and a stale review session)
        step = await _typed_review_step(tenant_id, user, text, phone=phone, channel=channel,
                                        chat_id=chat_id, sc=sc)
        if step is not None:
            return step
        if typed.is_token(text):
            return None     # 'approve' / '1' — typed.route (filtered to this project)
        from v2.orchestration import session_manager  # noqa: PLC0415
        if session_manager.get_active_session(phone, tenant_id) or \
                chat_repo.spec_waiting_for(tenant_id, phone):
            return None     # a kickoff / review chat or a spec owns plain replies
        mine = [a for a in chat_repo.open_for_user(tenant_id, user["id"])
                if a.get("initiative_id") == sc.initiative_id
                and a.get("kind") in cards.A_KINDS
                and cards.option(a.get("options_json") or [], "answer")
                and typed._still_waiting(tenant_id, a)]
        if not mine:
            return None
        lang = ((mine[0].get("subject_json") or {}).get("lang")) or "en"
        if len(mine) > 1:
            log.info("project_thread_typed_ambiguous", tenant_id=tenant_id,
                     initiative_id=sc.initiative_id, n=len(mine))
            return cards.t("Several questions of this project are open — press ✏️ Answer on "
                           "the one you mean, then type.",
                           "في كذا سؤال مفتوح بهالمشروع — اكبس ✏️ جاوب عالسؤال اللي بتقصده "
                           "وبعدين اكتب.", lang)
        a0 = mine[0]
        a, _opt, u, _dec, refusal = await actions._load_checked(tenant_id, a0["id"], "answer",
                                                                 user["id"])
        if refusal is not None:
            return refusal.reply
        res = await actions.decide(tenant_id, a, u, key="answer", text=text.strip(),
                                   channel=channel, chat_id=chat_id, channel_user_id=phone)
        log.info("project_thread_typed_answer", tenant_id=tenant_id,
                 initiative_id=sc.initiative_id, action_id=a0["id"], state=res.state)
        return res.reply or cards.t("✅ Done.", "✅ تم.", lang)
    except Exception as e:
        log.warning("project_threads_route_typed_failed", error=str(e)[:300])
        return None


async def _typed_review_step(tenant_id: str, user: dict, text: str, *, phone: str,
                             channel: str, chat_id: str, sc: Scope) -> Optional[str]:
    """2026-10-31: «اعتمد» / «ok all» / «2 ما نلمسه» typed in the thread of a
    project whose inventory review card (review_step) is open — and no review
    chat session owns plain replies any more — goes to that walk, as if
    typed into it. None = not ours."""
    from chat import repo as chat_repo  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    steps = [a for a in chat_repo.open_for_user(tenant_id, user["id"])
             if a.get("kind") == "review_step"
             and ((a.get("subject_json") or {}).get("ui") or {}).get("iid") == sc.initiative_id]
    if not steps:
        return None
    ini = await asyncio.to_thread(store.get, tenant_id, sc.initiative_id)
    if not ini or ini.get("status") != "inventory_review":
        return None
    from chat import guide_cards, ui  # noqa: PLC0415
    from initiatives import lang as ilang  # noqa: PLC0415
    from initiatives import review  # noqa: PLC0415
    lang = ilang.sticky((steps[0].get("subject_json") or {}).get("lang") or "", text)
    here = ui.Origin(tenant_id, user["id"], channel, ui.session_key(channel, user["id"], phone),
                     chat_id, lang)
    msgs = await review.handle(tenant_id=tenant_id, user=user, ini=ini, text=text, lang=lang)
    log.info("project_thread_typed_review", tenant_id=tenant_id, initiative_id=sc.initiative_id)
    return await guide_cards.show_walk(here, user, ini, msgs)


def will_take(tenant_id: str, user: dict, text: str) -> bool:
    """main's '📥 received' ack is skipped when route_typed will (very likely)
    answer this message: typed in a project thread that has exactly one open
    question card. SYNC. Never raises."""
    sc = _scope.get()
    if not sc or not sc.inbound or not text or text.strip().startswith("/"):
        return False
    try:
        from chat import cards  # noqa: PLC0415
        from chat import repo as chat_repo  # noqa: PLC0415
        mine = [a for a in chat_repo.open_for_user(tenant_id, user["id"])
                if a.get("initiative_id") == sc.initiative_id
                and cards.option(a.get("options_json") or [], "answer")]
        return len(mine) == 1
    except Exception as e:
        log.debug("project_threads_will_take_failed", error=str(e)[:160])
        return False


def prefer_project(acts: list) -> list:
    """typed words ('approve' …) typed in a project thread resolve against
    THAT project's cards first."""
    sc = _scope.get()
    if not sc or not sc.inbound:
        return acts
    mine = [a for a in acts if a.get("initiative_id") == sc.initiative_id]
    return mine or acts


def snapshot() -> dict:
    """Ops / tests: what is bound right now."""
    sc = _scope.get()
    return {"initiative_id": sc.initiative_id, "inbound": sc.inbound,
            "needs_owner": sc.needs_owner} if sc else {}

