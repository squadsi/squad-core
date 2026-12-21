"""v2/owner_minimal.py — the owner's chat gets the result and the merge, nothing else.

Owner, 2026-11-22 05:43 UTC (sso#56 + acmeapp#141): «ليش هالقرف لسا عم يوصل سلاك!!! هي التفاصيل على ال
github pr !!! سلاك ارسل رسالة بيتلقى نتيجة نهائية تم و pr !!! وبعدها اشعار تم الدمج». Every detail (journeys, visual,
hold reasons, plan, how-to-use, merge order, acceptance, step posts, CI waits, migration notes) lives ONLY on the
GitHub pull request. The owner's chat (Slack / WhatsApp / Telegram) gets, per request:

  1. ONE short final message when the request finishes:
       «✅ خلص» (or «⚠️ خلص بس بدّه مراجعة» when a PR is held / a draft)
       one line per PR with its link
       at most one short line when the owner must act («شو لازم تعمل: راجع جدول الرحلات بالـPR»)
  2. later ONE short line per merged PR: «✅ اندمج sso#56» (deduped per PR event, merged_final_state).

Questions to the owner (clarifications, approvals, decision cards with buttons) still go to the chat; a hard
failure the owner must know (the request stopped without a PR) goes as ONE short line. Everything else a request
sends while it runs or after its result (step posts, state notices, acceptance, journey lines, CI waits, the
⏳ progress card, PR-opened pings, recovery notices …) is DIVERTED: appended to one «Squad — updates» comment on
the request's PR (edited in place), or buffered on the spec until the PR exists.

How the sends are caught (one rule for all tenants and channels):
  * shared.wa_send calls gate() before rendering — every caller of the shared sender is covered;
  * the senders that bypass wa_send call divert_session() / legacy_skip() themselves (per-step messages,
    GitHub repo-webhook CI / merge notices, stacked-PR retarget notes);
  * the final card (result_settle) and the no-PR finalize branch send final_message() instead of the long card,
    and post the long card to the PR;
  * merged_final_state sends merged_line() for every merged PR of a request.

(env > feature_flags row (per tenant) > default ON); "off" = the previous behaviour
everywhere. Never raises into a sender: any error → the message goes out as before (fail open).

owner-chat-todos-visible (owner 2026-11-22 09:58 UTC, default ON): the minimal rule only cuts the talk AFTER
the work finishes. DURING the work (plan approved → steps → PR(s) opened) the chat gets everything it got before
03933319 — the «⚙️ الخطوة 1 من 2…» step posts, todo-list updates, PR-opened pings, finished-step notes. The divert
starts when finalize builds the result (mark_finished, right before the result card) or the spec reaches a final
state; a re-execution of the same spec clears the mark. "off" = divert during the work too (03933319 behaviour).
"""
from __future__ import annotations

import contextvars
import hashlib
import os
import re
import time
from contextlib import contextmanager
from typing import Any, Awaitable, Callable, Iterator, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_minimal")

KEY = "owner_minimal"
FINAL, MERGED, QUESTION, FAILURE = "final", "merged", "question", "failure"
_OFF = ("0", "off", "false", "no")
# post-approval spec states: the request runs or has delivered its result
_LIVE = ("approved", "executing", "completed", "completed_unverified", "partial_success", "failed",
         "no_changes_needed", "cancelled")
_STOPPED = ("failed", "cancelled")
# the request has delivered (or is delivering) its result — the minimal rule applies from here on
_DONE = tuple(s for s in _LIVE if s not in ("approved", "executing"))
_MARK = __import__("branding").marker("owner-updates")   # was <!-- squadcode:owner-updates -->
_MAX_ENTRIES, _MAX_ENTRY_CHARS = 25, 3000

_kind: contextvars.ContextVar[str] = contextvars.ContextVar("sq_owner_minimal_kind", default="")
_reply_at: contextvars.ContextVar[float] = contextvars.ContextVar("sq_owner_minimal_reply_at", default=0.0)


def enabled(tenant_id: str = "") -> bool:
    return True


