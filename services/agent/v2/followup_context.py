"""v2/followup_context.py — plan a request from its GOAL when it follows an earlier change (sa-fixes2, Alex 2026-12-14
«اي» on NEW-MODE-SCORECARD.md §5.3).

The Acme video-upload chain (A spec_135a91a1 → B spec_150349b6 → C spec_6b0bb9d8 → D spec_776e0e64): one owner
came back three times because the previous result did not work for him in practice. Every round was planned from the
literal message alone: no round saw what the previous PR changed or tested «a real 16 MB lecture video end to end»;
D («رفع فيديو عن طريق mcp الى بنك الملفات لا يعمل | اريد فحص كامل») got no question and no evidence step, and its
agent named two causes that cannot explain a 16 MB failure. A's planner invented «MCP_JWKS_URL caused a previous
failure»; F's planner promised «read the deployed runtime config» — and that step was marked done.

intake-followup-context (default on; env > feature_flags row (per tenant) > on; "off" = before), all tenants:
  * link(): the request follows an earlier spec when it is a reply in that request's thread (thread_followup parent),
    or it comes from the SAME requester inside FOLLOW_WINDOW_H, the earlier spec shipped a PR, shares a project (when
    known) and its topic overlaps (tenant-IDF weighted tokens of the requester's own words vs. the earlier request,
    intent, criteria and changed files — template words like «investigate / fix / endpoint» do not count);
  * spec generation gets, at the very top: the earlier request + its PRs + the requester's complaint (verbatim) and
    the rule to plan from the goal; the spec gets one more acceptance criterion: the reported scenario works end to
    end; the single-agent session gets the earlier session's diff (or the PR patches) and the complaint;
  * vague(): «لا يعمل / ما بيشتغل / not working» with no error text → evidence first (reproduce / read logs in the repo
    before naming a cause; an unproven cause is «محتمل»), or ONE clarifying question when nothing at all can show how
    it fails (confidence < 0.5 + one question = the existing clarification path);
  * every spec: no invented premises (no «a previous attempt failed because …», no deployed values, no server logs
    unless written in the request / the earlier change / the code) — invented_premises() flags them; a step that needs
    the live server, its logs, the production database or deployed configuration is worded as a manual step (todo_check
    never accepts it as done; the owner final lists it under «يحتاج تنفيذ يدوي»).
PURE helpers + small DB/GitHub reads; never raises into intake.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2 import text_sim as ts

_log = get_logger("squadcode.followup_context")

KEY = "followup_context"
_OFF = ("0", "off", "false", "no")
FOLLOW_WINDOW_H = 7 * 24
MIN_SCORE = 0.5          # share of the requester's topic words (capped at CAP) the earlier spec is about
MIN_SHARED = 3
CAP = 12
DIFF_CHARS = 9000
_DONE_STATES = ("completed", "completed_unverified", "partial_success", "approved", "executing", "failed")
# words of request TEMPLATES and generic asks — they say nothing about the topic (Example's «Confirmed issue /
# Required investigation / Inspect the backend implementation» frame is shared by unrelated bugs)
_GENERIC = frozenset(ts.tokens(
    "investigate investigation fix fixed fixing issue issues confirmed required require inspect inspection "
    "implementation implement backend frontend endpoint endpoints request requests response responses check checks "
    "expected actual result results return returns returned api error errors problem bug please make sure determine "
    "whether current currently existing exist instead correct correctly behavior behaviour value values data "
    "screen page field fields user users company work works working test tests code change changes update updated "
    "اريد عايز بدي ابغى نريد يرجى الرجاء طريق بشكل صحيح كامل فحص عمليه العمليه اكمال تعديل اصلاح مشكله المشكله "
    "خطا يعمل تعمل يشتغل شغال عند حتى الان الآن كيف ليش لماذا both keep regression unchanged"))
_VAGUE_RX = re.compile(
    r"(لا\s*يعمل|لا\s*تعمل|لم\s*يعمل|ما\s*(?:بي|عم\s*ي)?شتغل|ما\s*اشتغل|مش\s*شغال|مو\s*شغال|ما\s*زبط|"
    r"ما\s*ضبط|خربان|فحص\s*كامل|not\s+working|doesn'?t\s+work|does\s+not\s+work|didn'?t\s+work|broken|"
    r"full\s+check)", re.I)
_SPECIFIC_RX = re.compile(
    r"(\b[1-5]\d\d\b|https?://|`|\"[^\"]{6,}\"|«[^»]{6,}»|\b\w+(?:Error|Exception)\b|traceback|stack\s*trace|"
    r"error\s*(?:message|code)|رسال[ةه]\s*(?:ال)?خط|الخطأ\s*(?:هو|كان|:)|يظهر\s*(?:لي|خطأ)|بيطلع\s*(?:لي|خطأ)|"
    r"/[a-z0-9_-]+/[a-z0-9_{}-]+|\b\d+(?:\.\d+)?\s*(?:mb|gb|kb|ميغا|ميجا|جيجا)|screenshot|سكرين)", re.I)
_PREMISE_RX = re.compile(
    r"(previous\s+(?:attempt|failure|fix|run)|caused\s+(?:the|a)\s+(?:previous|earlier)|earlier\s+failure|"
    r"(?:الفشل|المحاولة|الإصلاح|الاصلاح)\s+(?:السابق|السابقة)|(?:تسبب|سبب)\s*(?:في)?\s*(?:ال)?فشل\s*(?:سابق|السابق)|"
    r"كان\s+سبب\s+(?:ال)?فشل)", re.I)
_ACCESS_RX = re.compile(
    r"(deployed\s+(?:config|configuration|settings|env|environment|value)|runtime\s+(?:config|value|setting)|"
    r"production\s+(?:log|database|db|server|config|env)|prod\s+(?:log|db|database)|server\s+logs?|"
    r"(?:read|check|inspect|review|collect|pull)\s+(?:the\s+)?(?:live|server|application|app|container|cloudwatch|"
    r"nginx|iis|error)\s+logs?|cloudwatch|ssh\s+(?:in|into|to)|on\s+the\s+(?:live|production)\s+server|"
    r"سجلات\s+(?:ال)?(?:خادم|سيرفر|إنتاج|انتاج|تشغيل)|لوغ(?:ات)?\s+(?:ال)?سيرفر|(?:ال)?إعدادات\s+(?:ال)?منشورة|"
    r"(?:ال)?اعدادات\s+(?:ال)?منشوره|بيئة\s+(?:ال)?إنتاج|بيئه\s+(?:ال)?انتاج|قاعدة\s+بيانات\s+(?:ال)?إنتاج|"
    r"على\s+(?:ال)?سيرفر\s+(?:ال)?(?:حي|فعلي|إنتاج))", re.I)


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── PURE ─────────────────────────────────────────────────────────────────────────────────────────────────────
def own(text: Any) -> str:
    """The requester's own words (the thread follow-up wrapper / quoted lines removed)."""
    try:
        from v2.prior_attempts import own_words  # noqa: PLC0415
        return own_words(text) or str(text or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_context.own_words_failed", error=type(e).__name__)
        return str(text or "")


def topic(text: str) -> set:
    return {t for t in ts.tokens(text) if t not in _GENERIC}


def vague(text: str) -> bool:
    """PURE. «it does not work» with nothing that says HOW (no error text, status code, path, size, quote)."""
    t = own(text)
    return bool(_VAGUE_RX.search(t)) and not _SPECIFIC_RX.search(t)


def invented_premises(todos: Any, ctx: Optional[dict] = None) -> list:
    """PURE. The plan steps that state a past failure / cause nobody recorded (no earlier change in ctx)."""
    if ctx and ctx.get("spec_id"):
        return []
    out = []
    for i, t in enumerate(todos or []):
        if not isinstance(t, dict):
            continue
        txt = " ".join(str(t.get(k) or "") for k in ("title", "description", "done_when", "why"))
        if _PREMISE_RX.search(txt):
            out.append({"idx": i, "title": str(t.get("title") or "")[:160]})
    return out


def needs_access(text: str) -> bool:
    """PURE. A step / claim that needs the live server, its logs, the production database or deployed config."""
    return bool(_ACCESS_RX.search(str(text or "")))


def _parse_ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError) as e:
        _log.debug("followup_context.bad_ts", error=type(e).__name__)
        return None


