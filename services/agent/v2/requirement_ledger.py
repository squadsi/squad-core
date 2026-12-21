"""v2/requirement_ledger.py — the owner's STANDING requirements on a topic reach
spec_gen for every follow-up and every new spec on that topic
.

Live case 2026-11-03 14:13 (Example, S-QG5T7E): the owner asked for the raw AI
output of ai-draft. Two days earlier (S-E42XKV) he had required that the Super
Agent course-content prompt be HIS Arabic file, verbatim, and on 10-22
(S-5F74JF) that Super Agent be the only place AI is called. Prior-attempts
retrieval is lexical on the request text (S-E42XKV scored 0.041 against the
0.08 pre-filter) and its block carries titles/intents only, so spec_gen never
saw either constraint: superagent#40 shipped a 2-line English prompt that
bypassed the owner's file, and the follow-ups went into v1. Replay: the same
Sonnet kept both constraints once a 4-line ledger was in the prompt.

The ledger = for the components (projects) this request is about, the owner's
OWN earlier words that state a constraint (only / must / exactly / verbatim /
not in X / بس / لازم / بالضبط / وليس …), his revise corrections, and the
acceptance criteria the approved spec promised — selected by component +
topic, NOT by text similarity, and always including the linked thread
(same session, follow-up parent). Rendered in a protected
STANDING_REQUIREMENTS span (owner_words.fit never cuts it).

Additive only: reads specs/todos/v2_sessions; writes nothing. Never raises.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.requirement_ledger")

_OFF = {"0", "false", "no", "off"}
SESSION_KEY = "requirement_ledger"
END_MARK = "[end of follow-up context]"
HEAD = (
    "STANDING REQUIREMENTS — the owner's own earlier constraints on this same topic / these same "
    "components (Squad's records, his words verbatim). They are STILL IN FORCE unless the owner's NEW "
    "message explicitly changes them. Every todo and every acceptance criterion must respect them — e.g. "
    "a text he gave verbatim stays verbatim and in his language; work goes into the component he named. "
    "If the new message really conflicts with one, follow the new message and say which one in reasoning.")

_CONSTRAINT_RE = re.compile(
    r"\b(only|must|always|never|verbatim|exactly|as[- ]is|word for word|don'?t|do not|should be|"
    r"shouldn'?t|instead of|not any other|not in|rather than|keep the|same as)\b"
    r"|فقط|(^|\s)بس\s|لازم|يجب|دائما|دايما|أبدا|ابدا|ممنوع|بالضبط|حرفي|بالحرف|متل ما|مثل ما|زي ما|"
    r"لا تغير|ما تغير|ولا تغير|وليس|مش ب|مو ب|ما بدي|لا اريد|لا أريد|خلي|يكون من|تكون من",
    re.I)
# a STANDING requirement (verbatim / only / never / not in X) outranks a one-off preference
_STRONG_RE = re.compile(
    r"(only|must|always|never|verbatim|exactly|word for word|as[- ]is|not any other|should be from)"
    r"|فقط|لازم|يجب|دائما|دايما|أبدا|ابدا|ممنوع|بالضبط|حرفي|بالحرف|لا تغير|ما تغير|ولا تغير|وليس|"
    r"متل ما|مثل ما|زي ما", re.I)
_CONCEPTS = {
    "ai": r"\bai\b|\bllm\b|prompt|برومت|برومبت|موجّه|الموجه|الذكاء|ذكاء اصطناعي|\bgpt|claude|bedrock|"
          r"\bmodels?\b|نموذج|توليد|generat|ai-draft|super ?agent|سوبر ?اجنت|completion|structured",
    "auth": r"login|otp|token|auth|sign ?in|تسجيل الدخول|صلاحي",
    "deploy": r"deploy|ebs|\balb\b|ssl|443|ci ?cd|pipeline|workflow|github action|docker|نشر",
    "ui": r"\bui\b|ux|design|tailwind|logo|colou?r|تصميم|الهوية|واجهة|شاشة",
    "payment": r"payment|checkout|stripe|invoice|دفع|شراء|فاتورة",
    "funnel": r"funnel|فانل|step|خطو",
    "notify": r"notif|email|whatsapp|sms|اشعار|إشعار",
    "report": r"report|dashboard|تقرير|تقارير|داشبورد",
}
_CONCEPT_RE = {k: re.compile(v, re.I) for k, v in _CONCEPTS.items()}
_CUT_MARKERS = ("## Files attached by the user", "--- LINKED APP PAGE", "Saved copy:")
_SKIP_STATES = frozenset({"cancelled", "expired", "generation_failed"})
# only a spec the owner APPROVED carries "approved acceptance" (a draft being revised does not)
_AC_STATES = frozenset({"approved", "executing", "completed", "completed_unverified", "partial_success",
                        "merged", "verified_done", "failed"})


def enabled() -> bool:
    return True


def window_days() -> int:
    try:
        return max(1, int(os.getenv("SQ_REQUIREMENT_LEDGER_DAYS", "30") or 30))
    except ValueError as e:
        _log.warning("requirement_ledger.bad_env", error=type(e).__name__)
        return 30


def max_items() -> int:
    return 8


# ── pure helpers ─────────────────────────────────────────────────────────
def own_text(text: Any) -> str:
    """The owner's own words of a stored request: follow-up wrapper, quoted lines,
    attached-file contents and linked-page notes removed."""
    from v2.prior_attempts import own_words  # noqa: PLC0415
    t = own_words(text)
    for m in _CUT_MARKERS:
        i = t.find(m)
        if i >= 0:
            t = t[:i]
    return t.strip()


def constraint_lines(text: str) -> list:
    out = []
    for raw in re.split(r"[\n\r]+|(?<=[.!؟?])\s+", text or ""):
        s = raw.strip(" -•*\t")
        if len(s) >= 6 and _CONSTRAINT_RE.search(s):
            out.append(s[:400])
    return out[:4]


def concepts(text: str) -> set:
    return {k for k, rx in _CONCEPT_RE.items() if rx.search(text or "")}


def _acs(spec: dict) -> list:
    ac = spec.get("acceptance_criteria")
    if isinstance(ac, str):
        try:
            import json  # noqa: PLC0415
            ac = json.loads(ac)
        except ValueError as e:
            _log.debug("requirement_ledger.ac_not_json", error=type(e).__name__)
            ac = [ac]
    out = []
    for a in ac or []:
        if isinstance(a, dict):
            a = a.get("criterion") or a.get("text") or ""
        a = str(a or "").strip()
        if a:
            out.append(a[:260])
    return out[:3]


def _ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError) as e:
        _log.debug("requirement_ledger.bad_ts", error=type(e).__name__)
        return None


def select(message: str, rows: list, *, project_ids: Any = (), linked_spec_ids: Any = (),
           linked_sessions: Any = (), now: Optional[datetime] = None, limit: Optional[int] = None,
           shown_spec_ids: Any = ()) -> list:
    """PURE. rows = prior specs (id, ref_code, session_id, user_message, reopen_feedback,
    acceptance_criteria, state, created_at, project_ids). Returns ledger entries
    (dicts), linked first, then same-topic by score."""
    from v2 import text_sim as ts  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    limit = limit or max_items()
    pids, lspec, lsess = set(project_ids or ()), set(linked_spec_ids or ()), set(linked_sessions or ())
    msg = own_text(message) or (message or "")
    cur_c = concepts(msg)
    linked, topic = [], []
    for r in rows or []:
        state = str(r.get("state") or "")
        if state in _SKIP_STATES:
            continue
        c = _ts(r.get("created_at"))
        if c is None or c > now or (now - c).days > window_days():
            continue
        words = own_text(r.get("user_message"))
        corr = str(r.get("reopen_feedback") or "").strip()
        cons = constraint_lines(words)
        is_linked = r.get("id") in lspec or (r.get("session_id") and r.get("session_id") in lsess)
        acs = _acs(r) if state in _AC_STATES else []
        e = {"spec_id": r.get("id"), "ref": r.get("ref_code") or str(r.get("id") or "")[:12],
             "at": c.strftime("%Y-%m-%d"), "state": state, "said": cons, "correction": corr[:600],
             "acs": acs, "why": "linked" if is_linked else "same_topic", "score": 0.0,
             "request": words[:300]}
        if is_linked:
            if cons or corr or acs:
                linked.append(e)
            continue
        if not (cons or corr):
            continue
        rp = set(r.get("project_ids") or ())
        if pids and not (rp & pids):
            continue
        rc = concepts(words + " " + corr)
        sim = ts.similarity(msg, words) if msg and words else 0.0
        if not (cur_c & rc) and sim < 0.12:
            continue
        jac = len(cur_c & rc) / max(1, len(cur_c | rc))
        rec = max(0.0, 1.0 - (now - c).days / max(1, window_days()))
        strong = any(_STRONG_RE.search(s) for s in cons) or bool(corr)
        shown = r.get("id") in set(shown_spec_ids or ())       # already in PRIOR_ATTEMPTS (with its ACs)
        e["score"] = round(0.45 * sim + 0.3 * jac + 0.15 * rec + (0.1 if corr else 0.0)
                           + (0.3 if strong else 0.0) - (0.15 if shown else 0.0), 3)
        e["_words"] = words
        topic.append(e)
    topic.sort(key=lambda x: (-x["score"], x["at"]))
    # near-duplicate requests (the same ask re-sent) → keep the newest wording only
    kept: list = []
    for e in sorted(topic, key=lambda x: x["at"], reverse=True):
        if any(ts.similarity(e["_words"], k["_words"]) >= 0.6 for k in kept):
            continue
        kept.append(e)
    topic = sorted(kept, key=lambda x: (-x["score"], x["at"]))
    for e in topic:
        e.pop("_words", None)
    out = linked[:limit] + topic[:max(0, limit - len(linked[:limit]))]
    return out


def render(entries: list, *, max_chars: int = 5000) -> str:
    from v2.owner_words import REQ_CLOSE, REQ_OPEN  # noqa: PLC0415
    if not entries:
        return ""
    lines = [HEAD]
    for e in entries:
        lines.append(f"- {e['ref']} ({e['at']}, {e['state']}{', same thread' if e['why'] == 'linked' else ''}):")
        if e.get("said"):
            lines.append("  owner said: " + " | ".join(f"«{s}»" for s in e["said"]))
        elif e.get("request"):
            lines.append(f"  owner asked: «{e['request']}»")
        if e.get("correction"):
            lines.append(f"  owner corrected: «{e['correction']}»")
        if e.get("acs"):
            lines.append("  approved acceptance: " + " | ".join(f"«{a}»" for a in e["acs"]))
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars - 40] + "\n  (older entries omitted)"
    return f"{REQ_OPEN}\n{body}\n{REQ_CLOSE}"


# ── I/O ──────────────────────────────────────────────────────────────────
def fetch_rows(tenant_id: str, *, exclude_session: str = "", as_of: Any = None, limit: int = 300) -> list:
    """Tenant-scoped (explicit WHERE) read of the last window_days() specs + their
    todo projects. Never raises."""
    if not tenant_id:
        return []
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT s.id, s.ref_code, s.session_id, s.user_message, s.reopen_feedback, "
                "s.acceptance_criteria, s.state, s.created_at, "
                "(SELECT array_agg(DISTINCT p) FROM todos t, "
                " jsonb_array_elements_text(COALESCE(t.project_ids, '[]'::jsonb)) p "
                " WHERE t.spec_id = s.id) AS project_ids "
                "FROM specs s WHERE s.tenant_id = %s AND s.initiative_id IS NULL "
                "AND s.created_at < COALESCE(%s::timestamptz, now()) "
                "AND s.created_at > COALESCE(%s::timestamptz, now()) - make_interval(days => %s) "
                "ORDER BY s.created_at DESC LIMIT %s",
                (tenant_id, as_of, as_of, window_days(), limit))
            rows = [dict(r) for r in (cur.fetchall() or [])]
        return [r for r in rows if not exclude_session or r.get("session_id") != exclude_session
                or r.get("reopen_feedback")]
    except Exception as e:  # noqa: BLE001
        _log.warning("requirement_ledger.fetch_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return []


def topic_projects(discovery: Optional[dict], message: str, projects: list) -> set:
    """Components this request is about: discovery's affected projects + the prior
    attempts' PR projects + projects the message names."""
    d = discovery if isinstance(discovery, dict) else {}
    out = {str(p) for p in (d.get("discovery_affected_project_ids") or []) if str(p).strip()}
    pa = d.get("discovery_prior_attempts") if isinstance(d.get("discovery_prior_attempts"), dict) else {}
    for a in pa.get("attempts") or []:
        for pr in (a or {}).get("prs") or []:
            if (pr or {}).get("project_id"):
                out.add(str(pr["project_id"]))
    low = (message or "").lower()
    for p in projects or []:
        name = str((p or {}).get("name") or "").strip().lower()
        if len(name) >= 4 and name in low:
            out.add(str(p.get("id")))
    return out