def todos_visible(tenant_id: str = "") -> bool:
    """step / todo progress during the work reaches the chat as before 03933319."""
    return True


def finished(spec: Optional[dict]) -> bool:
    """PURE. The work is done: the spec is in a final state, or finalize has started building the result."""
    st = str((spec or {}).get("state") or "").lower()
    if st in _DONE:
        return True
    try:
        return bool((_an(spec).get(KEY) or {}).get("finished_at"))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_minimal.finished_read_failed", error=type(e).__name__)
        return False


def during_work(spec: Optional[dict], tenant_id: str = "") -> bool:
    """True = the request is still working and its progress belongs in the chat (not diverted)."""
    return todos_visible(tenant_id) and not finished(spec)


def mark_finished(spec_id: str, *, get_spec: Optional[Callable] = None,
                  update_spec: Optional[Callable] = None) -> None:
    """finalize, right before the result card: from now on only the short final reaches the chat. Never raises."""
    try:
        if not spec_id:
            return
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        st = dict(_an(get_spec(spec_id)).get(KEY) or {})
        st["finished_at"] = time.time()
        update_spec(spec_id, analysis={KEY: st})
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.mark_finished_failed", error=type(e).__name__)


def clear_finished(spec_id: str, *, get_spec: Optional[Callable] = None,
                   update_spec: Optional[Callable] = None) -> None:
    """The same spec executes again: its step posts reach the chat again. Never raises."""
    try:
        if not spec_id:
            return
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        st = dict(_an(get_spec(spec_id)).get(KEY) or {})
        if not st.get("finished_at"):
            return
        st.pop("finished_at", None)
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        update_spec(spec_id, analysis={KEY: st})
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.clear_finished_failed", error=type(e).__name__)


def reply_window_s() -> float:
    try:
        return max(0.0, float(os.getenv("SQ_OWNER_CHAT_MINIMAL_REPLY_S", "180") or 180))
    except ValueError as e:
        _log.debug("owner_minimal.reply_window_unreadable", error=type(e).__name__)
        return 180.0


# ── context: what kind of send this is ─────────────────────────────────────
@contextmanager
def allow(kind: str) -> Iterator[None]:
    """Mark every send inside as an allowed owner message (final / merged / question / failure)."""
    tok = _kind.set(kind)
    try:
        yield
    finally:
        _kind.reset(tok)


async def send_as(kind: str, send: Callable[..., Awaitable[Any]], *args: Any, **kw: Any) -> Any:
    with allow(kind):
        return await send(*args, **kw)


def mark_inbound() -> None:
    """main /message: the owner just wrote — replies in this context are conversation, not request noise."""
    _reply_at.set(time.monotonic())


def _replying() -> bool:
    t = _reply_at.get()
    if not t or time.monotonic() - t > reply_window_s():
        return False
    from v2 import request_anchor as _ra  # noqa: PLC0415
    return not _ra.current_session_id()     # a background job bound to a request is never "a reply"


# ── PURE classification ───────────────────────────────────────────────────
_Q_END = re.compile(r"[?؟]\s*[*_~`)»\"'”]*\s*$")
_ASK = re.compile(r"\b(?:reply with|answer with|tap (?:a|one|the)|choose one|pick one)\b"
                  r"|ردّ ب|رد ب|جاوب|اختار واحد|اختر واحد|اضغط", re.I)


