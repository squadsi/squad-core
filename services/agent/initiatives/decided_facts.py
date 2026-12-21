"""initiatives/decided_facts.py — never ask what the project already decided.

Owner run 2026-10-31 (Alex, Acme «بدي فانلز متل ClickFunnels وGoHighLevel»,
ini_677e5dfb8a): "questions are repeating more than once". In 18 minutes of the
plan stage the SAME architecture topics came back on new cards after he had
answered them: data access #354 → #357 → #360, language #359 → #364, the
integration card #340 re-asked what the approved sheet already said (#332 order
of work, #330/#327 extend Backend V1 + Main App), and every re-ask withdrew the
plan draft and redrafted (4 drafts, 4 "drafting the plan now" messages).

Before an architecture / reuse / rule card (kickoff, plan, start checks) and a
Discovery product decision, the project's DECIDED FACTS are checked:

  * facts      every ACTIVE decision of the project that carries an answer —
               approved sheet items (charter_item), answered questions
               (architecture / discovery / any 'question:*' row), the approved
               brief, inventory corrections.
  * key        the same subject asked for another plan draft / round
               ('plan:356:data_access' = 'plan:352:data_access',
               'kickoff:329:integration' = 'plan:N:integration') — answered
               once = answered.
  * semantic   the card's proposal is already covered by decided facts
               (token coverage, Arabic-normalised; a cheap model judges the
               unclear middle band, SQ_DECIDED_FACTS_LLM=auto|on|off).

A hit is NOT shown: the question is recorded as decided from the earlier
decision (outcome keeps the earlier answer + its id, «✔️ محسوم سابقاً: …») and
the owner gets one short note instead of a card. Never raises — on any error
the question is asked as before (fail open = ask). decided-facts off
disables it.
"""
from __future__ import annotations

import os
import re
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

AUTO_BY = "squad:already_decided"
FACT_TYPES = ("charter_item", "technical_approach", "open_question", "scope_change",
              "inventory_correction", "inventory_focus")
STRONG = 0.85      # coverage that needs no judge
WEAK = 0.45        # below: never the same question
MIN_TOKENS = 3

_KEY_PREFIX = re.compile(r"^(?:(?:plan|kickoff|resume|plandiff):\d+:|start:)")
_AR_DIAC = re.compile(r"[\u064B-\u0652\u0640\u0670]")
_PUNCT = re.compile(r"[^\w#]+", re.U)     # «،» / «؟» / «؛» are not \w
_STOP = {
    "the", "a", "an", "to", "of", "in", "on", "and", "or", "is", "are", "be", "for", "with",
    "it", "its", "this", "that", "as", "by", "at", "from", "we", "you", "your", "our", "only",
    "what", "how", "which", "where", "will", "should", "do", "does", "not", "no",
    "في", "من", "علي", "عن", "الي", "و", "ثم", "او", "لا", "ما", "هو", "هي", "هذا", "هذه",
    "هاد", "مع", "كل", "فقط", "دون", "بدون", "ان", "اي", "قد", "لم", "لن", "كيف", "شو",
    "وين", "متي", "هل", "التي", "الذي", "عبر", "بعدين", "بس", "يكون", "تكون", "اول",
    "اولا", "القرار", "قرار", "توصيتي", "نعم",
}


def _norm_char(s: str) -> str:
    s = _AR_DIAC.sub("", s or "")
    return (s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه")
            .replace("ى", "ي").lower())


def tokens(text: str) -> set:
    """Content tokens of a text, Arabic-normalised (prefix ال / و dropped). PURE."""
    out = set()
    for w in _PUNCT.split(_norm_char(text)):
        w = w.strip("_")
        if not w:
            continue
        if w.startswith("#") and w[1:].isdigit():
            out.add(w)          # a decision reference stays exact ('#327')
            continue
        w = w.lstrip("#")
        if len(w) > 3 and w.startswith("و") and not w[1:2].isdigit():
            w = w[1:]           # «وMain» → «main», «والدورات» → «الدورات»
        if len(w) > 4 and w.startswith("ال"):
            w = w[2:]
        elif len(w) > 4 and w[:1] in ("ب", "ل") and w[1:3] == "ال":
            w = w[3:]           # «بالذكاء» → «ذكاء»
        if w in _STOP or len(w) < 2:
            continue
        out.add(w)
    return out


def coverage(text: str, fact: str) -> float:
    """Share of the text's content tokens that the fact also says. PURE."""
    a, b = tokens(text), tokens(fact)
    if len(a) < MIN_TOKENS:
        return 0.0
    return len(a & b) / len(a)