def linked_ids(session: Optional[dict]) -> tuple:
    """(spec ids, session ids) of the thread this request belongs to."""
    d = (session or {}).get("data") if isinstance(session, dict) else None
    d = d if isinstance(d, dict) else {}
    specs, sess = set(), set()
    fu = d.get("followup") if isinstance(d.get("followup"), dict) else {}
    if fu.get("parent_spec_id"):
        specs.add(str(fu["parent_spec_id"]))
    if fu.get("parent_session_id"):
        sess.add(str(fu["parent_session_id"]))
    fo = d.get("discovery_followup_of") if isinstance(d.get("discovery_followup_of"), dict) else {}
    if fo.get("spec_id"):
        specs.add(str(fo["spec_id"]))
    if (session or {}).get("id"):
        sess.add(str(session["id"]))
    return specs, sess


def block_for_spec_gen(*, tenant_id: str, session_id: str, message: str, discovery: Optional[dict],
                       projects: list, fetch: Optional[Callable] = None,
                       session: Optional[dict] = None, as_of: Any = None) -> str:
    """The rendered STANDING_REQUIREMENTS block ('' = none / flag off). Never raises."""
    if not tenant_id:
        return ""
    try:
        if session is None and session_id:
            try:
                import db as _db  # noqa: PLC0415
                session = _db.get_v2_session_by_id(session_id)
            except Exception as e:  # noqa: BLE001
                _log.debug("requirement_ledger.session_failed", error=type(e).__name__)
        lspec, lsess = linked_ids(session if isinstance(session, dict) else {"id": session_id})
        rows = (fetch or fetch_rows)(tenant_id, exclude_session="", as_of=as_of)
        pa = (discovery or {}).get("discovery_prior_attempts") if isinstance(discovery, dict) else None
        shown = {str((a or {}).get("spec_id")) for a in ((pa or {}).get("attempts") or [])}
        entries = select(message, rows, project_ids=topic_projects(discovery, message, projects),
                         linked_spec_ids=lspec, linked_sessions=lsess, shown_spec_ids=shown,
                         now=_ts(as_of) if as_of else None)
        block = render(entries)
        _log.info("requirement_ledger.built", sid=(session_id or "")[:12], n=len(entries),
                  refs=[e["ref"] for e in entries][:8], chars=len(block))
        return block
    except Exception as e:  # noqa: BLE001
        _log.warning("requirement_ledger.build_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return ""


def parent_acs(spec_id: str, *, fetch_one: Optional[Callable] = None) -> list:
    if not spec_id:
        return []
    try:
        if fetch_one is None:
            import db  # noqa: PLC0415
            fetch_one = db.fetch_one
        s = fetch_one("SELECT acceptance_criteria, reopen_feedback FROM specs WHERE id = %s", (spec_id,)) or {}
        out = _acs(dict(s))
        if s.get("reopen_feedback"):
            out.append("owner corrected: " + str(s["reopen_feedback"])[:600])
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("requirement_ledger.parent_acs_failed", error=type(e).__name__)
        return []


def followup_text(text: str, parent: dict, fu: dict, *, how: dict, mark: str, parent_text: str,
                  fetch_one: Optional[Callable] = None) -> str:
    """thread_followup.augment_text when owner-words-first is on: the reply FIRST
    and whole, then the parent request, what its spec promised, its PRs, and a
    where-to-work rule that does not pin the work to the open PR's repo."""
    from v2.owner_words import wrap  # noqa: PLC0415
    lines = [f"[Follow-up of request #{fu.get('parent_task_number') or '?'} — same thread]",
             mark, wrap(text), "",
             "Original request (context):", parent_text or "(not available)"]
    acs = parent_acs(str(fu.get("parent_spec_id") or ""), fetch_one=fetch_one)
    if acs:
        lines += ["What that request's approved spec required:"] + [f"- {a}" for a in acs]
    lines += ["", "Pull requests of that request:"]
    for p in (fu.get("prs") or {}).values():
        lines.append(f"- {p['pr_url']} (branch {p.get('branch') or '?'}): {how[p['mode']]}")
    lines += ["", "WHERE TO WORK: the PRs above only show where the earlier work lives. If the reply or the "
              "owner's standing requirements name a different component / repo / service, do the work THERE "
              "(a new change on that repo) — do not force it into the open PR's repo.", END_MARK]
    return "\n".join(lines)
