"""v2/thread_followup.py — a reply INSIDE the thread of a finished request is a
follow-up of THAT request, not a new one (owner, 2026-11-02).

Forensics (Example, 2026-11-02 10:14): Omar's request #1604 finished with PRs
mainapp#2 + example_courses#1 (both open). He replied in the same Slack thread
«حصلت على هذه الرساله — انتهت الجلسة يرجى تسجيل الدخول مره اخرى». There was no
active session, so the orchestrator took the fresh-message path: a brand-new
request (#1608 → discovery → clarification #1609 with 3 questions), with no link
to #1604, its branches or its PRs. Nothing in v2 looked at the thread root of an
inbound message once the request had closed.

The rule now:

  thread reply to a request whose run finished with PR(s):
    * short non-problem reply (thanks / 👍 / ok / شكراً / تمام …) → no run, a 👍
      reaction on the reply (a short text only if the reaction can't be placed);
    * clear new-topic intent («طلب جديد» / "new request") → the normal new
      request path, unchanged;
    * otherwise → a FOLLOW-UP of that request: a new spec session that carries
      data.followup = {parent, PRs, mode} and the parent's request + PRs as context:
        - PR still OPEN   → same branch, new commit(s) pushed to the SAME PR, a PR
          comment summarising the fix, thread reply «🔁 كمّلت على نفس الطلب — نفس
          الـPR #N»; no new PR unit is reserved / charged (same PR);
        - PR MERGED       → new branch from the default branch, new PR titled
          "Follow-up to #N" linking the original; billed like any new PR;
        - PR CLOSED       → same as merged (new branch, linked), billed normally.
    * ambiguous text → the small intent LLM (same model stage as chat.intents)
      with the parent request as context; unsure / error → follow-up.

Channels: Slack (thread_ts of the inbound message = the request's thread root),
Telegram (the replied-to message: the customer's original message id, or a bot
message that carries the PR link). WhatsApp / web chat have no per-request
threads → unchanged. Projects (initiative) step / card threads keep their own
routing: a thread that is a project thread, or a parent that is a project step,
is never claimed here.

An ACTIVE session or a pending clarification still owns the user's next message
(existing behaviour); a clarification opened in a finished request's thread is
resolved as a follow-up of that request when it clears.
Public helpers never raise.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextvars import ContextVar
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.thread_followup")

FINISHED = ("completed", "partial_success")
SAME_PR, AFTER_MERGE, AFTER_CLOSE = "same_pr", "after_merge", "after_close"

# Telegram: the replied-to message (set by main from IncomingMessage).
_reply_to: ContextVar[Optional[dict]] = ContextVar("sq_tg_reply_to", default=None)
# The follow-up context for the session the current request is about to create.
_pending: ContextVar[Optional[dict]] = ContextVar("sq_followup_pending", default=None)
# The clarification session the current message just cleared (its thread decides).
_cleared: ContextVar[Optional[dict]] = ContextVar("sq_followup_cleared", default=None)


def mark_cleared(clar_session: Optional[dict]) -> None:
    """spec_orchestrator: a pending clarification was answered (→ fresh path)."""
    _cleared.set(clar_session or None)


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("followup_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def bind_reply_to(message_id: Any = None, text: Any = None) -> None:
    mid = str(message_id or "").strip()
    if mid or text:
        _reply_to.set({"message_id": mid, "text": str(text or "")[:2000]})


def current() -> Optional[dict]:
    return _pending.get()


# ── PURE: reply classification ───────────────────────────────────────────

_ACK_WORDS = {
    "thanks", "thank you", "thx", "ty", "tnx", "ok", "okay", "ok thanks",
    "ok thank you", "great", "perfect", "nice", "cool", "awesome", "good", "done", "noted",
    "got it", "lgtm", "great thanks", "perfect thanks", "thanks a lot", "many thanks",
    "شكرا", "شكراً", "شكرًا", "شكرا لك", "شكراً لك", "مشكور", "مشكورين", "يسلمو", "تسلم",
    "تسلم ايدك", "تسلم إيدك", "تمام", "تمام شكرا", "تمام شكراً", "ممتاز", "حلو", "اوكي",
    "أوكي", "اوك", "أوك", "طيب", "ماشي", "يعطيك العافية", "الله يعطيك العافية",
    "يعطيك العافيه", "جزاك الله خير", "رائع", "عظيم", "زابط", "منيح", "تم",
}
_ACK_EMOJI = set("👍🙏👌❤✅🎉💯🔥😊🙂👏✔☺💪🤝")
# "no problem, I'll try it and tell you" — NOT a problem report.
_ACK_PHRASES = re.compile(
    r"(ما\s*في\s*مشك\S*|مافي\s*مشك\S*|ما\s*فيه\s*مشك\S*|no\s+problem|no\s+worries|"
    r"(?:ح|رح|راح|سوف|س)\s*[اأ]?جرب|بجرب|بخبرك|بقلك|بقولك|will\s+(?:test|try|check)|"
    r"let\s+you\s+know|i'?ll\s+(?:test|try|check))", re.I)
_PROBLEM = re.compile(
    r"(error|bug|broken|crash|fail|issue|problem|not\s+work|doesn'?t\s+work|didn'?t\s+work|"
    r"isn'?t\s+work|still|wrong|exception|\b500\b|\b404\b|\b401\b|\b403\b|blank|empty\s+page|"
    r"خط[أا]|غلط|مشكل|ما\s*زبط|مازبط|ما\s*ظبط|ما\s*اشتغل|مش\s*شغال|مو\s*شغال|ما\s*عم|"
    r"لسا|لسه|لا\s*يعمل|ما\s*بيشتغل|عم\s*يطلع|طلع(?:لي|تلي)|ظهر|حصلت\s*على|"
    r"وصلت(?:ني)?\s*رسال|رسال[هة]\s*خط|انتهت\s*الجلس|نفس\s*المشكل|ما\s*تغير|ما\s*انحل|"
    r"ما\s*صار|ما\s*بيظهر|بيعلق|عم\s*يعلق|خرب|كراش)", re.I)
_NEW = re.compile(
    r"(طلب\s*جديد|مهم[ةه]\s*جديد|موضوع\s*جديد|طلب\s*تاني|طلب\s*ثاني|شغل[ةه]\s*جديد|"
    r"new\s+request|new\s+task|separate\s+request|another\s+request|"
    r"different\s+(?:request|task|topic)|new\s+topic|unrelated)", re.I)


def _norm(text: str) -> str:
    t = (text or "").strip().lower()
    t = re.sub(r"[!.,؟?،:;~\-_*]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def classify_reply(text: str) -> tuple[str, str]:
    """('ack'|'new'|'followup'|'ambiguous', why). PURE."""
    raw = (text or "").strip()
    if not raw:
        return "ack", "empty"
    if _NEW.search(raw):
        return "new", "new_phrase"
    n = _norm(raw)
    stripped = "".join(ch for ch in raw if not ch.isspace() and ord(ch) not in (0xFE0F, 0x200D))
    if stripped and all(ch in _ACK_EMOJI or ch in "🏻🏼🏽🏾🏿" for ch in stripped):
        return "ack", "emoji"
    if n in _ACK_WORDS:
        return "ack", "ack_word"
    words = n.split()
    if len(words) <= 4 and any(" ".join(words[:k]) in _ACK_WORDS for k in (1, 2, 3)) \
            and not _PROBLEM.search(raw):
        return "ack", "ack_short"
    if _ACK_PHRASES.search(raw) and not _PROBLEM.search(_ACK_PHRASES.sub(" ", raw)):
        return "ack", "ack_phrase"
    if _PROBLEM.search(raw):
        return "followup", "problem_words"
    return "ambiguous", "no_signal"


_LLM_SYSTEM = (
    "A customer asked a coding assistant for a change; the work finished and a pull "
    "request was opened. The customer then replied IN THE SAME THREAD. Classify the reply. "
    "Labels: followup = reports a problem / asks to fix, adjust or extend THAT same work; "
    "ack = thanks / acknowledgement / will test, nothing to do; new = clearly a different, "
    "unrelated request. When unsure answer followup. Reply with JSON only: "
    '{"label": "followup|ack|new", "confidence": 0..1}'
)


def _llm_call(text: str, parent_request: str) -> dict:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _provider = _get_litellm_model("metadata")
    msg = (f"Original request:\n{(parent_request or '')[:1200]}\n\n"
           f"Customer reply in the same thread:\n{(text or '')[:1200]}")
    raw = quick_llm([{"role": "system", "content": _LLM_SYSTEM},
                     {"role": "user", "content": msg}], task_type="metadata",
                    max_tokens=min(200, model_out_limit(model)), temperature=0)
    s = (raw or "").strip()
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return {}
    try:
        out = json.loads(s[a:b + 1])
    except ValueError as e:
        log.info("followup_llm_unparsable", error=str(e)[:80])
        return {}
    return out if isinstance(out, dict) else {}


async def decide(text: str, parent: Optional[dict], *, llm: Optional[Callable] = None) -> tuple[str, str]:
    """Rules first; ambiguous → the intent LLM with the parent request as context;
    unsure / error → followup (owner rule: prefer follow-up). Never raises."""
    kind, why = classify_reply(text)
    if kind != "ambiguous":
        return kind, why
    import asyncio  # noqa: PLC0415
    try:
        out = await asyncio.wait_for(
            asyncio.to_thread(llm or _llm_call, text, parent_request_text(parent)), 8.0) or {}
        label = str(out.get("label") or "").strip().lower()
        conf = float(out.get("confidence") or 0)
        if label in ("ack", "new") and conf >= 0.75:
            return label, f"llm_{label}"
        return "followup", f"llm_{label or 'none'}"
    except Exception as e:  # noqa: BLE001
        log.info("followup_llm_failed", error=str(e)[:160])
        return "followup", "llm_error"


# ── parent lookup ─────────────────────────────────────────────────────────

def _data(s: Optional[dict]) -> dict:
    d = (s or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            log.debug("followup_bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def _msgs(s: Optional[dict]) -> list:
    m = (s or {}).get("messages") or []
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except ValueError as e:
            log.debug("followup_bad_messages", error=str(e)[:80])
            m = []
    return m if isinstance(m, list) else []


def parent_request_text(parent: Optional[dict]) -> str:
    for m in _msgs(parent):
        if isinstance(m, dict) and m.get("role") == "user" and len(str(m.get("text") or "")) > 3:
            t = str(m.get("text"))
            try:        # the session seed message is cut at 500 chars — the full original wins
                from v2 import request_scope as _rs  # noqa: PLC0415
                if _rs._full_on(str((parent or {}).get("tenant_id") or "")):
                    t = _rs._full_original(parent, t)
            except Exception as e:  # noqa: BLE001
                log.debug("followup_full_original_failed", error=type(e).__name__)
            return __import__("v2.owner_words", fromlist=["keep"]).keep(t, 1500)
    return ""


def _is_project_step(parent: dict) -> bool:
    d = _data(parent)
    return bool(d.get("initiative_id") or d.get("epic_spec_id") or d.get("epic_id")
                or d.get("spec_milestone_id"))


def _project_thread(tenant_id: str, channel: str, chat_id: str, root: str) -> bool:
    try:
        from initiatives import threads  # noqa: PLC0415
        return bool(threads.find_by_root(tenant_id, channel, chat_id, root))
    except Exception as e:  # noqa: BLE001
        log.debug("followup_project_thread_check_failed", error=str(e)[:120])
        return False


_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def thread_root(channel: str) -> str:
    """The thread the inbound message was typed in ('' = top level)."""
    try:
        import channels as _channels  # noqa: PLC0415
        if _channels.capability(channel, "threads"):
            from v2.request_anchor import current_inbound  # noqa: PLC0415
            ref = current_inbound()
            return (ref.thread_root if ref else "") or ""
        if _channels.capability(channel, "reply_quotes"):
            rt = _reply_to.get() or {}
            return str(rt.get("message_id") or "")
    except Exception as e:  # noqa: BLE001
        log.debug("followup_thread_root_failed", error=str(e)[:120])
    return ""


_PARENT_SQL = (
    "SELECT * FROM v2_sessions WHERE tenant_id = %s AND channel = %s AND chat_id = %s "
    "AND state IN ('completed','partial_success') AND COALESCE(pr_url,'') <> '' "
    "AND (thread_ts = %s OR data->'anchor'->>'root' = %s OR data->'anchor'->>'msg_id' = %s) "
    "ORDER BY created_at DESC LIMIT 3")
_PARENT_BY_PR_SQL = (
    "SELECT * FROM v2_sessions WHERE tenant_id = %s AND channel = %s AND chat_id = %s "
    "AND state IN ('completed','partial_success') AND pr_url = ANY(%s) "
    "ORDER BY created_at DESC LIMIT 1")


def find_parent(tenant_id: str, phone: str, channel: str, chat_id: str, root: str,
                *, fetch: Optional[Callable] = None) -> Optional[dict]:
    """The newest finished session with PR(s) whose thread is root (Slack: the
    request thread; Telegram: the customer's original message, or the PR link in
    the replied-to bot message). Same tenant + chat only. Never raises."""
    if not (tenant_id and channel and root):
        return None
    try:
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_all
        cid = chat_id or phone
        rows = fetch(_PARENT_SQL, (tenant_id, channel, cid, root, root, root)) or []
        import channels as _channels  # noqa: PLC0415
        if not rows and _channels.capability(channel, "reply_quotes"):
            urls = _PR_URL.findall(str((_reply_to.get() or {}).get("text") or ""))
            if urls:
                rows = fetch(_PARENT_BY_PR_SQL, (tenant_id, channel, cid, urls)) or []
        for r in rows:
            if not _is_project_step(r):
                return dict(r)
        return None
    except Exception as e:  # noqa: BLE001
        log.warning("followup_find_parent_failed", error=str(e)[:200])
        return None


def keyfix_enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("followup_keyfix_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


_PR_REPO = re.compile(r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/pull/\d+", re.I)
_REPO_NAME = re.compile(r"(?:github\.com[/:])?([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.I)


def repo_of_pr(url: str) -> str:
    """'owner/repo' (lower-case) of a GitHub PR url, '' otherwise. PURE."""
    m = _PR_REPO.search(url or "")
    return m.group(1).lower() if m else ""


def _repo_names(repos: Any) -> set:
    """{'owner/repo', …} (lower-case) from a projects.repos value — {alias: 'owner/repo'}
    or {alias: {'url'|'full_repo': …}} or a JSON string of either. PURE."""
    if isinstance(repos, str):
        try:
            repos = json.loads(repos)
        except ValueError as e:
            log.debug("followup_repos_json_bad", error=str(e)[:80])
            repos = {}
    out = set()
    for v in (repos.values() if isinstance(repos, dict) else []):
        if isinstance(v, dict):
            v = v.get("full_repo") or v.get("url") or ""
        m = _REPO_NAME.search(str(v or "").strip())
        if m:
            out.add(m.group(1).lower())
    return out


def _tenant_projects(tenant_id: str, fetch: Optional[Callable] = None) -> list:
    if not tenant_id:
        return []
    if fetch is None:
        import db  # noqa: PLC0415
        fetch = db.fetch_all
    return list(fetch("SELECT id, repos FROM projects WHERE tenant_id = %s ORDER BY created_at",
                      (tenant_id,)) or [])


def project_for_pr(tenant_id: str, pr_url: str, *, fetch: Optional[Callable] = None) -> str:
    """The tenant's project whose repos contain the PR's repo ('' = none / unknown).
    Several projects on one repo → the oldest (logged). Never raises."""
    repo = repo_of_pr(pr_url)
    if not repo:
        return ""
    try:
        hits = [str(p.get("id") or "") for p in _tenant_projects(tenant_id, fetch)
                if repo in _repo_names(p.get("repos"))]
        hits = [h for h in hits if h]
        if len(hits) > 1:
            log.info("followup_project_for_pr_ambiguous", repo=repo, projects=",".join(hits[:5]))
        return hits[0] if hits else ""
    except Exception as e:  # noqa: BLE001
        log.warning("followup_project_for_pr_failed", error=str(e)[:160])
        return ""


def project_repos(project_id: str, *, fetch_one: Optional[Callable] = None) -> set:
    """{'owner/repo', …} of one project. Never raises."""
    if not project_id:
        return set()
    try:
        if fetch_one is None:
            import db  # noqa: PLC0415
            fetch_one = db.fetch_one
        row = fetch_one("SELECT repos FROM projects WHERE id = %s", (project_id,)) or {}
        return _repo_names(row.get("repos"))
    except Exception as e:  # noqa: BLE001
        log.debug("followup_project_repos_failed", error=str(e)[:120])
        return set()


def parent_prs(parent: dict, *, fetch: Optional[Callable] = None) -> list[dict]:
    """[{project_id, pr_url, branch}] — one per codebase, from the milestones;
    the session's own pr_url/branch_name as a fallback."""
    keyfix = keyfix_enabled(str(parent.get("tenant_id") or ""))
    out, seen = [], set()
    try:
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_all
        order = "added_at" if keyfix else "created_at"
        for m in fetch("SELECT project_id, pr_url, pr_branch FROM milestones WHERE session_id = %s "
                       f"AND COALESCE(pr_url,'') <> '' ORDER BY {order}",
                       (parent.get("id"),)) or []:
            if m["pr_url"] in seen:
                continue
            seen.add(m["pr_url"])
            out.append({"project_id": m.get("project_id") or "", "pr_url": m["pr_url"],
                        "branch": m.get("pr_branch") or ""})
    except Exception as e:  # noqa: BLE001
        if keyfix:
            log.warning("followup_milestone_prs_failed", parent=str(parent.get("id"))[:16],
                        error=str(e)[:200])
        else:
            log.debug("followup_milestone_prs_failed", error=str(e)[:160])
    if parent.get("pr_url") and parent["pr_url"] not in seen:
        out.append({"project_id": parent.get("project_id") or "", "pr_url": parent["pr_url"],
                    "branch": parent.get("branch_name") or ""})
    if keyfix:
        for p in out:
            if not p.get("project_id"):
                p["project_id"] = project_for_pr(str(parent.get("tenant_id") or ""), p["pr_url"],
                                                 fetch=fetch)
                log.info("followup_pr_project_resolved", pr=p["pr_url"][-60:],
                         project=p["project_id"] or "-")
    return out