def is_question(text: str) -> bool:
    """A message that asks the owner something: a question mark at the end of one of its last lines or of its
    title, an explicit «reply with / choose» ask, or approve / revise / cancel action lines (→ buttons)."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    if any(_Q_END.search(ln) for ln in lines[-4:]) or _Q_END.search(lines[0]):
        return True
    if _ASK.search("\n".join(lines[-4:])):
        return True
    try:
        from v2 import action_buttons as sf  # noqa: PLC0415
        t = str(text)
        return bool(sf._INLINE_APPROVAL_RE.search(t) or sf._INLINE_REJECT_FIRST_RE.search(t)
                    or sf._extract_multiline_actions(t))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_minimal.action_parse_failed", error=type(e).__name__)
        return False


_FAIL_HEAD = re.compile(r"^\s*[*_]*\s*(?:❌|🛑|⛔)")


def is_failure(text: str) -> bool:
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    return bool(lines) and bool(_FAIL_HEAD.search(lines[0]))


def one_line(text: str, limit: int = 160) -> str:
    """PURE. The first non-empty line, markdown stars trimmed, clipped."""
    for ln in str(text or "").splitlines():
        s = ln.strip().strip("*_").strip()
        if s:
            return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"
    return ""


_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def pr_ref(url: str) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else str(url or "")


def _repo_short(url: str) -> str:
    m = _PR_RE.search(str(url or ""))
    return m.group(1).split("/")[-1].lower() if m else ""


def norm(url: str) -> str:
    return str(url or "").strip().rstrip("/").lower()


# ── PURE: the owner messages (fixed per-dialect templates; other languages → English, rendered once by the
#    outbound language layer) ────────────────────────────────────────────────
_T = {
    "en": {"done": "✅ Done", "review": "⚠️ Done — needs your review", "merged": "✅ Merged {ref}",
           "act": "What you need to do: {what}",
           "journey_failed": "check the journey table on the PR",
           "ci_red": "check the failing CI check on the PR",
           "needs_migration": "add the missing database migration — details on the PR",
           "contract_mismatch": "check the broken calls listed on the PR",
           "build": "build and test it before merging — details on the PR",
           "other": "read on the PR why it is still a draft",
           "alert": "⚠️ There is a warning about this merge — details on the PR"},
    "levantine": {"done": "✅ خلص", "review": "⚠️ خلص بس بدّه مراجعة", "merged": "✅ اندمج {ref}",
                  "act": "شو لازم تعمل: {what}",
                  "journey_failed": "راجع جدول الرحلات بالـPR",
                  "ci_red": "شوف فحص الـCI اللي فشل بالـPR",
                  "needs_migration": "زيد ملف تغيير قاعدة البيانات — التفاصيل بالـPR",
                  "contract_mismatch": "راجع الطلبات المكسورة المذكورة بالـPR",
                  "build": "جرّب البناء قبل الدمج — التفاصيل بالـPR",
                  "other": "اقرا بالـPR ليش لسا مسودة",
                  "alert": "⚠️ في تنبيه على هالدمج — التفاصيل بالـPR"},
    "msa": {"done": "✅ اكتمل", "review": "⚠️ اكتمل لكنه يحتاج مراجعة", "merged": "✅ تم دمج {ref}",
            "act": "المطلوب منك: {what}",
            "journey_failed": "راجع جدول الرحلات في طلب الدمج",
            "ci_red": "راجع فحص CI الفاشل في طلب الدمج",
            "needs_migration": "أضف ملف تغيير قاعدة البيانات — التفاصيل في طلب الدمج",
            "contract_mismatch": "راجع الطلبات المعطلة المذكورة في طلب الدمج",
            "build": "جرّب البناء قبل الدمج — التفاصيل في طلب الدمج",
            "other": "اقرأ في طلب الدمج سبب بقائه مسودة",
            "alert": "⚠️ يوجد تنبيه على هذا الدمج — التفاصيل في طلب الدمج"},
}
# the first matching held reason decides the one action line; waiting-only reasons ask nothing (Squad flips by itself)
_ACT_ORDER = (("journey_failed", "journey_failed"), ("contract_mismatch", "contract_mismatch"),
              ("needs_migration", "needs_migration"), ("ci_red", "ci_red"), ("build_red", "ci_red"),
              ("unverified", "build"), ("build_oom", "build"), ("redgreen_not_built", "build"))
_WAIT_ONLY = ("awaiting_ci", "checks_pending", "journey_running")


def _table(lang: str, dialect: str = "") -> dict:
    if str(lang or "").lower().startswith("ar"):
        return _T["msa"] if dialect == "msa" else _T["levantine"]
    return _T["en"]


def action_line(reason_kinds: list, lang: str = "en", dialect: str = "") -> str:
    """PURE. «What you need to do: …» for the held PRs' reasons; '' when nothing asks the owner to act."""
    kinds = [str(k or "").lower() for k in reason_kinds or [] if k]
    from v2 import owner_final as _of  # noqa: PLC0415
    if kinds:
        kinds = [k for k in kinds if k not in _of.BUILD_KINDS]   # building is Squad's job — never the owner's task
    if not kinds:
        return ""
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    if _fnw.on():   # final-no-wait (Alex 2026-11-23): an honest status line, never a task for the owner
        return "" if all(k in _WAIT_ONLY for k in kinds) else _fnw.status_line(kinds, lang, dialect)
    t = _table(lang, dialect)
    for k, what in _ACT_ORDER:
        if k in kinds:
            return t["act"].format(what=t[what])
    if all(k in _WAIT_ONLY for k in kinds):
        return ""
    return t["act"].format(what=t["other"])