def _an(p: dict) -> dict:
    a = (p or {}).get("analysis")
    return a if isinstance(a, dict) else {}


def prior_prs(p: dict) -> list:
    """[{url, project_id}] the earlier spec shipped (success-gate record)."""
    g = _an(p).get("success_gate") if isinstance(_an(p).get("success_gate"), dict) else {}
    out = [{"url": str(x.get("url")), "project_id": str(x.get("project_id") or "")}
           for x in g.get("prs") or [] if isinstance(x, dict) and x.get("url")]
    if not out:
        st = _an(p).get("final_nowait") if isinstance(_an(p).get("final_nowait"), dict) else {}
        out = [{"url": str(u), "project_id": ""} for u in st.get("prs") or [] if u]
    return out


def _files(p: dict) -> list:
    rng = _an(p).get("sa_diff_ranges")
    out: list = []
    if isinstance(rng, dict):
        for _repo, files in rng.items():
            if isinstance(files, dict):
                out += [str(f) for f in files]
    return out[:40]


def bundle(p: dict) -> str:
    """The earlier spec's TOPIC: what Squad understood and did — intent, criteria, plan step titles, changed files.
    Never its raw request text: request templates («Confirmed issue / Required investigation / Constraints …») are
    shared by unrelated requests of the same requester (E/F)."""
    ac = p.get("acceptance_criteria")
    acs = " ".join(str(c.get("criterion") or c.get("text") or "") if isinstance(c, dict) else str(c)
                   for c in (ac if isinstance(ac, list) else []))
    files = " ".join(re.sub(r"[/_.\-]+", " ", f) for f in _files(p))
    return " ".join([str(_an(p).get("intent") or ""), acs, str(p.get("todo_titles") or ""), files])