def _pr_number(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url or "")
    return int(m.group(1)) if m else 0


def pr_state(url: str, *, head: Optional[Callable] = None) -> dict:
    """{state: open|merged|closed|unknown, branch}. Never raises."""
    try:
        if head is None:
            from initiatives.stack import pr_head as head  # noqa: PLC0415
        h = head(url) or {}
    except Exception as e:  # noqa: BLE001
        log.debug("followup_pr_state_failed", error=str(e)[:120])
        h = {}
    if not h:
        return {"state": "unknown", "branch": ""}
    st = "merged" if h.get("merged") else ("open" if h.get("state") == "open" else "closed")
    return {"state": st, "branch": h.get("branch") or "", "base": h.get("base") or ""}


def build_context(parent: dict, prs: list[dict], states: dict) -> dict:
    """data.followup for the new session. PURE. Unknown PR state counts as open
    (a minutes-old PR; if it's gone at PR time a linked new PR is opened)."""
    items = {}
    for p in prs:
        st = states.get(p["pr_url"]) or {"state": "unknown"}
        state = st.get("state") or "unknown"
        mode = SAME_PR if state in ("open", "unknown") else (
            AFTER_MERGE if state == "merged" else AFTER_CLOSE)
        items[p["project_id"] or p["pr_url"]] = {
            "pr_url": p["pr_url"], "number": _pr_number(p["pr_url"]),
            "branch": p.get("branch") or st.get("branch") or "", "state": state, "mode": mode}
    modes = {v["mode"] for v in items.values()}
    agg = SAME_PR if SAME_PR in modes else (AFTER_MERGE if AFTER_MERGE in modes else AFTER_CLOSE)
    first = next(iter(items.values()), {})
    return {"parent_session_id": parent.get("id") or "",
            "parent_task_number": str(parent.get("task_number") or ""),
            "parent_pr_url": first.get("pr_url") or "", "parent_pr_number": first.get("number") or 0,
            "parent_spec_id": _data(parent).get("spec_id") or "",
            "mode": agg, "prs": items}