def final_message(prs: list, *, held: bool, reason_kinds: Optional[list] = None, lang: str = "en",
                  dialect: str = "", no_pr: Optional[list] = None, build_note: str = "") -> str:
    """PURE. «✅ خلص» / «⚠️ خلص بس بدّه مراجعة» + one line per PR (its link) + one line per repo whose work has no PR
 + at most one action line + at most one honest build line (never a task)."""
    from v2 import owner_final as _of  # noqa: PLC0415
    t = _table(lang, dialect)
    held = bool(held or no_pr)
    lines = [t["review"] if held else t["done"]]
    seen: set = set()
    for u in prs or []:
        if u and norm(u) not in seen:
            seen.add(norm(u))
            lines.append(f"• {u}")   # Slack shows it as the linked «PR sso#56», WhatsApp the URL itself
    lines += _of.no_pr_lines(no_pr or [], lang, dialect)
    act = action_line(reason_kinds or [], lang, dialect) if held else ""
    if act:
        lines.append(act)
    if held and build_note:
        lines.append(build_note)
    return "\n".join(lines)


def merged_line(url: str, lang: str = "en", dialect: str = "") -> str:
    return _table(lang, dialect)["merged"].format(ref=pr_ref(url))


def alert_line(lang: str = "en", dialect: str = "") -> str:
    return _table(lang, dialect)["alert"]


def held_state(an: dict, pr_urls: list, rec: Optional[dict] = None) -> tuple:
    """(held, reason kinds) from the spec analysis as it stands now (pr_ready_gate.decide per PR). Never raises."""
    kinds: list = []
    held = bool((rec or {}).get("unverified"))
    try:
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        for u in pr_urls or []:
            d = _prg.decide(an or {}, pr_url=str(u))
            if not d.get("ready"):
                held = True
                kinds += [str((r or {}).get("kind") or "") for r in d.get("reasons") or [] if isinstance(r, dict)]
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.held_state_failed", error=type(e).__name__)
    return held, kinds


# ── I/O: which request, which PRs ───────────────────────────────────────────
def live_spec(session: Optional[dict]) -> Optional[dict]:
    """The session's newest spec once the request runs (approved or later), else None (pre-approval talk)."""
    sid = str((session or {}).get("id") or "")
    if not sid:
        return None
    from v2.spec import list_specs_for_session  # noqa: PLC0415
    for sp in list_specs_for_session(sid)[:3]:
        st = str(sp.get("state") or "").lower()
        if st in ("rejected", "superseded"):
            continue
        return sp if st in _LIVE else None
    return None


def _an(spec: Optional[dict]) -> dict:
    from v2.orchestration import result_settle as _rs  # noqa: PLC0415
    return _rs._an(spec)


def pr_urls_of(spec: Optional[dict]) -> list:
    """Every PR of the request: the success-gate record first, then the session's milestones."""
    out: list = []
    for p in ((_an(spec).get("success_gate") or {}).get("prs") or []):
        if isinstance(p, dict) and p.get("url"):
            out.append(str(p["url"]))
    try:
        sid = str((spec or {}).get("session_id") or "")
        if sid:
            from v2.merged_final_state import session_pr_urls  # noqa: PLC0415
            out += session_pr_urls(sid)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_minimal.session_prs_failed", error=type(e).__name__)
    seen: set = set()
    res = []
    for u in out:
        if _PR_RE.search(u) and norm(u) not in seen:
            seen.add(norm(u))
            res.append(u)
    return res


