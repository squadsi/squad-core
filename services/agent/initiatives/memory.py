"""initiatives/memory.py — Projects Phase 3e: decisions as working memory.

* select(...) — the ACTIVE decisions of a project (R6.2: only active rows —
  proposed / rejected / superseded / stale never reach a prompt), ranked by
  relevance to the work at hand (code-map overlap first: a decision about an
  item whose file the spec will touch; then word overlap), capped by a hard
  token budget. The rendered block
  is injected into the plan / milestone-detail prompts and into the brief of
  every project spec (R6.5). Each injection is logged (ids + tokens).
* check_contradiction(...) — Jev seam "execution.contradiction"
  (decision_contradiction, shadow-first): does this spec go against an active
  decision? A confident "yes" — or a doubtful middle-band verdict — becomes a
  QUESTION to the A (R3.6 ask, never guess); Squad never picks a side.
* flag_stale(...) — R6.4: when the code a decision is about goes stale in the
  atlas (code-map refresh) or is changed by another project's spec (touch
  alert), the A is asked whether the decision still holds. Nothing expires
  silently; the decision keeps its status until the A answers.

Callers gate on initiatives.flag; with the flag off nothing
here runs.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from initiatives import flag
from observability.logging import get_logger

log = get_logger(__name__)

SEAM_CONTRADICTION = "execution.contradiction"
# decision types that carry customer intent (plan/attach/done bookkeeping is not memory)
MEMORY_TYPES = ("charter_item", "inventory_correction", "milestone_checkin", "open_question",
                "scope_change", "technical_approach", "risk_acceptance", "plan_assumption",
                "decision")
_WORD = re.compile(r"\w{4,}")
_STOP = {"that", "this", "with", "from", "have", "will", "should", "into", "when", "were",
         "they", "them", "their", "there", "which", "about", "would", "could", "project",
         "spec", "specs", "using", "make", "made", "only"}


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def token_cap() -> int:
    return 800


def est_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


def words(text: str) -> set:
    return {w.lower() for w in _WORD.findall(text or "") if w.lower() not in _STOP}


def _base(path: str) -> str:
    return (path or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def decision_text(d: dict) -> str:
    out = d.get("outcome") or ""
    if out.startswith("answer: "):
        return f"{d.get('title')} → {out[8:]}"
    return str(d.get("title") or "")


# ── selection (pure core) ────────────────────────────────────────────────

def rank(decisions: list[dict], *, text: str = "", files: Iterable[str] = (),
         key_files: Optional[dict] = None) -> list[tuple]:
    """[(score, decision)] best first. key_files: atlas_key → file_path of the
    project's code links (resolves what a correction is about)."""
    key_files = key_files or {}
    tw = words(text)
    fset = {f.lower().lstrip("./") for f in files or [] if f}
    bset = {_base(f) for f in fset}
    out = []
    for d in decisions:
        dt = decision_text(d)
        score = 0.0
        fp = (key_files.get(d.get("subject_key") or "") or "").lower()
        if fp and (fp in fset or _base(fp) in bset):
            score += 5
        dw = words(dt + " " + fp)
        score += min(4, len(tw & dw))
        if d.get("decision_type") == "charter_item":
            score += 1  # project-level intent is always somewhat relevant
        if d.get("decision_type") in ("milestone_checkin", "open_question"):
            score += 0.5
        if score > 0:
            out.append((score, d))
    out.sort(key=lambda sd: (-sd[0], -int(sd[1].get("id") or 0)))
    return out


def render_block(selected: list[dict]) -> str:
    if not selected:
        return ""
    lines = ["Project decisions already made by the customer (respect them; if the task "
             "seems to go against one, STOP and ask instead of choosing):"]
    for d in selected:
        lines.append(f"- [#{d.get('id')}] {decision_text(d)[:300]}")
    return "\n".join(lines)


def cap(ranked: list[tuple], budget: int) -> list[dict]:
    chosen, used = [], est_tokens(render_block([{"id": 0, "title": ""}]))
    for _s, d in ranked:
        t = est_tokens(f"- [#{d.get('id')}] {decision_text(d)[:300]}\n")
        if used + t > budget:
            continue
        chosen.append(d)
        used += t
    return chosen


# ── DB-backed selection ──────────────────────────────────────────────────

def active_decisions(tenant_id: str, initiative_id: str, limit: int = 300) -> list[dict]:
    return _db().fetch_all(
        "SELECT id, decision_type, title, outcome, subject_kind, subject_key, created_at "
        "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND status = 'active' "
        "AND decision_type = ANY(%s) ORDER BY id DESC LIMIT %s",
        (tenant_id, initiative_id, list(MEMORY_TYPES), int(limit)))


def key_files(tenant_id: str, initiative_id: str, keys: Iterable[str]) -> dict:
    ks = sorted({k for k in keys if k})
    if not ks:
        return {}
    rows = _db().fetch_all(
        "SELECT atlas_key, file_path FROM initiative_code_links WHERE tenant_id = %s "
        "AND initiative_id = %s AND atlas_key = ANY(%s)", (tenant_id, initiative_id, ks))
    return {r["atlas_key"]: r.get("file_path") or "" for r in rows}