_HOW = {SAME_PR: "still open — continue on the SAME branch, new commits go to this PR",
        AFTER_MERGE: "already merged — new follow-up PR from the default branch",
        AFTER_CLOSE: "closed without merge — new follow-up PR from the default branch"}
MARK = "The customer replied in the same thread (this is what to fix now):"
SYSTEM_MARK = ("Squad continues this SAME request to deliver what is still missing from the owner's original request "
               "below (this is what to do now; the owner approves the plan):")


def augment_text(text: str, parent: dict, fu: dict) -> str:
    """The text the spec generator sees: the parent request + its PRs, then the
    customer's new reply. The reply stays the instruction."""
    mark = SYSTEM_MARK if (fu or {}).get("actor") == "system" else MARK
    from v2 import requirement_ledger as _rl  # noqa: PLC0415 — owner-words-first / requirement-ledger
    return _rl.followup_text(text, parent, fu, how=_HOW, mark=mark,
                             parent_text=parent_request_text(parent))


# ── session side ─────────────────────────────────────────────────────────

def of_session(session: Optional[dict]) -> dict:
    fu = _data(session).get("followup")
    return fu if isinstance(fu, dict) and fu.get("parent_session_id") else {}


def _pr_for_project(fu: dict, project_id: str, *, repos_of: Optional[Callable] = None) -> dict:
    prs = fu.get("prs") or {}
    hit = prs.get(project_id) or {}
    if hit or not project_id or not prs:
        return hit
    # F1: a legacy record keyed by the PR URL (all follow-ups 11-02 → 11-08) →
    # match it by this project's repos. Only when the flag is on.
    try:
        legacy = [v for k, v in prs.items() if str(k).startswith("http") and isinstance(v, dict)]
        if not legacy or not keyfix_enabled():
            return {}
        names = (repos_of or project_repos)(project_id)
        for v in legacy:
            if names and repo_of_pr(v.get("pr_url") or "") in names:
                return v
    except Exception as e:  # noqa: BLE001
        log.debug("followup_legacy_pr_match_failed", error=str(e)[:120])
    return {}