def targets(text: str, prs: list) -> list:
    """PURE. The PR(s) a diverted message is about: the ones whose ref / repo it names, else the first PR."""
    low = str(text or "").lower()
    hit = [u for u in prs if pr_ref(u).lower() in low]
    if not hit:
        words = set(re.findall(r"[\w.-]+", low))
        hit = [u for u in prs if _repo_short(u) and _repo_short(u) in words]
    return hit[:2] or prs[:1]


def _entry(text: str, where: str) -> dict:
    t = str(text or "").strip()
    if len(t) > _MAX_ENTRY_CHARS:
        t = t[: _MAX_ENTRY_CHARS - 1] + "…"
    return {"at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "where": where[:40], "text": t,
            "h": hashlib.sha1(t.encode("utf-8", "ignore")).hexdigest()[:12]}


def comment_body(entries: list, lang: str = "") -> str:
    """PURE. The one «Squad — updates» comment of a PR (newest last). one short dated line per update,
    newest first, the request's language, older ones collapsed (pr_body_v2.comment_body)."""
    try:
        from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
        if _pbv2.enabled():
            return _pbv2.comment_body(entries, lang or _lang_of_entries(entries), _MARK)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_minimal.v2_comment_failed", error=type(e).__name__)
    head = [_MARK, "### 🤖 Squad — updates for this request",
            "_The owner's chat only gets the final result and the merge notice; everything else Squad has to say "
            "about this request is here._", ""]
    body = []
    for e in entries[-_MAX_ENTRIES:]:
        quoted = "\n".join("> " + ln if ln.strip() else ">" for ln in str(e.get("text") or "").splitlines())
        body.append(f"**{e.get('at')}** · {e.get('where')}\n{quoted}\n")
    return "\n".join(head + body)[:60000]


def _lang_of_entries(entries: list) -> str:
    """PURE. 'ar' when the updates are mostly Arabic text, else 'en'."""
    txt = " ".join(str((e or {}).get("text") or "") for e in entries or [] if isinstance(e, dict))
    ar = len(re.findall(r"[\u0600-\u06FF]", txt))
    return "ar" if ar > 0.35 * (ar + len(re.findall(r"[A-Za-z]", txt)) or 1) else "en"


def _gh_write(url: str, entries: list, comment_id: Any, *, http: Any = None, lang: str = "") -> Any:
    """Create / edit the PR's updates comment. Returns the comment id (the old one / None on failure)."""
    m = _PR_RE.search(url)
    if not m:
        return comment_id
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    hdr = _prg._gh(m.group(1))
    if not hdr:
        _log.warning("owner_minimal.no_github_token", pr=pr_ref(url))
        return comment_id
    if http is None:
        import httpx as http  # noqa: PLC0415
    body = comment_body(entries, lang)
    api = f"https://api.github.com/repos/{m.group(1)}"
    if comment_id:
        r = http.patch(f"{api}/issues/comments/{comment_id}", headers=hdr, json={"body": body}, timeout=15)
        if getattr(r, "status_code", 500) < 300:
            return comment_id
        _log.warning("owner_minimal.comment_edit_failed", pr=pr_ref(url), status=getattr(r, "status_code", 0))
    r = http.post(f"{api}/issues/{m.group(2)}/comments", headers=hdr, json={"body": body}, timeout=15)
    if getattr(r, "status_code", 500) < 300:
        return (r.json() or {}).get("id")
    _log.warning("owner_minimal.comment_post_failed", pr=pr_ref(url), status=getattr(r, "status_code", 0))
    return comment_id


