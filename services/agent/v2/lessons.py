"""Squad Learning Memory — the negative-signal "lesson" layer.

The 3rd memory layer (alongside Atlas = structure, workspace_memory = what
worked). This one learns what was WRONG and why, from human corrections, and
feeds it back as constraints so the next run doesn't repeat the mistake.

North star: never make the same mistake twice — measured by repeat-mistake rate.

Design (see blueprint): capture (M0) -> distill to a candidate lesson (M1) ->
promote on repeated support (M2) -> retrieve + apply at discovery/spec (M1/M2)
-> decay / retire / measure (M3). Atlas is NEVER overridden — lessons only emit
signals (re-index triggers + a labelled overlay), never authoritative writes.

Pure cores (distill / rank / promote / decay / retire / metric) are
unit-tested in isolation; the DB + LLM wrappers are best-effort (lazy
CREATE TABLE IF NOT EXISTS, every op wrapped) and gated by SQ_LESSONS_ENABLED
(default OFF) so nothing changes until a tenant opts in.
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager

from observability.logging import get_logger as _get_logger

_llog = _get_logger("squadcode.lessons")


@contextmanager
def _tenant_cursor(tenant_id: str):
    """get_cursor + SET LOCAL squadcode.tenant_id — the RLS scope required by
    migration 060 (mirrors atlas.db.tenant_cursor). Lives for one transaction;
    the pooled connection returns clean. Anything that skips this sees ZERO
    rows under FORCE RLS — fail closed."""
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)",
                    (tenant_id or "",))
        yield cur


# ── flags / knobs ────────────────────────────────────────────────────
def lessons_enabled(tenant_id: str = "") -> bool:
    """Env SQ_LESSONS_ENABLED (on|off) is a GLOBAL override; else the per-tenant
    flag `lessons_enabled` (default ON fleet-wide as of 2026-09-18, founder
    directive "فعّل للكل"). The capture→distill→promote→retrieve→apply loop is
    complete and DAY-1 SAFE: an empty store means reads/blocks are no-ops, so
    enabling only starts CAPTURING; injection/blocking activate later, once a
    lesson earns repeated support and is promoted. A tenant can still be opted OUT
    with an explicit per-tenant `lessons_enabled=false` flag. The default IS the
    lever (no new machinery). Never raises."""
    raw = os.getenv("SQ_LESSONS_ENABLED", "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("lessons_enabled", tenant_id=(tenant_id or None),
                     default=True)
    except Exception as _fl_err:  # noqa: BLE001
        from observability.logging import get_logger as _gl  # noqa: PLC0415
        _gl("lessons").debug("lessons_flag_read_failed", error=str(_fl_err)[:120])
        return True


def promote_threshold() -> int:
    """support_count needed to promote a candidate → active (anti-overfit)."""
    return 2


def confidence_floor() -> float:
    return 0.15


_HALF_LIFE_DAYS = 30.0
_DAY_MS = 86_400_000.0
NEGATIVE_KINDS = {
    "feature_correct", "approval_reject", "acceptance_fail",
    "pr_revert", "re_explain",
    # 2026-10-14 — these dominant negative signals were NOT marked negative, so
    # they distilled as `positive` and `retrieve_block` (negative-only) never
    # recalled them → the lessons table was effectively dead. `customer_revise`
    # (the clearest "what we shipped was wrong") was the obvious victim;
    # `spec_failure`/`spec_recurrence` are the new auto-review failure captures.
    "customer_revise", "spec_failure", "spec_recurrence",
}

# ── pure helpers ─────────────────────────────────────────────────────
# Phase 8 (2026-10-29): the tokenizer was ASCII-only ([A-Za-z]...), so an
# all-Arabic situation keyed only on stray Latin words (pdf/word/excel) or on
# nothing at all — Arabic lessons could never be recalled. Tokens now come from
# the shared Unicode/Arabic-aware core (v2/text_sim: letter folding, diacritics,
# light prefix strip, Arabic + English stopwords).
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")   # kept for back-compat imports
_STOP = {
    "the", "and", "for", "this", "that", "with", "should", "must", "use",
    "using", "add", "make", "want", "need", "into", "from", "your", "our",
    "not", "but", "all", "any", "the", "are", "was", "were", "has", "have",
}


def _toks(text: str) -> set[str]:
    from v2 import text_sim as _ts  # noqa: PLC0415
    return {w for w in _ts.tokens(text or "") if w not in _STOP}


def trigger_key(situation: str) -> str:
    """Stable dedup key for a lesson — the sorted significant tokens of the
    situation. Two corrections about the same thing collapse onto one lesson
    (so support_count accrues instead of spawning duplicates)."""
    return " ".join(sorted(_toks(situation)))[:200]


def nearest_trigger(key: str, existing, *, min_jaccard: float = 0.6) -> str:
    """Pure: the existing trigger_key whose token set overlaps key's by Jaccard >=
    min_jaccard (best one), else ''. Exact match wins trivially."""
    ks = set((key or "").split())
    if not ks:
        return ""
    best, best_j = "", 0.0
    for e in existing or []:
        es = set((e or "").split())
        if not es:
            continue
        j = len(ks & es) / len(ks | es)
        if j > best_j:
            best, best_j = e, j
    return best if best_j >= min_jaccard else ""


# ── stale file references ──
# A spec_failure lesson quotes the failed request verbatim — including the user's
# "## Files attached by the user" block and a «Saved copy: /workspaces/...» path
# of a file that belonged to that ONE past request (Acme BACKEND_GUIDE_SSO.md).
# Agents then lose minutes chasing a file that does not exist. Attachment blocks
# are stripped when a lesson is captured and rendered; a lesson pointing to a
# missing file (or left empty by the strip) is skipped at retrieval and flagged
# stale by maintenance. Default on; off = previous behaviour.
_ATTACH_BLOCK = re.compile(r"\s*#+\s*Files attached by the user\b.*", re.S | re.I)
_ATTACH_LINE = re.compile(r"^.*(?:📎|Saved copy:|\.sq-attachments/).*$\n?", re.M)
_REF_PATH = re.compile(r"Saved copy:\s*(\S+)|(/\S*\.sq-attachments/\S+)")


def stale_refs_on() -> bool:
    return True


def strip_attachments(text: str) -> str:
    """Pure: drop the user's attachment block / saved-copy lines from lesson text."""
    t = _ATTACH_BLOCK.sub("", str(text or ""))
    return _ATTACH_LINE.sub("", t).strip()