def same_pr_branches(session: Optional[dict], project_ids: Optional[list] = None,
                     *, repos_of: Optional[Callable] = None) -> dict:
    """{project_id: {branch, base, number, pr_url}} for every project of this
    follow-up whose parent PR is still OPEN (mode same_pr). Proj-keyed entries
    directly; legacy URL-keyed ones only for the project_ids passed. PURE-ish
    (repos lookup for legacy keys). Never raises."""
    out: dict = {}
    try:
        fu = of_session(session)
        prs = fu.get("prs") or {}
        for k, v in prs.items():
            if isinstance(v, dict) and not str(k).startswith("http") and v.get("mode") == SAME_PR \
                    and v.get("branch"):
                out[str(k)] = v
        for pid in project_ids or []:
            if pid and pid not in out:
                v = _pr_for_project(fu, pid, repos_of=repos_of)
                if v.get("mode") == SAME_PR and v.get("branch"):
                    out[pid] = v
    except Exception as e:  # noqa: BLE001
        log.debug("followup_same_pr_branches_failed", error=str(e)[:120])
    return out


def same_pr_branch(session: Optional[dict], project_id: str) -> str:
    """The open PR branch a follow-up's work on project_id continues ('' = none)."""
    try:
        p = _pr_for_project(of_session(session), project_id)
        if p.get("mode") == SAME_PR and p.get("branch"):
            return str(p["branch"])
    except Exception as e:  # noqa: BLE001
        log.debug("followup_branch_failed", error=str(e)[:120])
    return ""