def select(tenant_id: str, initiative_id: str, *, text: str = "", files: Iterable[str] = (),
           budget: Optional[int] = None, purpose: str = "", ref: str = "") -> dict:
    """{block, ids, tokens} — never raises (empty block on error)."""
    out: dict[str, Any] = {"block": "", "ids": [], "tokens": 0, "decisions": []}
    try:
        if not flag.is_active(tenant_id):
            return out
        decs = active_decisions(tenant_id, initiative_id)
        kf = key_files(tenant_id, initiative_id, [d.get("subject_key") for d in decs])
        chosen = cap(rank(decs, text=text, files=files, key_files=kf), budget or token_cap())
        block = render_block(chosen)
        out.update(block=block, ids=[int(d["id"]) for d in chosen], decisions=chosen,
                   tokens=est_tokens(block) if block else 0)
        log.info("project_decisions_injected", tenant_id=tenant_id, initiative_id=initiative_id,
                 purpose=purpose, ref=ref, decision_ids=out["ids"], tokens=out["tokens"],
                 candidates=len(decs))
    except Exception as e:
        log.warning("project_decisions_select_failed", tenant_id=tenant_id,
                    initiative_id=initiative_id, error=str(e)[:300])
    return out


def inject(brief: str, block: str) -> str:
    if not block:
        return brief or ""
    return f"{brief or ''}\n\n{block}"


# ── contradiction seam (Jev, shadow-first) ───────────────────────────────

def check_contradiction(tenant_id: str, initiative_id: str, *, title: str, brief: str,
                        selected: list[dict], jev=None, spec_ref: str = "") -> dict:
    """{ask: bool, decision_ids, jev}. ask=True → route a question to the A.
    No decisions / flag off → no Jev call."""
    out: dict[str, Any] = {"ask": False, "decision_ids": [], "jev": None}
    if not selected or not flag.is_active(tenant_id):
        return out
    if jev is None:
        from v2 import jev  # noqa: PLC0415
    evidence = [f"decision #{d.get('id')}: {decision_text(d)[:300]}" for d in selected]
    state = (f"A planned change for the customer's project:\nTitle: {title[:300]}\n"
             f"Brief: {brief[:2500]}")
    res = jev.decide("decision_contradiction", state, evidence, tenant_id=tenant_id,
                     seam=SEAM_CONTRADICTION, initiative_id=initiative_id, timeout=8.0,
                     question=("Does this planned change go AGAINST any of the customer's "
                               "decisions listed as evidence (it would undo, ignore or "
                               "contradict one)? Answer yes only for a real conflict."))
    out["jev"] = {k: res.get(k) for k in ("verdict", "confidence", "outcome", "mode")}
    verdict = str(res.get("verdict") or "").lower()
    conf = float(res.get("confidence") or 0)
    if verdict in ("yes", "true") and (res.get("outcome") == "confident" or conf >= 0.5):
        out["ask"] = True
        out["decision_ids"] = [int(d["id"]) for d in selected]
    log.info("project_contradiction_check", tenant_id=tenant_id, initiative_id=initiative_id,
             spec_ref=spec_ref, ask=out["ask"], **(out["jev"] or {}))
    return out


# ── staleness (R6.4) ─────────────────────────────────────────────────────

_STALE_MAX_LINKS = 25


def stale_candidates(tenant_id: str, keys: Iterable[str],
                     initiative_id: Optional[str] = None) -> list[dict]:
    """Active decisions about these atlas keys (subject_key) or about the code
    links carrying these keys (initiative_code_links.decision_id)."""
    ks = sorted({k for k in keys if k})
    if not ks:
        return []
    # Bulk decisions (the end-of-review acceptance covers hundreds of links) are
    # not "about" one item — only decisions tied to a few links are asked about.
    sql = ("SELECT d.id, d.initiative_id, d.title, d.subject_key, d.raci_snapshot "
           "FROM decision_log d WHERE d.tenant_id = %s AND d.status = 'active' "
           "AND d.source IS DISTINCT FROM 'review:done' AND ("
           "d.subject_key = ANY(%s) OR d.id IN (SELECT l.decision_id FROM initiative_code_links "
           "l WHERE l.tenant_id = %s AND l.atlas_key = ANY(%s) AND l.decision_id IS NOT NULL "
           "GROUP BY l.decision_id HAVING (SELECT count(*) FROM initiative_code_links l2 "
           "WHERE l2.decision_id = l.decision_id) <= " + str(_STALE_MAX_LINKS) + "))")
    args: list = [tenant_id, ks, tenant_id, ks]
    if initiative_id:
        sql += " AND d.initiative_id = %s"
        args.append(initiative_id)
    return _db().fetch_all(sql + " ORDER BY d.id LIMIT 50", tuple(args))