def norm_key(subject_key: str) -> str:
    """'plan:356:data_access' / 'kickoff:329:data_access' → 'data_access';
    'start:reuse_funnel' → 'reuse_funnel'. PURE."""
    return _KEY_PREFIX.sub("", str(subject_key or "")).strip()


def segments(text: str) -> list:
    """A proposal split into its statements (' · ', ';', new lines). PURE."""
    parts = re.split(r"\s+·\s+|[;؛\n]+", text or "")
    return [p.strip(" -•*") for p in parts if len(tokens(p)) >= MIN_TOKENS]


# ── facts ────────────────────────────────────────────────────────────────

def _answer_of(outcome: str) -> str:
    o = str(outcome or "")
    return o[len("answer: "):] if o.startswith("answer: ") else o


def fact_of(row: dict) -> Optional[dict]:
    """One decision_log row → a fact {id, kind, subject_kind, key, nkey, text,
    answer, accepted, question}, or None (nothing decided in it). PURE."""
    if (row or {}).get("status") != "active":
        return None
    dtype = row.get("decision_type") or ""
    snap = row.get("raci_snapshot") or {}
    snap = snap if isinstance(snap, dict) else {}
    title = str(row.get("title") or "")
    outcome = str(row.get("outcome") or "")
    src = str(row.get("source") or "")
    if dtype == "charter_item":
        text = title
    elif src.startswith("question:"):
        if not outcome.startswith("answer: "):
            return None
        arch = snap.get("arch") or {}
        q = snap.get("q") or {}
        disc = (snap.get("discovery") or {}).get("decision") or {}
        rec = str(arch.get("recommended") or "") or " / ".join(arch.get("texts") or [])
        ans = _answer_of(outcome)
        chosen = ""
        m = re.match(r"o(\d)\b", ans.strip())
        if disc and m:
            opts = disc.get("options") or []
            i = int(m.group(1)) - 1
            chosen = opts[i] if 0 <= i < len(opts) else ""
        body = rec or (q.get("ar") or q.get("en") or title)[:600]
        text = " ".join(x for x in (disc.get("question") or "", chosen, "" if disc else body,
                                    "" if len(ans) < 4 or m else ans) if x)
    elif dtype in ("scope_change", "inventory_correction", "inventory_focus"):
        text = title + (" — " + outcome if outcome and outcome != "approved" else "")
    else:
        return None
    if not text.strip():
        return None
    return {"id": int(row.get("id") or 0), "kind": dtype,
            "subject_kind": row.get("subject_kind") or "", "key": row.get("subject_key") or "",
            "nkey": norm_key(row.get("subject_key") or ""), "text": text[:1500],
            "answer": _answer_of(outcome)[:400], "outcome": outcome[:400],
            "accepted": snap.get("arch_accepted"), "question": src.startswith("question:"),
            "auto": bool(snap.get("already_decided"))}