def noise_reason(lesson: dict, exists=os.path.exists) -> str:
    """Pure (exists injectable): '' for a usable lesson, else why it is noise —
    'missing_file' (it points to a file that is not there) or 'attachment_only'."""
    raw = f"{lesson.get('antipattern') or ''}\n{lesson.get('correction') or ''}"
    for a, b in _REF_PATH.findall(raw):
        if not exists((a or b).rstrip(".,;)")):
            return "missing_file"
    if raw.strip() and len(strip_attachments(lesson.get("antipattern") or "")) < 12:
        return "attachment_only"
    return ""


def distill_event(ev: dict) -> dict:
    """Pure: shape a raw capture event into a CANDIDATE lesson. Deterministic —
    no LLM (LLM enrichment of antipattern/rationale is an optional later step).
    """
    situation = (ev.get("situation") or "").strip()
    correction = (ev.get("correction") or "").strip()
    if stale_refs_on():
        situation, correction = strip_attachments(situation), strip_attachments(correction)
    kind = (ev.get("kind") or "").strip()
    polarity = "negative" if kind in NEGATIVE_KINDS else (ev.get("polarity") or "positive")
    return {
        "scope": ev.get("scope") or "project",
        "tenant_id": ev.get("tenant_id") or "",
        "project_id": ev.get("project_id") or "",
        "kind": kind,
        "polarity": polarity,
        "trigger_key": trigger_key(situation),
        "antipattern": situation[:600],
        "correction": correction[:600],
        "rationale": (ev.get("rationale") or "")[:600],
        "evidence": list(ev.get("evidence") or [])[:8],
        "confidence": 0.3,
        "support_count": 1,
        "status": "candidate",
    }