def divert(spec: Optional[dict], text: str, where: str = "chat", *, http: Any = None,
           get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None) -> bool:
    """SYNC. Put a would-be chat message on the request's PR (or buffer it on the spec until a PR exists).
    True = handled (nothing goes to the chat). Never raises."""
    try:
        spec_id = str((spec or {}).get("id") or "")
        if not spec_id:
            return False
        if not str(text or "").strip():
            return True
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        fresh = get_spec(spec_id) or spec or {}
        st = dict(_an(fresh).get(KEY) or {})
        pending = list(st.get("pending") or [])
        entries = {k: list(v) for k, v in (st.get("entries") or {}).items()}
        comments = dict(st.get("comments") or {})
        e = _entry(text, where)
        prs = pr_urls_of(fresh)
        if not prs:
            if e["h"] not in {p.get("h") for p in pending[-10:]}:
                pending.append(e)
            st["pending"] = pending[-_MAX_ENTRIES:]
            update_spec(spec_id, analysis={KEY: st})
            _log.info("owner_minimal.buffered", spec_id=spec_id[:16], where=where, chars=len(e["text"]))
            return True
        tg = targets(text, prs)
        for u in tg:
            k = norm(u)
            cur = entries.get(k) or []
            if k == norm(prs[0]) and pending:
                cur, pending = cur + pending, []
            if e["h"] not in {x.get("h") for x in cur[-10:]}:
                cur = cur + [e]
            cur = cur[-_MAX_ENTRIES:]
            entries[k] = cur
            comments[k] = _gh_write(u, cur, comments.get(k), http=http, lang=_spec_lang(fresh))
        st.update(pending=pending, entries=entries, comments=comments)
        update_spec(spec_id, analysis={KEY: st})
        _log.info("owner_minimal.diverted_to_pr", spec_id=spec_id[:16], where=where, chars=len(e["text"]),
                  prs=",".join(pr_ref(u) for u in tg))
        return True
    except Exception as e:  # noqa: BLE001 — never lose it silently: the caller sends as before
        _log.warning("owner_minimal.divert_failed", where=where, error=type(e).__name__)
        return False


def _spec_lang(spec: Optional[dict]) -> str:
    """The request's language for the updates comment ('' = read it from the entries). Never raises."""
    try:
        from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
        return _pbv2.spec_lang(_an(spec), spec)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_minimal.spec_lang_failed", error=type(e).__name__)
        return ""


def told_once(spec: dict, line: str, update_spec: Optional[Callable] = None) -> bool:
    """True the first time this short failure line is told for the spec."""
    st = dict(_an(spec).get(KEY) or {})
    h = hashlib.sha1(line.encode("utf-8", "ignore")).hexdigest()[:12]
    told = list(st.get("told") or [])
    if h in told:
        return False
    st["told"] = (told + [h])[-20:]
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    update_spec(str(spec.get("id") or ""), analysis={KEY: st})
    return True


def _person_chat(channel: Optional[str]) -> bool:
    """A person's chat (the adapter says so) — the web outbox / log / webhook never are."""
    import channels as _channels  # noqa: PLC0415
    return _channels.capability((channel or "").lower(), "person_chat")


# ── the chokepoint (shared.wa_send) ─────────────────────────────────────────
async def gate(recipient: str, message: str, channel: str, chat_id: Optional[str] = None) -> Optional[str]:
    """The text to send (maybe shortened) or None (diverted to the PR). Fail open."""
    import asyncio  # noqa: PLC0415
    if not message or not _person_chat(channel):
        return message
    kind = _kind.get()
    if kind in (FINAL, MERGED, QUESTION):
        return message
    if kind == FAILURE:
        return one_line(message)
    try:
        if not enabled():
            return message
        from v2 import audience as _aud  # noqa: PLC0415
        from v2 import command_reply as _cr  # noqa: PLC0415
        if _aud._APPROVER_RE.search(message) or _cr.current() is not None or _replying() or is_question(message):
            return message
        from v2 import request_anchor as _ra  # noqa: PLC0415
        ch = (channel or "web").lower()
        session = await asyncio.to_thread(_ra.resolve_session_sync, recipient, ch, chat_id or recipient)
        if not session or not enabled(str(session.get("tenant_id") or "")):
            return message
        spec = await asyncio.to_thread(live_spec, session)
        if not spec:
            return message
        if is_failure(message) and str(spec.get("state") or "").lower() in _STOPPED \
                and not await asyncio.to_thread(pr_urls_of, spec):
            line = one_line(message)
            return line if await asyncio.to_thread(told_once, spec, line) else None
        if during_work(spec, str(session.get("tenant_id") or "")):
            return message      # progress during the work stays in the chat
        if await asyncio.to_thread(divert, spec, message, "chat"):
            return None
        return message
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.gate_failed", error=type(e).__name__)
        return message