def score(new_tokens: set, prior_tokens: set) -> float:
    """PURE. How much of the requester's topic the earlier spec was about: shared words / min(own words, CAP)."""
    shared = new_tokens & prior_tokens
    if len(shared) < MIN_SHARED or not new_tokens:
        return 0.0
    return round(len(shared) / min(len(new_tokens), CAP), 3)


def link(text: str, priors: list, *, requester: str = "", now: Optional[datetime] = None,
         project_ids: Optional[list] = None, thread_parent_session: str = "") -> Optional[dict]:
    """PURE. The earlier spec this request follows (None = a new topic). priors = specs rows (newest first or not)."""
    now = now or datetime.now(timezone.utc)
    pool = []
    for p in priors or []:
        if thread_parent_session and str(p.get("session_id") or "") == thread_parent_session:
            return {**p, "_score": 1.0, "_why": "thread"}
        c = _parse_ts(p.get("created_at"))
        if c is None or c >= now or (now - c).total_seconds() > FOLLOW_WINDOW_H * 3600:
            continue
        if requester and str(p.get("phone") or p.get("requester") or "") != requester:
            continue
        if str(p.get("state") or "") not in _DONE_STATES or not prior_prs(p):
            continue
        pids = {x["project_id"] for x in prior_prs(p) if x["project_id"]}
        if project_ids and pids and not (pids & set(project_ids)):
            continue
        pool.append((c, p))
    if not pool:
        return None
    cur = topic(own(text))
    hits = [(c, score(cur, topic(bundle(p))), p) for c, p in pool]
    hits = [h for h in hits if h[1] >= MIN_SCORE]
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    c, s, p = hits[-1]          # the NEWEST related one: a follow-up answers the latest round
    return {**p, "_score": s, "_why": "same requester + topic",
            "_chain": [str(h[2].get("ref_code") or h[2].get("id") or "") for h in hits]}


def context_of(prior: dict, text: str) -> dict:
    """PURE. What the planner / agent / owner-facing criterion needs about the earlier spec."""
    return {"spec_id": str(prior.get("id") or ""), "ref": str(prior.get("ref_code") or ""),
            "created_at": str(prior.get("created_at") or "")[:16], "request": own(prior.get("user_message"))[:900],
            "intent": str(_an(prior).get("intent") or "")[:300], "prs": [x["url"] for x in prior_prs(prior)][:6],
            "complaint": own(text)[:1500], "score": prior.get("_score"), "why": prior.get("_why", ""),
            "chain": list(prior.get("_chain") or [])[:6], "vague": vague(text)}