def same_pr_branch_for_sid(session_id: str, project_id: str) -> str:
    if not session_id:
        return ""
    try:
        import db  # noqa: PLC0415
        return same_pr_branch(db.get_v2_session_by_id(session_id), project_id)
    except Exception as e:  # noqa: BLE001
        log.debug("followup_branch_sid_failed", error=str(e)[:120])
        return ""


def same_pr_target(session: Optional[dict], project_id: str, branch: str) -> dict:
    """The parent PR this branch keeps updating ({} = not a same-PR follow-up)."""
    p = _pr_for_project(of_session(session), project_id)
    if p.get("mode") == SAME_PR and p.get("branch") and p["branch"] == branch:
        return p
    return {}


def runner_branch(branch: str, base_branch: str, task_id: str, project_id: str) -> tuple:
    """claude_runner: (branch, base_branch, fixed) — a follow-up on an OPEN PR
    works ON that PR's branch (it is also the base when none is chained) so its
    commits land on the same PR. Unchanged otherwise. Never raises."""
    try:
        fixed = same_pr_branch_for_sid(task_id, project_id)
        if fixed:
            log.info("followup_runner_same_branch", sid=str(task_id)[:12], branch=fixed)
            return fixed, (base_branch or "").strip() or fixed, fixed
    except Exception as e:  # noqa: BLE001
        log.warning("followup_runner_branch_failed", error=str(e)[:160])
    return branch, base_branch, ""