async def divert_session(session: Optional[dict], text: str, where: str) -> bool:
    """For senders that bypass wa_send (per-step messages …): True = put on the PR, don't post."""
    import asyncio  # noqa: PLC0415
    try:
        if not session or not enabled(str(session.get("tenant_id") or "")):
            return False
        spec = await asyncio.to_thread(live_spec, session)
        if not spec or during_work(spec, str(session.get("tenant_id") or "")):
            return False        # step posts during the work go to the chat as before
        return await asyncio.to_thread(divert, spec, text, where)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.divert_session_failed", where=where, error=type(e).__name__)
        return False


def legacy_skip(branch: str, pr_url: str = "") -> bool:
    """webhooks/github.py (repo webhook): a CI / merge chat notice about a Squad PR is not sent — CI lives on the
    PR, the merge notice comes once from merged_final_state."""
    try:
        if not enabled():
            return False
        if __import__("branding").is_own_branch(branch):
            return True
        if pr_url:
            from v2.merged_final_state import sessions_for_pr  # noqa: PLC0415
            return bool(sessions_for_pr(pr_url, branch or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.legacy_skip_failed", error=type(e).__name__)
    return False


# ── the final message ───────────────────────────────────────────────────────
def lang_dialect(session: Optional[dict], lang: str = "") -> tuple:
    from v2.orchestration import result_settle as _rs  # noqa: PLC0415
    if not lang:
        try:
            from v2.customer_outbound import session_lang  # noqa: PLC0415
            lang = session_lang(session)
        except Exception as e:  # noqa: BLE001
            _log.debug("owner_minimal.lang_failed", error=type(e).__name__)
            lang = "en"
    from v2 import owner_final as _of  # noqa: PLC0415 — the owner's own language
    return _of.owner_lang(session, lang or "en"), _rs._dialect(session)


def compose_final(spec: Optional[dict], rec: Optional[dict], session: Optional[dict], prs: Optional[list] = None,
                  lang: str = "", build_started: bool = False) -> str:
    """The final message for the spec as it stands now."""
    from v2 import owner_final as _of  # noqa: PLC0415
    an = _an(spec)
    prs = [u for u in (prs or []) if u] or pr_urls_of(spec)
    held, kinds = held_state(an, prs, rec)
    lang, dialect = lang_dialect(session, lang or str((rec or {}).get("lang") or ""))
    tid = str((session or {}).get("tenant_id") or (spec or {}).get("tenant_id") or "")
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    waits: list = []
    if _fnw.on(tid):   # a check still running is a status, not a «needs review» verdict
        real_held, real = _fnw.real_hold(an, prs)
        waits = [k for k in kinds if k in _fnw.WAIT_KINDS or (k == "unverified" and k not in real)]
        held, kinds = bool(real_held or (rec or {}).get("unverified")), (real or kinds)
    no_pr = []
    no_pr = _of.repos_without_pr(str((spec or {}).get("session_id") or (session or {}).get("id") or ""), prs)
    note = ""
    if held and any(k in _of.BUILD_KINDS for k in kinds) \
            and not action_line(kinds):     # one line at most: another reason's line wins
        status, why = _of.build_status(an, prs)
        note = _of.build_line("running" if status == "missing" and build_started else status, why, lang, dialect)
    text = final_message(prs, held=held, reason_kinds=kinds, lang=lang, dialect=dialect, no_pr=no_pr,
                         build_note=note)
    if waits and not held:
        text += "\n" + _fnw.status_line(["checks_pending"], lang, dialect)
    from v2 import todo_delivery as _td  # noqa: PLC0415 — approved steps not done: named, never «✅ خلص»
    return _td.apply(text, an, lang, dialect)


async def send_final(*, spec_id: str, rec: Optional[dict], session: Optional[dict], send: Callable,
                     details: str = "", prs: Optional[list] = None, get_spec: Optional[Callable] = None,
                     update_spec: Optional[Callable] = None) -> str:
    """The long card → the PR; the short final message → the owner's chat. Returns what was sent."""
    import asyncio  # noqa: PLC0415
    if get_spec is None:
        from v2.spec import get_spec  # noqa: PLC0415
    spec = (get_spec(spec_id) if spec_id else None) or {"id": spec_id}
    started = await asyncio.to_thread(_build_needed, spec, rec, session, prs)
    started = bool(started) and _start_build(spec_id, session)
    text = compose_final(spec, rec, session, prs=prs, build_started=started)
    with allow(FINAL):
        res = await send(text)
    if details and spec_id:   # after the send: «Result sent to the requester» only when it was
        await asyncio.to_thread(divert, get_spec(spec_id) or spec, details,
                                "result_unsent" if res is False else "result", get_spec=get_spec,
                                update_spec=update_spec)
    _log.info("owner_minimal.final_sent", spec_id=str(spec_id)[:16], lines=len(text.splitlines()))
    return text


def _build_needed(spec: Optional[dict], rec: Optional[dict], session: Optional[dict], prs: Optional[list]) -> bool:
    """a held PR waits on a build that never ran → Squad builds it (not the owner)."""
    try:
        from v2 import owner_final as _of  # noqa: PLC0415
        an = _an(spec)
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        if _fnw.builds_pending(an):   # the deferred build proof already runs — never a 2nd one
            return False
        urls = [u for u in (prs or []) if u] or pr_urls_of(spec)
        held, kinds = held_state(an, urls, rec)
        return bool(held and any(k in _of.BUILD_KINDS for k in kinds) and not action_line(kinds)
                    and _of.build_status(an, urls)[0] == "missing")
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.build_needed_failed", error=type(e).__name__)
        return False


def _start_build(spec_id: str, session: Optional[dict]) -> bool:
    from v2 import owner_final as _of  # noqa: PLC0415
    return _of.kick_build_proof(spec_id, str((session or {}).get("tenant_id") or ""))


async def finalize_without_box(msg: str, session: Optional[dict], results: Any, spec_id: str,
                               send: Callable) -> bool:
    """spec_pipeline_v2 finalize when result_settle did not take the card (no PR / its flag off).
    False = flag off (the caller sends the old card). True = handled."""
    try:
        if not enabled(str((session or {}).get("tenant_id") or "")):
            return False
        prs: list = []
        for r in results or []:
            u = str((r or {}).get("pr_url") or "") if isinstance(r, dict) else ""
            if u and norm(u) not in {norm(x) for x in prs}:
                prs.append(u)
        if prs:
            await send_final(spec_id=spec_id, rec={"unverified": False}, session=session, send=send,
                             details=msg, prs=prs)
            return True
        line = one_line(msg)
        if spec_id:
            import asyncio  # noqa: PLC0415

            from v2.spec import get_spec  # noqa: PLC0415
            await asyncio.to_thread(divert, get_spec(spec_id) or {"id": spec_id}, msg, "result")
        if line:
            with allow(FINAL):
                await send(line)
        _log.info("owner_minimal.final_no_pr", spec_id=str(spec_id)[:16])
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_minimal.finalize_without_box_failed", error=type(e).__name__)
        return False


__all__ = ["FAILURE", "FINAL", "KEY", "MERGED", "QUESTION", "action_line", "alert_line", "allow",
           "clear_finished", "comment_body", "compose_final", "divert", "divert_session",
           "during_work", "enabled", "final_message", "finalize_without_box", "finished", "mark_finished",
           "todos_visible", "gate", "held_state", "is_failure", "is_question", "lang_dialect", "legacy_skip",
           "live_spec", "mark_inbound", "merged_line", "one_line", "pr_ref", "pr_urls_of", "send_as", "send_final",
           "targets", "told_once"]