def _ar(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def criterion(ctx: dict, lang_text: str = "") -> str:
    """PURE. The extra acceptance criterion: the scenario the requester reported works end to end."""
    from v2.owner_words import strip_internal  # noqa: PLC0415 — never Squad's own prompt text (pytest #14853 run 3)
    c = re.sub(r"\s+", " ", strip_internal(str(ctx.get("complaint") or ""))).strip()
    c = c if len(c) <= 220 else c[:220].rsplit(" ", 1)[0] + "…"
    if _ar(lang_text or c):
        return f"السيناريو الذي أبلغ عنه صاحب الطلب يعمل من البداية إلى النهاية دون خطأ: «{c}»"
    return f"The scenario the requester reported works end to end without an error: «{c}»"


def evidence_criterion(lang_text: str = "") -> str:
    if _ar(lang_text):
        return ("قبل تسمية أي سبب للعطل يُعاد إنتاجه أو يُثبت بدليل (اختبار أو سجل)، وكل سبب غير مثبت يُذكر "
                "على أنه «محتمل»")
    return ("Before any cause is named the failure is reproduced or shown with evidence (a test or a log); a cause "
            "that is not proven is labelled «probable»")


RULES = """## Planning rules (always)
- Plan from the GOAL the customer needs in practice, not only the literal words.
- Never state facts about the past or the runtime that are not written in the request, in the earlier change below or
  in the code you were shown: no «a previous attempt failed because …», no deployed configuration values, no server
  logs. A step may verify such a premise in the code, never assume it.
- A step that needs the live server, its logs, the production database or deployed configuration cannot be done by
  Squad: word it as a manual step for the owner (it is reported as «يحتاج تنفيذ يدوي», never as done)."""

VAGUE = """## The customer says it does not work, without an error
Do not name a cause you have not seen. Plan the FIRST step as evidence: reproduce the reported scenario with the
inputs the customer gave (sizes, clients, files — here or in the earlier request), read the code path end to end and
any logs kept in the repositories; a cause that is not proven is written as «محتمل» (probable). If neither the earlier
change nor the code can show how it fails, set confidence below 0.5 and put ONE concrete question in `reasoning`
(the exact error message, the file size, and which client was used) instead of guessing."""


def prompt_block(ctx: Optional[dict], text: str = "") -> str:
    """PURE. The block at the very top of the spec-generation prompt."""
    parts = []
    if ctx and ctx.get("spec_id"):
        prs = ", ".join(ctx.get("prs") or []) or "-"
        parts.append(
            "## FOLLOW-UP OF AN EARLIER CHANGE (read this first)\n"
            f"This request follows {ctx.get('ref') or ctx['spec_id']} ({ctx.get('created_at')}), which shipped: {prs}.\n"
            + (f"Earlier rounds on the same topic: {', '.join(ctx['chain'][:-1])}.\n" if len(ctx.get("chain") or []) > 1
               else "")
            + f"What was asked then:\n<<<\n{ctx.get('request')}\n>>>\n"
            f"What the requester says now (their complaint, verbatim):\n<<<\n{ctx.get('complaint')}\n>>>\n"
            "The earlier change did not give the requester what they need in practice. Find why it does not serve the "
            "reported scenario and plan the fix for THAT scenario end to end (the real inputs the requester named in "
            "either message). Add an acceptance criterion that the reported scenario works end to end.")
    if (ctx or {}).get("vague") or (not ctx and vague(text)):
        parts.append(VAGUE)
    parts.append(RULES)
    return "\n\n".join(parts)


def agent_block(ctx: Optional[dict], diff: str = "", text: str = "") -> str:
    """PURE. The single-agent task context: the earlier change's diff + the complaint + the evidence rule."""
    parts = []
    if ctx and ctx.get("spec_id"):
        d = str(diff or "")
        d = d if len(d) <= DIFF_CHARS else d[:DIFF_CHARS] + "\n… (diff clipped)"
        parts.append(
            f"## This request follows an earlier change ({ctx.get('ref') or ctx['spec_id']}: "
            f"{', '.join(ctx.get('prs') or []) or '-'})\n"
            f"The requester's complaint now (verbatim):\n<<<\n{ctx.get('complaint')}\n>>>\n"
            "Start from what the earlier change did (below) and make the reported scenario work end to end — the "
            "acceptance criteria include it."
            + (f"\nThe earlier change (diff):\n```diff\n{d}\n```" if d.strip() else ""))
    if (ctx or {}).get("vague") or (not (ctx or {}).get("spec_id") and vague(text)):
        parts.append("## Evidence before a cause\nThe requester says it does not work without an error. Reproduce "
                     "the scenario (a test with the real inputs, or by running the code path) and read the logs kept "
                     "in the repositories before naming a cause; in your summary write any cause you could not prove "
                     "as «محتمل» (probable).")
    return "\n\n".join(parts)


# ── I/O ──────────────────────────────────────────────────────────────────────────────────────────────────────
_PRIORS_SQL = ("SELECT s.id, s.ref_code, s.session_id, s.phone, s.user_message, s.analysis, s.acceptance_criteria, "
               "s.state, s.created_at, (SELECT string_agg(COALESCE(t.data->>'title', t.description, ''), ' | ') "
               "FROM todos t WHERE t.spec_id = s.id) AS todo_titles "
               "FROM specs s WHERE s.tenant_id = %s AND s.phone = %s AND s.created_at > NOW() - INTERVAL '8 days' "
               "AND COALESCE(s.session_id, '') <> %s ORDER BY s.created_at DESC LIMIT 15")
_CACHE: dict = {}


def find(*, text: str, tenant_id: str, phone: str, session_id: str = "", project_ids: Optional[list] = None,
         thread_parent_session: str = "", fetch: Optional[Callable] = None) -> Optional[dict]:
    """The follow-up context of a new request (None = none / flag off). Cached per session. Never raises."""
    try:
        if not on(tenant_id) or not tenant_id or not phone:
            return None
        if session_id and session_id in _CACHE:
            return _CACHE[session_id]
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_all
        rows = fetch(_PRIORS_SQL, (tenant_id, phone, session_id or "")) or []
        p = link(text, [dict(r) for r in rows], requester=phone, project_ids=project_ids,
                 thread_parent_session=thread_parent_session)
        ctx = context_of(p, text) if p else ({"vague": True, "complaint": own(text)[:1500]} if vague(text) else None)
        if session_id:
            _CACHE[session_id] = ctx
            if len(_CACHE) > 500:
                _CACHE.pop(next(iter(_CACHE)))
        _log.info("followup_context.found", sid=(session_id or "")[:12], linked=bool(p),
                  prior=(ctx or {}).get("ref", ""), score=(ctx or {}).get("score"), vague=bool((ctx or {}).get("vague")))
        return ctx
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_context.find_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def _thread_parent(session_id: str) -> str:
    try:
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        fu = _tfu.current() or {}
        if not fu and session_id:
            import db  # noqa: PLC0415
            s = db.get_v2_session_by_id(session_id) or {}
            fu = ((s.get("data") or {}) if isinstance(s.get("data"), dict) else {}).get("followup") or {}
        return str((fu or {}).get("parent_session_id") or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_context.thread_parent_failed", error=type(e).__name__)
        return ""


def for_spec_gen(user_prompt: str, *, message: str, tenant_id: str, session_id: str, phone: str,
                 discovery: Optional[dict] = None) -> str:
    """spec_generator hook: the follow-up / evidence / no-invented-premise block at the very top. Never raises."""
    try:
        if not on(tenant_id):
            return user_prompt
        pids = list((discovery or {}).get("discovery_affected_project_ids") or []) if isinstance(discovery, dict) else []
        from v2.owner_words import request_of  # noqa: PLC0415 — a revised plan: the request, never the revise prompt
        message = request_of(message)
        ctx = find(text=message, tenant_id=tenant_id, phone=phone, session_id=session_id, project_ids=pids or None,
                   thread_parent_session=_thread_parent(session_id))
        return prompt_block(ctx, message) + "\n\n" + user_prompt
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_context.spec_gen_failed", error=type(e).__name__)
        return user_prompt


def _phone_of(session_id: str) -> str:
    try:
        import db  # noqa: PLC0415
        return str((db.get_v2_session_by_id(session_id) or {}).get("phone") or "") if session_id else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_context.phone_failed", error=type(e).__name__)
        return ""


def for_spec_gen_hints(user_prompt: str, discovery: Optional[dict], *, tenant_id: str, session_id: str) -> str:
    """memory_wiring.apply_spec_gen_hints hook (the request rides on the prompt-only discovery copy). Never raises."""
    d = discovery if isinstance(discovery, dict) else {}
    message = str(d.get("_sq_request") or d.get("discovery_message") or "")
    if not message or not on(tenant_id):
        return user_prompt
    return for_spec_gen(user_prompt, message=message, tenant_id=tenant_id, session_id=session_id,
                        phone=_phone_of(session_id), discovery=d)


def on_persist(*, session_id: str, tenant_id: str, phone: str, user_message: str, analysis: Optional[dict],
               acceptance_criteria: Optional[list], todos: Optional[list] = None) -> tuple:
    """persist_spec_bundle hook: the extra criteria + the context on the spec analysis. (analysis, criteria).
    Never raises."""
    try:
        if not on(tenant_id) or not user_message:
            return analysis, acceptance_criteria
        from v2.owner_words import request_of  # noqa: PLC0415
        user_message = request_of(user_message)      # a revised plan: the request, not the revise prompt
        pids = sorted({p for t in todos or [] if isinstance(t, dict) for p in (t.get("project_ids") or []) if p})
        ctx = find(text=user_message, tenant_id=tenant_id, phone=phone, session_id=session_id,
                   project_ids=pids or None, thread_parent_session=_thread_parent(session_id))
        an = dict(analysis or {})
        acs = list(acceptance_criteria or [])
        flagged = invented_premises(todos, ctx)
        if flagged:
            an["unverified_premises"] = flagged
            _log.warning("followup_context.invented_premise", sid=(session_id or "")[:12], n=len(flagged))
        if not ctx:
            return an, acs
        lang_text = " ".join(str(c) for c in acs[:2]) or user_message
        add = []
        if ctx.get("spec_id"):
            add.append(criterion(ctx, lang_text))
        if ctx.get("vague"):
            add.append(evidence_criterion(lang_text))
        for c in add:
            if c not in acs:
                acs.append(c)
        an[KEY] = {k: ctx.get(k) for k in ("spec_id", "ref", "created_at", "prs", "complaint", "score", "why",
                                           "chain", "vague", "request")}
        return an, acs
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_context.persist_failed", error=type(e).__name__)
        return analysis, acceptance_criteria


def prior_diff(spec_id: str, prs: Optional[list] = None, *, fetch_one: Optional[Callable] = None,
               http_get: Optional[Callable] = None) -> str:
    """The earlier change: its single-agent session diff (pipeline_events), else its PRs' patches. Never raises."""
    try:
        if fetch_one is None:
            import db  # noqa: PLC0415
            fetch_one = db.fetch_one
        row = fetch_one("SELECT detail->>'diff' AS diff FROM pipeline_events WHERE spec_id = %s AND kind = "
                        "'single_agent' AND stage = 'single_agent_on' ORDER BY ts DESC LIMIT 1", (spec_id,)) or {}
        if str(row.get("diff") or "").strip():
            return str(row["diff"])
        from v2.journey.self_repair import pr_added_lines  # noqa: PLC0415 — PR files via the repo token
        added = pr_added_lines([{"url": u} for u in prs or []], **({"http_get": http_get} if http_get else {}))
        return "\n".join(f"### {k} (added lines)\n{v}" for k, v in added.items() if v)
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_context.prior_diff_failed", error=type(e).__name__)
        return ""


def agent_context(spec: Optional[dict]) -> str:
    """on_mode hook: the agent's follow-up / evidence block for this spec ('' = none / flag off). Never raises."""
    try:
        if not on(str((spec or {}).get("tenant_id") or "")):
            return ""
        a = (spec or {}).get("analysis") if isinstance((spec or {}).get("analysis"), dict) else {}
        ctx = a.get(KEY) if isinstance(a.get(KEY), dict) else None
        diff = prior_diff(ctx["spec_id"], ctx.get("prs")) if ctx and ctx.get("spec_id") else ""
        return agent_block(ctx, diff, str((spec or {}).get("user_message") or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_context.agent_context_failed", error=type(e).__name__)
        return ""


__all__ = ["KEY", "RULES", "VAGUE", "agent_block", "agent_context", "bundle", "context_of", "criterion",
           "evidence_criterion", "find", "for_spec_gen", "for_spec_gen_hints", "invented_premises", "link", "needs_access", "on",
           "on_persist", "own", "prior_diff", "prior_prs", "prompt_block", "score", "topic", "vague"]