async def before_pr_open(session: Optional[dict], project_id: str, branch: str, repo_full: str,
                         token: str, files_changed: list, *, find_open: Optional[Callable] = None,
                         notify: Optional[Callable] = None, refresh: Optional[Callable] = None) -> str:
    """spec_pipeline._open_pr_after_final_approval: the follow-up's branch IS the
    request's open PR → keep that PR (its title), one comment + the thread reply,
    and its body re-rendered for the WHOLE PR; return
    its url. '' → open a PR as usual (a linked 'Follow-up to #N' one when the
    parent PR was merged / closed). Never raises."""
    try:
        target = same_pr_target(session, project_id, branch)
        if not target or not token:
            return ""
        if find_open is None:
            from pr_lifecycle.pr import _find_open_pr as find_open  # noqa: PLC0415
        pr = await find_open(repo_full, branch, token)
        if pr is None or not getattr(pr, "url", ""):
            log.info("followup_parent_pr_gone", branch=branch)
            return ""
        await (notify or on_same_pr_updated)(session or {}, repo_full=repo_full, number=int(pr.number),
                                             pr_url=pr.url, files_changed=files_changed or [])
        try:   # the body describes the whole PR (original + follow-up), every file
            if refresh is None:
                from v2.followup_pr_body import refresh_for_followup as refresh  # noqa: PLC0415
            await refresh(session or {}, project_id=project_id, repo_full=repo_full, branch=branch, token=token,
                          pr_url=pr.url, number=int(pr.number))
        except Exception as e:  # noqa: BLE001
            log.warning("followup_pr_body_refresh_failed", error=str(e)[:200])
        return pr.url
    except Exception as e:  # noqa: BLE001
        log.warning("followup_before_pr_open_failed", error=str(e)[:200])
        return ""


def linked_title(session: Optional[dict], project_id: str, title: str) -> str:
    """'Follow-up to #N: …' for a NEW PR of a follow-up (parent merged/closed)."""
    fu = of_session(session)
    if not fu:
        return title
    p = _pr_for_project(fu, project_id)
    n = p.get("number") or fu.get("parent_pr_number")
    if not n or (title or "").startswith("Follow-up to #"):
        return title
    return f"Follow-up to #{n}: {title}"[:120]


def linked_body(session: Optional[dict], project_id: str, body: str) -> str:
    fu = of_session(session)
    if not fu:
        return body
    p = _pr_for_project(fu, project_id)
    url = p.get("pr_url") or fu.get("parent_pr_url") or ""
    why = ("Squad continued the request to finish what was still missing." if fu.get("actor") == "system"
           else "the requester reported a problem in the same thread.")
    head = (f"> 🔁 Follow-up to {url} (Squad request #{fu.get('parent_task_number') or '?'}) — {why}\n\n")
    return head + (body or "")


def is_same_pr_spec(spec_id: str, *, fetch_one: Optional[Callable] = None) -> bool:
    """True when every PR of this spec's follow-up session is still the parent's
    OPEN PR → no new PR unit is reserved (billing). Never raises."""
    if not spec_id:
        return False
    try:
        if fetch_one is None:
            import db  # noqa: PLC0415
            fetch_one = db.fetch_one
        s = fetch_one("SELECT v.* FROM specs sp JOIN v2_sessions v ON v.id = sp.session_id "
                      "WHERE sp.id = %s", (spec_id,))
        prs = list((of_session(s).get("prs") or {}).values())
        return bool(prs) and all(p.get("mode") == SAME_PR for p in prs)
    except Exception as e:  # noqa: BLE001
        log.debug("followup_same_pr_spec_failed", error=str(e)[:120])
        return False


def comment_text(session: dict, files_changed: list) -> str:
    fu = of_session(session)
    reply = str(fu.get("reply_text") or "")
    if not reply:
        for m in _msgs(session):
            if isinstance(m, dict) and m.get("role") == "user":
                reply = str(m.get("text") or "").split(MARK, 1)[-1].split("OWNER_WORDS>>>", 1)[0].replace("<<<OWNER_WORDS", "").strip()
                break
    files = "\n".join(f"- {f}" for f in (files_changed or [])[:30]) or "- (see the new commits)"
    quoted = (reply[:600] or "(no text)").replace("\n", "\n> ")
    if fu.get("actor") == "system":          # Squad's own continuation, never quoted as the owner's
        return (f"🔁 **Follow-up on the same request** (Squad request #{fu.get('parent_task_number') or '?'}).\n\n"
                f"Squad continued the request to finish what was still missing:\n> {quoted}\n\n"
                f"New commit(s) on this branch. Files changed:\n{files}\n")
    return (f"🔁 **Follow-up on the same request** (Squad request "
            f"#{fu.get('parent_task_number') or '?'}).\n\n"
            f"The requester reported in the same thread:\n> {quoted}\n\n"
            f"New commit(s) on this branch address it. Files changed:\n{files}\n")