def merge_or_new(existing: dict | None, candidate: dict, *, now_ms: int) -> dict:
    """Pure: fold a fresh candidate into an existing lesson (same trigger_key)
    → bump support_count + confidence + last_seen. No existing → new candidate.
    This is what makes one-off corrections accrue evidence instead of
    over-generalising from a single event."""
    if not existing:
        out = dict(candidate)
        out["last_seen"] = now_ms
        return out
    out = dict(existing)
    out["support_count"] = int(existing.get("support_count", 1)) + 1
    # diminishing-returns confidence bump, capped < 1.0
    out["confidence"] = round(min(0.95, float(existing.get("confidence", 0.3)) + 0.2), 3)
    out["last_seen"] = now_ms
    if candidate.get("correction") and not existing.get("correction"):
        out["correction"] = candidate["correction"]
    ev = list(existing.get("evidence") or []) + list(candidate.get("evidence") or [])
    out["evidence"] = list(dict.fromkeys(ev))[:8]
    return out


def should_promote(lesson: dict, k: int | None = None) -> bool:
    """Pure: candidate with enough independent support → active."""
    k = promote_threshold() if k is None else k
    return (
        lesson.get("status") == "candidate"
        and int(lesson.get("support_count", 0)) >= k
    )


def decay_confidence(confidence: float, last_seen_ms: int, now_ms: int,
                     half_life_days: float = _HALF_LIFE_DAYS) -> float:
    """Pure: exponential time-decay. A lesson not reinforced fades."""
    if now_ms <= last_seen_ms or half_life_days <= 0:
        return round(float(confidence), 3)
    age_days = (now_ms - last_seen_ms) / _DAY_MS
    return round(float(confidence) * (0.5 ** (age_days / half_life_days)), 3)


def is_stale(lesson: dict, changed_paths) -> bool:
    """Pure: a lesson whose evidence file changed needs re-confirmation (atlas
    churn). The lesson is NOT auto-deleted — just flagged for re-validation."""
    changed = {(p or "").strip() for p in (changed_paths or []) if (p or "").strip()}
    if not changed:
        return False
    return any(e in changed for e in (lesson.get("evidence") or []))


def should_retire(lesson: dict, now_ms: int) -> bool:
    """Pure: a decayed, low-support candidate is dead weight → retire."""
    if lesson.get("status") == "retired":
        return True
    eff = decay_confidence(
        float(lesson.get("confidence", 0.0)),
        int(lesson.get("last_seen", now_ms)), now_ms)
    return (
        lesson.get("status") == "candidate"
        and eff < confidence_floor()
        and int(lesson.get("support_count", 0)) < promote_threshold()
    )


def rank_lessons(lessons, query_text: str, *, now_ms: int, top_n: int = 5) -> list:
    """Pure: relevance × confidence × recency; drop retired/zero-relevance.
    This is the retrieval ranker — keeps prompt injection small + on-topic."""
    q = _toks(query_text)
    scored = []
    _filter = stale_refs_on()
    for ls in (lessons or []):
        if ls.get("status") == "retired":
            continue
        if _filter and noise_reason(ls):
            continue
        hay = _toks(ls.get("antipattern", "")) | _toks(ls.get("correction", "")) \
            | set((ls.get("trigger_key") or "").split())
        overlap = len(q & hay)
        if overlap == 0:
            continue
        relevance = overlap / (len(q) or 1)
        conf = decay_confidence(
            float(ls.get("confidence", 0.0)),
            int(ls.get("last_seen", now_ms)), now_ms)
        # active lessons outrank candidates
        weight = 1.0 if ls.get("status") == "active" else 0.6
        scored.append((relevance * max(conf, 0.05) * weight, ls))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [ls for _, ls in scored[:top_n]]