def load(tenant_id: str, iid: str, *, exclude: int = 0) -> list:
    """Every decided fact of the project (oldest first). Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        rows = store._db().fetch_all(
            "SELECT id, decision_type, status, subject_kind, subject_key, title, outcome, "
            "source, raci_snapshot FROM decision_log WHERE tenant_id = %s AND "
            "initiative_id = %s AND status = 'active' AND decision_type = ANY(%s) "
            "AND id <> %s ORDER BY id",
            (tenant_id, iid, list(FACT_TYPES), int(exclude or 0))) or []
        out = []
        for r in rows:
            r = dict(r)
            r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
            f = fact_of(r)
            if f:
                out.append(f)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("decided_facts_load_failed", initiative_id=iid, error=str(e)[:200])
        return []


# ── match ────────────────────────────────────────────────────────────────

def _judge_mode() -> str:
    m = (os.getenv("SQ_DECIDED_FACTS_LLM") or "auto").strip().lower()
    if m == "auto":
        return "off" if os.getenv("SQUADCODE_ENV") == "test" else "on"
    return m


_JUDGE_SYSTEM = (
    "You check whether a QUESTION a software assistant is about to ask a project owner was "
    "ALREADY DECIDED by the owner. You get the question (with the assistant's proposal) and a "
    "numbered list of decisions the owner already made. Answer ONLY JSON: "
    "{\"decided\": true|false, \"fact\": <number or 0>, \"why\": \"<one short sentence>\"}. "
    "decided=true only when one decision settles the SAME choice the question asks, so asking "
    "again would be a repeat. A related topic, a broader goal, or a different detail (e.g. "
    "limits of an amount vs. which payment types exist) is NOT decided.")


def llm_judge(question: str, cands: list) -> dict:
    """The cheap model's verdict {decided, fact (id), why}. Raises on provider
    errors (the caller fails open = asks)."""
    import json  # noqa: PLC0415

    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    from security.secret_redactor import redact_text  # noqa: PLC0415
    lines = [f"{i + 1}. {c['text'][:500]}" for i, c in enumerate(cands)]
    msg = "QUESTION:\n" + question[:2000] + "\n\nDECIDED:\n" + "\n".join(lines)
    raw = quick_llm([{"role": "system", "content": _JUDGE_SYSTEM},
                     {"role": "user", "content": redact_text(msg)}],
                    task_type="metadata",
                    max_tokens=model_out_limit(_get_litellm_model("metadata")[0]), temperature=0)
    s = (raw or "").strip()
    a, b = s.find("{"), s.rfind("}")
    got = json.loads(s[a:b + 1]) if 0 <= a < b else {}
    n = int(got.get("fact") or 0)
    if not got.get("decided") or not 1 <= n <= len(cands):
        return {"decided": False}
    return {"decided": True, "fact": cands[n - 1]["id"], "why": str(got.get("why") or "")[:200]}


JUDGE_TIMEOUT_S = 12.0


def _judge_with_timeout(jd: Callable, text: str, cands: list) -> dict:
    import concurrent.futures as cfut  # noqa: PLC0415
    ex = cfut.ThreadPoolExecutor(max_workers=1)
    try:
        return ex.submit(jd, text, cands).result(timeout=JUDGE_TIMEOUT_S) or {}
    finally:
        ex.shutdown(wait=False)


def match(facts: list, *, subject_kind: str = "", subject_key: str = "", text: str = "",
          contradicts: bool = False, judge: Optional[Callable] = None) -> Optional[dict]:
    """The decided fact that already answers this question, or None. PURE when
    judge is injected (or the judge is off).

    1. key — an answered question with the same subject (another draft / round).
       A ⚠️ contradiction (the plan now says something DIFFERENT from that
       answer) is only skipped when its proposal says what the answer said.
    2. semantic — EVERY statement of the proposal is covered by a decided fact
       (≥ STRONG), or the judge confirms one of the best candidates."""
    nk = norm_key(subject_key)
    if nk and not nk.startswith(("dec:", "intent:")):
        same = [f for f in facts if f["question"] and f["nkey"] == nk
                and (not subject_kind or f["subject_kind"] == subject_kind)]
        for f in reversed(same):
            if not contradicts:
                return {**f, "via": "key"}
            if text and coverage(text, f["text"]) >= STRONG \
                    and coverage(f["text"], text) >= 0.6:
                return {**f, "via": "key+text"}
    if contradicts:
        return None     # a real contradiction of a decision is always asked
    src = [f for f in facts if not f.get("auto")]
    segs = segments(text)
    if not segs or not src:
        return None
    best = []
    for s in segs:      # «(القرار #327)» in a proposal is covered by decision #327
        sc, f = max(((coverage(s, f"{f['text']} #{f['id']}"), f) for f in src),
                    key=lambda x: x[0])
        best.append((sc, f))
    if all(sc >= STRONG for sc, _f in best):
        top = max(best, key=lambda x: x[0])[1]
        return {**top, "via": "text", "covered": sorted({f["id"] for _s, f in best})}
    if min(sc for sc, _f in best) < WEAK:
        return None
    jd = judge
    if jd is None and _judge_mode() == "on":
        jd = llm_judge
    if jd is None:
        return None
    cands = sorted(src, key=lambda f: -coverage(text, f["text"]))[:6]
    try:
        v = jd(text, cands) if judge is not None else _judge_with_timeout(jd, text, cands)
    except Exception as e:  # noqa: BLE001 — provider down → ask
        log.info("decided_facts_judge_failed", error=str(e)[:160])
        return None
    if not (v or {}).get("decided"):
        return None
    f = next((c for c in cands if c["id"] == v.get("fact")), None)
    return {**f, "via": "judge", "why": v.get("why") or ""} if f else None


def note_line(f: dict, lang: str) -> str:
    """«✔️ محسوم سابقاً: …» — what was decided. PURE."""
    txt = " ".join(str(f.get("text") or "").split())
    if len(txt) > 160:
        txt = txt[:160].rsplit(" ", 1)[0] + "…"
    if (lang or "en").startswith("ar"):
        return f"✔️ محسوم سابقاً: {txt}"
    return f"✔️ Already decided: {txt}"


def question_text(question: str, question_ar: str, snapshot_extra: dict) -> str:
    """What a card proposes / asks (the text compared with the facts). PURE."""
    arch = (snapshot_extra or {}).get("arch") or {}
    rec = str(arch.get("recommended") or "") or " · ".join(arch.get("texts") or [])
    return rec or question_ar or question or ""


# ── writes ───────────────────────────────────────────────────────────────

def auto_decide(tenant_id: str, iid: str, did: int, f: dict, lang: str) -> bool:
    """Record question #did as decided by the earlier fact (no card, no timer,
    no follow-up). Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        from security.secret_redactor import redact_text  # noqa: PLC0415
        prev = f["outcome"] if str(f.get("outcome") or "").startswith("answer: ") \
            else "answer: ok"
        outcome = f"{prev} (✔️ already decided: #{f['id']})"
        n = store._db().execute(
            "UPDATE decision_log SET status = 'active', decided_by = %s, decided_at = now(), "
            "outcome = %s, updated_at = now() WHERE id = %s AND tenant_id = %s AND "
            "status = 'proposed'", (AUTO_BY, redact_text(outcome)[:2000], int(did), tenant_id))
        if not n:
            return False
        patch = {"already_decided": {"from": f["id"], "via": f.get("via") or "",
                                     "line": note_line(f, lang)}}
        if f.get("accepted") is not None:
            patch["arch_accepted"] = bool(f.get("accepted"))
        elif f.get("kind") == "charter_item":
            patch["arch_accepted"] = True
        store.update_snapshot(tenant_id, int(did), patch)
        log.info("project_question_already_decided", tenant_id=tenant_id, initiative_id=iid,
                 decision_id=did, fact=f["id"], via=f.get("via"))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("decided_facts_auto_failed", decision_id=did, error=str(e)[:200])
        return False