async def post_pr_comment(repo_full: str, number: int, body: str) -> bool:
    try:
        from pr_lifecycle.pr import _GH_API, _gh_post, _gh_token  # noqa: PLC0415
        token = _gh_token(repo_full)
        if not token:
            return False
        code, _ = await _gh_post(f"{_GH_API}/repos/{repo_full}/issues/{number}/comments",
                                 token, {"body": body[:60000]})
        return code < 400
    except Exception as e:  # noqa: BLE001
        log.warning("followup_pr_comment_failed", error=str(e)[:200])
        return False


def same_pr_notice(number: int, lang: str) -> str:
    if lang == "ar":
        return f"🔁 كمّلت على نفس الطلب — نفس الـPR #{number}"
    return f"🔁 Continued on the same request — same PR #{number}"
_notice_wait: dict = {}       # session id → {"refs": [(repo_full, number)], "task": asyncio.Task}


def notice_dedupe_on(tenant_id: str = "") -> bool:
    return True


def notice_window_s() -> float:
    try:
        return max(0.0, float(os.getenv("SQ_FOLLOWUP_NOTICE_WINDOW_S", "6") or 6))
    except ValueError as e:
        log.debug("followup_notice_window_unreadable", error=type(e).__name__)
        return 6.0


def same_prs_notice(refs: list, lang: str) -> str:
    """PURE. ONE «continued on the same request» line for every PR the follow-up updated (one PR → the old line)."""
    refs = list(dict.fromkeys((str(r[0] or ""), int(r[1])) for r in refs or [] if r and r[1]))
    if len(refs) <= 1:
        return same_pr_notice(refs[0][1] if refs else 0, lang)
    labels = [f"{repo.split('/')[-1]}#{n}" if repo else f"#{n}" for repo, n in refs]
    if lang == "ar":
        return "🔁 كمّلت على نفس الطلب — نفس طلبات الدمج: " + "، ".join(labels)
    return "🔁 Continued on the same request — same PRs: " + ", ".join(labels)


async def _flush_notice(sid: str, session: dict, lang: str, send: Optional[Callable], delay: float) -> None:
    """After the gather window: the ONE thread post for every PR collected for this follow-up run. Never raises."""
    try:
        if delay > 0:
            await asyncio.sleep(delay)
        w = _notice_wait.pop(sid, None) or {}
        refs = list(w.get("refs") or [])
        if not refs:
            return
        from utils.once import claim_once  # noqa: PLC0415
        key = ",".join(sorted(f"{r}#{n}" for r, n in refs))
        if not claim_once(f"followup_notice:{sid}:{key}", 7 * 86400):
            log.info("followup_notice_deduped", sid=sid[:12], prs=key[:160])
            return
        from v2.request_anchor import bind_session  # noqa: PLC0415
        bind_session(sid)
        if send is None:
            import shared  # noqa: PLC0415
            send = shared.wa_send
        await send(session.get("phone") or "", same_prs_notice(refs, lang),
                   session.get("channel") or "web", session.get("chat_id") or None)
        log.info("followup_notice_sent", sid=sid[:12], prs=len(refs))
    except Exception as e:  # noqa: BLE001
        log.warning("followup_thread_notice_failed", error=str(e)[:200])


def _queue_notice(session: dict, repo_full: str, number: int, lang: str, send: Optional[Callable]) -> None:
    sid = str(session.get("id") or "")
    w = _notice_wait.setdefault(sid, {"refs": [], "task": None})
    w["refs"].append((repo_full, int(number)))
    if w.get("task") is None or w["task"].done():
        import contextvars  # noqa: PLC0415 — the post binds the request session; never leaks to the caller
        w["task"] = asyncio.get_running_loop().create_task(
            _flush_notice(sid, session, lang, send, notice_window_s()), context=contextvars.copy_context())


async def flush_notices() -> None:
    """Wait for every queued follow-up notice (tests / shutdown)."""
    tasks = [w.get("task") for w in list(_notice_wait.values()) if w.get("task") is not None]
    for t in tasks:
        try:
            await t
        except Exception as e:  # noqa: BLE001
            log.debug("followup_notice_flush_failed", error=type(e).__name__)