def lessons_to_constraints(active_lessons) -> list[str]:
    """Pure: turn ACTIVE negative lessons into spec-gen anti-pattern constraints
    (the strongest application mode — deterministic, not a hint)."""
    out = []
    for ls in (active_lessons or []):
        if ls.get("status") != "active" or ls.get("polarity") != "negative":
            continue
        ap = (ls.get("antipattern") or "").strip()
        fix = (ls.get("correction") or "").strip()
        if not ap:
            continue
        line = f"AVOID: {ap}"
        if fix:
            line += f" — INSTEAD: {fix}"
        out.append(line)
    return out


def render_inject_block(lessons, *, lang: str = "en") -> str:
    """Pure: render retrieved lessons for injection into a discovery/spec prompt.

    Tiered application (strongest first): ACTIVE lessons (confirmed by repeated
    support) are framed as hard "MUST AVOID" constraints; single-support
    CANDIDATES are framed as softer "consider" hints. Empty string when nothing
    relevant (no prompt noise)."""
    lessons = [ls for ls in (lessons or []) if (ls.get("antipattern") or "").strip()]
    if not lessons:
        return ""
    ar = (lang or "").startswith("ar")
    active = [ls for ls in lessons if ls.get("status") == "active"]
    cand = [ls for ls in lessons if ls.get("status") != "active"]

    def _row(ls):
        ap = strip_attachments(ls.get("antipattern") or "")
        fix = strip_attachments(ls.get("correction") or "")
        return f"- {ap}" + (f" → {fix}" if fix else "")

    lines: list[str] = []
    if active:
        lines.append("ممنوع تكرارها (أخطاء سابقة مؤكَّدة):" if ar
                     else "MUST AVOID — confirmed past mistakes:")
        lines += [_row(ls) for ls in active]
    if cand:
        if lines:
            lines.append("")
        lines.append("للاعتبار (تصحيح سابق مفرد):" if ar
                     else "Consider — single past correction:")
        lines += [_row(ls) for ls in cand]
    return "\n".join(lines)


def repeat_mistake_rate(events) -> float:
    """Pure: of the distinct correction-triggers seen, what fraction RECURRED
    (same trigger_key appeared again later). The north-star metric — a working
    memory drives this toward 0. Returns 0.0 when there's nothing to measure."""
    seen: set[str] = set()
    recurred: set[str] = set()
    total: set[str] = set()
    for ev in (events or []):
        k = ev.get("trigger_key") or trigger_key(ev.get("situation", ""))
        if not k:
            continue
        total.add(k)
        if k in seen:
            recurred.add(k)
        seen.add(k)
    if not total:
        return 0.0
    return round(len(recurred) / len(total), 3)