def still_open(tenant_id: str, ids: list) -> list:
    """The ids that are still OPEN questions (an auto-decided one is not — it
    must not hold the plan). Never raises (fail open = keep all)."""
    ids = [int(i) for i in ids or [] if i]
    if not ids:
        return []
    try:
        from initiatives import store  # noqa: PLC0415
        rows = store._db().fetch_all(
            "SELECT id FROM decision_log WHERE tenant_id = %s AND id = ANY(%s) AND "
            "status = 'proposed'", (tenant_id, ids)) or []
        keep = {int(r["id"]) for r in rows}
        return [i for i in ids if i in keep]
    except Exception as e:  # noqa: BLE001
        log.warning("decided_facts_still_open_failed", error=str(e)[:200])
        return ids


def skipped_lines(tenant_id: str, ids: list) -> list:
    """The «✔️ محسوم سابقاً» lines of the auto-decided questions among ids."""
    ids = [int(i) for i in ids or [] if i]
    if not ids:
        return []
    try:
        from initiatives import store  # noqa: PLC0415
        rows = store._db().fetch_all(
            "SELECT id, raci_snapshot FROM decision_log WHERE tenant_id = %s AND id = ANY(%s) "
            "AND decided_by = %s ORDER BY id", (tenant_id, ids, AUTO_BY)) or []
        out = []
        for r in rows:
            snap = store._load(r.get("raci_snapshot")) or {}
            ln = str((snap.get("already_decided") or {}).get("line") or "")
            if ln and ln not in out:
                out.append(ln)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("decided_facts_lines_failed", error=str(e)[:200])
        return []


def skipped_text(lines: list, lang: str) -> tuple:
    """(en, ar) of the ONE note that replaces the skipped cards. PURE."""
    body = "\n".join(lines[:6])
    for pre in ("محسوم سابقاً: ", "Already decided: "):
        body = body.replace(pre, "")
    en = "Not asking again — already decided:\n" + body
    ar = "ما رح أسألك مرة تانية — محسوم سابقاً:\n" + body
    return en, ar


async def notify_skipped(tenant_id: str, ini: dict, ids: list, lang: str = "") -> bool:
    """One short note for the questions of a round that were auto-decided.
    Never raises."""
    try:
        import asyncio  # noqa: PLC0415

        from initiatives import notify, store  # noqa: PLC0415
        lines = await asyncio.to_thread(skipped_lines, tenant_id, ids)
        if not lines:
            return False
        a = store.resolve_cell(tenant_id, "initiative", ini["id"], "technical_approach") or {}
        uid = (a.get("A") if isinstance(a, dict) else "") or ini.get("created_by") or ""
        user = store.get_user(uid, tenant_id) if uid else None
        en, ar = skipped_text(lines, lang or "ar")
        res = await notify.send(tenant_id, user, en, ar, kind="architecture",
                                initiative_id=ini["id"], lang=lang or "en")
        return bool((res or {}).get("sent"))
    except Exception as e:  # noqa: BLE001
        log.warning("decided_facts_notify_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:200])
        return False


def enabled() -> bool:
    return True