async def on_same_pr_updated(session: dict, *, repo_full: str, number: int, pr_url: str,
                             files_changed: list, send: Optional[Callable] = None,
                             comment: Optional[Callable] = None) -> bool:
    """After the follow-up's commits reached the parent's open PR: one PR comment +
    one thread reply. Idempotent per (session, PR). Never raises."""
    try:
        sid = session.get("id") or ""
        d = _data(session)
        done = set(d.get("followup_notified") or [])
        if pr_url in done:
            return False
        await (comment or post_pr_comment)(repo_full, number, comment_text(session, files_changed))
        lang = (d.get("anchor") or {}).get("lang") or "en"
        try:
            if notice_dedupe_on(str(session.get("tenant_id") or "")):
                _queue_notice(session, repo_full, number, lang, send)   # ONE post for every PR of this run
            else:
                from v2.request_anchor import bind_session  # noqa: PLC0415
                bind_session(sid)
                if send is None:
                    import shared  # noqa: PLC0415
                    send = shared.wa_send
                await send(session.get("phone") or "", same_pr_notice(number, lang),
                           session.get("channel") or "web", session.get("chat_id") or None)
        except Exception as e:  # noqa: BLE001
            log.warning("followup_thread_notice_failed", error=str(e)[:200])
        try:
            from v2.orchestration import session_manager  # noqa: PLC0415
            session_manager.update(sid, data={"followup_notified": sorted(done | {pr_url})})
        except Exception as e:  # noqa: BLE001
            log.debug("followup_notified_mark_failed", error=str(e)[:120])
        log.info("followup_same_pr_updated", sid=sid[:12], pr=pr_url)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("followup_same_pr_post_failed", error=str(e)[:200])
        return False


# ── routing (spec_orchestrator._handle_message_inner) ────────────────────

async def _ack(phone: str, channel: str, chat_id: str) -> str:
    """👍 on the customer's reply; a short text only when it can't be placed."""
    try:
        from v2.request_anchor import current_inbound  # noqa: PLC0415
        ref = current_inbound()
        if ref and ref.message_id:
            from v2.request_status import _bridge_reaction  # noqa: PLC0415
            if await _bridge_reaction(phone, channel, chat_id, ref.message_id, "👍"):
                return ""
    except Exception as e:  # noqa: BLE001
        log.debug("followup_ack_reaction_failed", error=str(e)[:120])
    return "👍"


async def maybe_route(orch, *, phone: str, text: str, channel: str, chat_id: str,
                      tenant_id: str, workspace_id: str,
                      cleared_clarification: Optional[dict] = None,
                      llm: Optional[Callable] = None,
                      parent_finder: Optional[Callable] = None,
                      pr_finder: Optional[Callable] = None,
                      state_of: Optional[Callable] = None,
                      root_override: str = "") -> Optional[str]:
    """None = not a follow-up → the normal fresh path. Otherwise the reply
    ("" = handled). Never raises (any error → None = today's behaviour)."""
    try:
        if cleared_clarification is None:
            cleared_clarification = _cleared.get()
            _cleared.set(None)
        root = root_override
        if not root and cleared_clarification is not None:
            a = _data(cleared_clarification).get("anchor") or {}
            root = str(a.get("root") or cleared_clarification.get("thread_ts") or "")
        root = root or thread_root(channel)
        if not root or not enabled(tenant_id) or _project_thread(tenant_id, channel, chat_id, root):
            return None
        parent = (parent_finder or find_parent)(tenant_id, phone, channel, chat_id, root)
        if not parent:
            return None
        if cleared_clarification is not None:
            kind, why = ("new", "new_phrase") if _NEW.search(text or "") else ("followup", "clarified")
        else:
            kind, why = await decide(text, parent, llm=llm)
        log.info("thread_followup_route", tenant_id=tenant_id, channel=channel, decision=kind,
                 why=why, parent=str(parent.get("id"))[:12],
                 parent_task=str(parent.get("task_number") or ""))
        if kind == "new":
            return None
        if kind == "ack":
            return await _ack(phone, channel, chat_id)
        import asyncio  # noqa: PLC0415
        prs = (pr_finder or parent_prs)(parent)
        states = {}
        for p in prs:
            states[p["pr_url"]] = await asyncio.to_thread(state_of or pr_state, p["pr_url"])
        fu = build_context(parent, prs, states)
        fu["reply_text"] = __import__("v2.owner_words", fromlist=["keep"]).keep(text, 2000)
        token = _pending.set(fu)
        try:
            return await orch._handle_new_message(
                phone, augment_text(text, parent, fu), channel, chat_id, tenant_id, workspace_id)
        finally:
            _pending.reset(token)
    except Exception as e:  # noqa: BLE001
        log.warning("thread_followup_route_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return None


def stamp_new_session(session_id: str) -> None:
    """_handle_new_message: persist the pending follow-up on the new session."""
    fu = _pending.get()
    if not (fu and session_id):
        return
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        session_manager.update(session_id, data={"followup": fu})
        log.info("followup_session_stamped", sid=session_id[:12],
                 parent=str(fu.get("parent_session_id"))[:12], mode=fu.get("mode"))
    except Exception as e:  # noqa: BLE001
        log.warning("followup_stamp_failed", error=str(e)[:200])


__all__ = ["enabled", "classify_reply", "decide", "find_parent", "parent_prs",
           "pr_state", "build_context", "augment_text", "maybe_route", "stamp_new_session",
           "same_pr_branch", "same_pr_branch_for_sid", "same_pr_target", "linked_title",
           "linked_body", "is_same_pr_spec", "runner_branch", "before_pr_open", "mark_cleared", "on_same_pr_updated", "bind_reply_to", "current",
           "of_session", "keyfix_enabled", "project_for_pr", "project_repos", "repo_of_pr", "same_pr_branches"]