# ── DB layer (best-effort; lazy schema; never raises) ────────────────
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS lesson_events (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    project_id  TEXT,
    kind        TEXT NOT NULL,
    polarity    TEXT,
    situation   TEXT,
    correction  TEXT,
    trigger_key TEXT,
    spec_id     TEXT,
    created_at  TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_levents_scope ON lesson_events(tenant_id, project_id);
CREATE TABLE IF NOT EXISTS lessons (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     TEXT NOT NULL,
    project_id    TEXT,
    scope         TEXT DEFAULT 'project',
    kind          TEXT,
    polarity      TEXT,
    trigger_key   TEXT NOT NULL,
    antipattern   TEXT,
    correction    TEXT,
    rationale     TEXT,
    evidence      JSONB DEFAULT '[]'::jsonb,
    confidence    DOUBLE PRECISION DEFAULT 0.3,
    support_count INTEGER DEFAULT 1,
    status        TEXT DEFAULT 'candidate',
    stale         BOOLEAN DEFAULT false,
    last_seen     BIGINT DEFAULT 0,
    created_at    TIMESTAMPTZ DEFAULT now(),
    UNIQUE (tenant_id, project_id, trigger_key)
);
CREATE INDEX IF NOT EXISTS ix_lessons_scope ON lessons(tenant_id, project_id, status);
"""


def _ensure_schema(cur) -> None:
    """Lazy schema only when a table is missing. The DDL needs ownership of
    schema public, so running it on every call broke every lessons path under a
    non-owner login (RLS milestone 1 lab: sq_app → 'permission denied for schema
    public', swallowed → lessons silently empty). Owner + tables present → same
    result as before, minus the DDL round-trip."""
    cur.execute("SELECT to_regclass('public.lesson_events') IS NOT NULL "
                "AND to_regclass('public.lessons') IS NOT NULL AS ok")
    row = cur.fetchone()
    if not (row and (row["ok"] if hasattr(row, "keys") else row[0])):
        cur.execute(_CREATE_SQL)


def record_event(*, tenant_id: str, project_id: str, kind: str,
                 situation: str, correction: str = "", evidence=None,
                 spec_id: str = "", now_ms: int | None = None) -> None:
    """M0 capture + M1 distill/upsert in one best-effort call. Never raises."""
    if not lessons_enabled(tenant_id) or not tenant_id or not situation:
        return
    try:
        from psycopg2.extras import Json

        from security.secret_redactor import redact_obj, redact_text
        # Secret redaction (2026-10-26): situations/corrections quote code.
        situation, correction = redact_text(situation), redact_text(correction or "")
        evidence = redact_obj(evidence)
        ev = {
            "tenant_id": tenant_id, "project_id": project_id, "kind": kind,
            "situation": situation, "correction": correction,
            "evidence": evidence or [],
        }
        cand = distill_event(ev)
        # Token-less situation (e.g. an all-Arabic request — the ASCII-only
        # tokenizer yields an empty trigger_key) would collide EVERY such capture
        # onto one UNIQUE(tenant,project,'') mega-row, support-pump it to active,
        # and then cross-match unrelated queries via its boilerplate correction.
        # Skip it — a lesson with no distinct trigger can't be recalled usefully.
        if not cand.get("trigger_key"):
            return
        if now_ms is None:
            import time
            now_ms = int(time.time() * 1000)
        _now = now_ms
        with _tenant_cursor(tenant_id) as cur:
            _ensure_schema(cur)
            # Near-duplicate situations (one word different — the typical
            # re-phrased repeat) fold onto the SAME lesson so support accrues and
            # the lesson can promote; an exact-key-only match never promoted an
            # Arabic recurrence (Phase 8).
            cur.execute(
                "SELECT trigger_key FROM lessons WHERE project_id IS NOT DISTINCT FROM %s "
                "AND status<>'retired' ORDER BY last_seen DESC LIMIT 200", (project_id,))
            _ex = [(r["trigger_key"] if hasattr(r, "keys") else r[0]) for r in (cur.fetchall() or [])]
            _near = nearest_trigger(cand["trigger_key"], _ex)
            if _near:
                cand["trigger_key"] = _near
            cur.execute(
                "INSERT INTO lesson_events "
                "(tenant_id, project_id, kind, polarity, situation, correction, "
                "trigger_key, spec_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (tenant_id, project_id, kind, cand["polarity"], situation[:2000],
                 correction[:2000], cand["trigger_key"], spec_id),
            )
            # upsert lesson: bump support_count + confidence on conflict.
            cur.execute(
                "INSERT INTO lessons (tenant_id, project_id, scope, kind, polarity,"
                " trigger_key, antipattern, correction, rationale, evidence,"
                " confidence, support_count, status, last_seen) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,'candidate',%s) "
                "ON CONFLICT (tenant_id, project_id, trigger_key) DO UPDATE SET "
                " support_count = lessons.support_count + 1,"
                " confidence = LEAST(0.95, lessons.confidence + 0.2),"
                " correction = COALESCE(NULLIF(lessons.correction,''), EXCLUDED.correction),"
                " last_seen = EXCLUDED.last_seen,"
                " status = CASE WHEN lessons.support_count + 1 >= %s"
                "               AND lessons.status='candidate' THEN 'active'"
                "          ELSE lessons.status END",
                (tenant_id, project_id, cand["scope"], kind, cand["polarity"],
                 cand["trigger_key"], cand["antipattern"], cand["correction"],
                 cand["rationale"], Json(cand["evidence"]), cand["confidence"],
                 _now, promote_threshold()),
            )
        _mh_record("write", tenant_id=tenant_id, spec_id=spec_id or None,
                   detail={"kind": kind, "project": (project_id or "")[:24]})
    except Exception as e:  # noqa: BLE001
        print(f"[lessons] record_event failed (non-fatal): {e}", flush=True)
        _mh_error(e, tenant_id=tenant_id, spec_id=spec_id or None)


def retrieve_block(*, tenant_id: str, project_id: str = "", query: str,
                   now_ms: int | None = None, lang: str = "en",
                   top_n: int = 5, project_ids=None, session_id: str = "") -> str:
    """M1 retrieve + render — best-effort. Returns '' on any failure / nothing.

    Scope (Phase 8): ALL the request's projects (project_ids, e.g. every
    discovery-affected project) + tenant/global lessons — it used to be only
    discovery's FIRST project, so a Backend-first spec never saw the Admin
    Panel lessons of the same feature. Every call records a 'lessons' read (and
    an 'inject' when something was returned) in the memory telemetry."""
    if not lessons_enabled(tenant_id) or not tenant_id or not query:
        return ""
    pids = [str(p) for p in (project_ids or []) if str(p or "").strip()]
    if project_id and project_id not in pids:
        pids.insert(0, project_id)
    try:
        if now_ms is None:
            import time
            now_ms = int(time.time() * 1000)
        with _tenant_cursor(tenant_id) as cur:
            _ensure_schema(cur)
            # RLS already scopes to this tenant; project/scope filter narrows
            # to the request's projects + shared (tenant/global) lessons.
            cur.execute(
                "SELECT trigger_key, antipattern, correction, confidence, "
                "support_count, status, last_seen, evidence FROM lessons "
                "WHERE (project_id = ANY(%s) OR scope IN ('tenant','global')) "
                "AND status<>'retired' AND polarity='negative' "
                "ORDER BY last_seen DESC LIMIT 400",
                (pids or [""],),
            )
            rows = [dict(r) for r in (cur.fetchall() or [])]
        ranked = rank_lessons(rows, query, now_ms=now_ms, top_n=top_n)
        block = render_inject_block(ranked, lang=lang)
        _mh_record("read", tenant_id=tenant_id, session_id=session_id, n=len(rows),
                   detail={"projects": len(pids), "ranked": len(ranked)})
        if block:
            _mh_record("inject", tenant_id=tenant_id, session_id=session_id,
                       n=len(ranked), chars=len(block))
        return block
    except Exception as e:  # noqa: BLE001
        print(f"[lessons] retrieve_block failed (non-fatal): {e}", flush=True)
        _mh_error(e, tenant_id=tenant_id, session_id=session_id)
        return ""


def _mh_record(op: str, **kw) -> None:
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.record("lessons", op, **kw)
    except Exception as _swallowed:  # noqa: BLE001
        _llog.debug("best_effort_swallowed", where="lessons.py:499", error=type(_swallowed).__name__)
        pass


def _mh_error(exc: BaseException, **kw) -> None:
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.error("lessons", exc, **kw)
    except Exception as _swallowed:  # noqa: BLE001
        _llog.debug("best_effort_swallowed", where="lessons.py:507", error=type(_swallowed).__name__)
        pass


# ── M3: maintenance (decay / retire / staleness) ─────────────────────
def maintenance_plan(lessons, *, now_ms: int, changed_paths=None) -> dict:
    """Pure: decide M3 actions over a set of lessons. Returns
    {retire: [trigger_key...], stale: [trigger_key...], decayed: {tk: conf}}.
    A background worker applies these — keeping the loop operational without
    coupling the policy to the DB."""
    retire, stale, decayed = [], [], {}
    for ls in (lessons or []):
        tk = ls.get("trigger_key")
        if not tk:
            continue
        decayed[tk] = decay_confidence(
            float(ls.get("confidence", 0.0)),
            int(ls.get("last_seen", now_ms)), now_ms)
        if should_retire(ls, now_ms):
            retire.append(tk)
        elif is_stale(ls, changed_paths):
            stale.append(tk)
    return {"retire": retire, "stale": stale, "decayed": decayed}


def run_maintenance(*, tenant_id: str, changed_paths=None,
                    now_ms: int | None = None) -> dict:
    """M3 operational entry point — PER TENANT (FORCE RLS scopes the sweep).
    Applies decay→confidence, retires dead candidates, flags atlas-churn-stale
    lessons. Call from the `lessons_maintenance` cron (which iterates tenants).
    Best-effort; never raises."""
    if not lessons_enabled(tenant_id) or not tenant_id:
        return {"skipped": True}
    try:
        if now_ms is None:
            import time
            now_ms = int(time.time() * 1000)
        with _tenant_cursor(tenant_id) as cur:
            _ensure_schema(cur)
            cur.execute(
                "SELECT id, trigger_key, project_id, confidence, support_count, "
                "status, last_seen, evidence, antipattern, correction FROM lessons "
                "WHERE status<>'retired' LIMIT 5000")
            rows = [dict(r) for r in (cur.fetchall() or [])]
            n_retired = n_stale = 0
            for r in rows:
                # Per ROW (Phase 8): the same trigger_key can exist under several
                # projects (UNIQUE is per tenant+project+key) — deciding and
                # updating by key alone let one project's decay retire another's.
                p1 = maintenance_plan([r], now_ms=now_ms, changed_paths=changed_paths)
                tk = r.get("trigger_key")
                if tk in p1["retire"]:
                    n_retired += 1
                    cur.execute("UPDATE lessons SET status='retired' WHERE id=%s", (r.get("id"),))
                else:
                    _bad = tk in p1["stale"] or (stale_refs_on() and bool(noise_reason(r)))
                    n_stale += int(_bad)
                    cur.execute(
                        "UPDATE lessons SET confidence=%s, stale=%s WHERE id=%s",
                        (p1["decayed"].get(tk, r.get("confidence")), _bad, r.get("id")))
        _mh_record("maintain", tenant_id=tenant_id, n=len(rows),
                   detail={"retired": n_retired, "stale": n_stale})
        return {"retired": n_retired, "stale": n_stale, "scanned": len(rows)}
    except Exception as e:  # noqa: BLE001
        print(f"[lessons] run_maintenance failed (non-fatal): {e}", flush=True)
        _mh_error(e, tenant_id=tenant_id)
        return {"error": str(e)[:120]}


# ── #7 deterministic enforcement helper (wire into repair._blocking) ──
def lesson_violations(spec_text: str, active_lessons) -> list[str]:
    """Pure: which ACTIVE negative lessons does this spec appear to violate?

    Deterministic check for the repair-validator: if the spec text strongly
    echoes an active lesson's antipattern tokens, flag it. Returns
    human-readable violation strings (empty = clean). Wire into
    `repair._blocking` so a spec repeating a confirmed past mistake is rejected
    (not just discouraged via the prompt)."""
    text_toks = _toks(spec_text)
    if not text_toks:
        return []
    out = []
    for ls in (active_lessons or []):
        if ls.get("status") != "active" or ls.get("polarity") != "negative":
            continue
        ap_toks = _toks(ls.get("antipattern", ""))
        if not ap_toks:
            continue
        if len(text_toks & ap_toks) / len(ap_toks) >= 0.6:
            out.append("spec repeats a confirmed past mistake: "
                       + (ls.get("antipattern") or "").strip())
    return out


# ── #8 north-star metric (best-effort, per tenant) ───────────────────
def tenant_repeat_mistake_rate(tenant_id: str) -> float | None:
    """Best-effort: the tenant's repeat-mistake rate from lesson_events.
    None on flag-off / failure. Emit from the maintenance cron / a dashboard."""
    if not lessons_enabled(tenant_id) or not tenant_id:
        return None
    try:
        with _tenant_cursor(tenant_id) as cur:
            _ensure_schema(cur)
            cur.execute("SELECT trigger_key FROM lesson_events WHERE tenant_id = %s ORDER BY id", (tenant_id,))  # explicit: the owner login bypasses RLS
            evs = [{"trigger_key": r["trigger_key"]} for r in (cur.fetchall() or [])]
        return repeat_mistake_rate(evs)
    except Exception as e:  # noqa: BLE001
        print(f"[lessons] metric failed (non-fatal): {e}", flush=True)
        return None