def _already_asked(row: dict) -> bool:
    snap = row.get("raci_snapshot") or {}
    if isinstance(snap, str):
        import json  # noqa: PLC0415
        try:
            snap = json.loads(snap)
        except ValueError:
            log.debug("project_stale_snapshot_unparsable", decision_id=row.get("id"))
            snap = {}
    return bool((snap or {}).get("stale_check"))


def _reason_en(reason: str) -> str:
    """The stale reason without an internal id ("… (123)" → "…")."""
    import re  # noqa: PLC0415
    return re.sub(r"\s*\([^)]*\)\s*$", "", reason or "").strip() or "changed"


def _reason_ar(reason: str) -> str:
    r = _reason_en(reason).lower()
    if "another change" in r:
        return "تغيّر بتعديل تاني"
    if "stale" in r or "removed" in r or "gone" in r:
        return "ما عاد موجود متل ما كان"
    return "تغيّر"


async def flag_stale(tenant_id: str, keys: Iterable[str], *, reason: str,
                     initiative_id: Optional[str] = None, lang: str = "en") -> list[int]:
    """Ask the A about each active decision whose code went stale / was
    changed elsewhere. One question per decision (deduped). Returns the
    question decision ids. Never raises."""
    asked: list[int] = []
    try:
        if not flag.is_active(tenant_id):
            return asked
        from initiatives import approvals, store  # noqa: PLC0415
        from initiatives.kickoff_state import now_iso  # noqa: PLC0415
        for d in stale_candidates(tenant_id, keys, initiative_id):
            if _already_asked(d):
                continue
            ini = store.get(tenant_id, d["initiative_id"])
            if not ini or ini.get("archived_at") or (ini.get("status") or "") in (
                    "done", "cancelled", "archived"):
                continue   # archived / ended: no reminders (alembic 101)
            title = str(d.get("title"))[:160]
            # no ids in the copy (2026-10-27); the card's ✅ Keep / 🗑️ Retire answer it
            q = (f"The decision '{title}' is about code that {_reason_en(reason)}. "
                 "Does it still hold — keep it or retire it?")
            q_ar = (f"القرار «{title}» عن كود {_reason_ar(reason)}. "
                    "لسّا صالح — منخلّيه ولا منشيله؟")
            qid = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=q, lang=lang, question_ar=q_ar,
                subject_kind="decision_stale", subject_key=str(d["id"]))
            store.update_snapshot(tenant_id, d["id"], {"stale_check": {
                "question_id": qid, "reason": reason[:200], "at": now_iso()}})
            asked.append(qid)
        if asked:
            log.info("project_decisions_stale_asked", tenant_id=tenant_id, questions=asked,
                     reason=reason[:120])
    except Exception as e:
        log.warning("project_decisions_stale_failed", tenant_id=tenant_id, error=str(e)[:300])
    return asked


STALE_JOB = "initiative.stale_check"


def schedule_stale(tenant_id: str, keys: Iterable[str], *, reason: str) -> Optional[dict]:
    """Sync entry (code-map refresh runs outside an event loop): enqueue the
    staleness question job. Never raises."""
    try:
        ks = sorted({k for k in keys if k})[:500]
        if not ks or not flag.is_active(tenant_id):
            return None
        import hashlib  # noqa: PLC0415

        from job_queue import durable as dq  # noqa: PLC0415
        dg = hashlib.sha1("|".join(ks).encode()).hexdigest()[:16]
        return dq.enqueue(STALE_JOB, {"tenant_id": tenant_id, "keys": ks, "reason": reason[:200]},
                          idempotency_key=f"{STALE_JOB}:{tenant_id}:{dg}", tenant_id=tenant_id,
                          max_attempts=2)
    except Exception as e:
        log.warning("project_stale_enqueue_failed", tenant_id=tenant_id, error=str(e)[:300])
        return None


async def run_stale_job(job: dict, ctx) -> None:
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    asked = await flag_stale((p.get("tenant_id") or "").strip(), p.get("keys") or [],
                             reason=p.get("reason") or "changed")
    log.info("project_stale_job_done", job=job.get("id"), asked=len(asked))


RETIRE_TOKENS = {"retire", "drop", "remove", "obsolete", "stale", "no", "الغيه", "الغي", "شيله",
                 "احذفه", "احذف", "لا"}
RETIRE_PHRASES = ("no longer", "not valid", "ما عاد", "مش صالح", "انتهى")
KEEP_TOKENS = {"keep", "yes", "still", "valid", "خليه", "خلي", "ابقيه", "نعم", "اي", "ايه"}


def answer_retires(answer: str) -> bool:
    """Deterministic read of the A's answer to a staleness question (R7.2:
    no Jev for a keep/retire keyword). Unclear → keep (never expire silently)."""
    a = (answer or "").strip().lower()
    toks = re.findall(r"\w+", a)
    if not toks or toks[0] in KEEP_TOKENS:
        return False
    return toks[0] in RETIRE_TOKENS or any(p in a for p in RETIRE_PHRASES)
