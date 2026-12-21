"""v2/spec_library.py — auto-extract templates on merge, search on intake.

Goal (week 6): every successfully-merged spec becomes a reusable
template. When a customer's next task looks similar to one they (or
the platform) shipped before, the agent suggests "you've done this
before — start from the working version?" and pre-fills the spec.

Two operations
--------------
  extract_from_spec(spec_id)
      Called when a spec's last PR opens (success path in
      claude_runner). Reads the spec + todos + first PR url and
      writes one row to `spec_templates` with kind='private'
      (customer can promote later via admin).

  search_for_intake(user_message, tenant_id, limit=5)
      Called from spec_orchestrator before generate_spec(). Returns
      a list of (score, template) candidates whose similarity to the
      user's message is above a tunable threshold. MVP uses Postgres
      full-text search; embeddings are queued for v2.

Hard rules
----------
* Tenant isolation by default. A 'private' template is visible only
  to its owning tenant. 'customer_shared' is visible across the
  customer's projects. 'public' is platform-wide (operator-vetted).
* Never auto-suggest a template the user has already accepted/
  rejected for the same intent in the last 24h (prevents annoying
  "did you mean...?" loops).
* Extraction is fail-soft: any DB or shape mismatch logs and
  returns. The PR opening must never be blocked by template logic.

Schema (migration 031)
----------------------
  id TEXT PK, source_spec_id, tenant_id, project_id,
  kind ('public','customer_shared','private'),
  title, description, scope_summary, todos_json (JSONB),
  success_signal (JSONB), share_count, fork_count,
  created_at, archived_at
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Optional

import db
from observability.logging import get_logger

_log = get_logger("squadcode.spec_library")


# Minimum FTS rank to consider a template a match. Tunable per-tenant
# later; for MVP a single env-tunable threshold is enough.
_MATCH_THRESHOLD = 0.1


@dataclass(frozen=True)
class TemplateMatch:
    template_id: str
    title: str
    description: str
    todo_count: int
    score: float
    last_used: Optional[str] = None
    pr_url: str = ""
    outcome: str = "worked"        # worked | did_not_work (Phase 8 negative entries)
    why: str = ""
    followup: str = ""


def _mh(op: str, **kw) -> None:
    try:
        from v2 import memory_health as _m  # noqa: PLC0415
        _m.record("spec_library", op, **kw)
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="spec_library.py:78", error=type(_swallowed).__name__)
        pass


def record_negative(spec_id: str, *, why: str, followup: str = "",
                    followup_ref: str = "") -> Optional[str]:
    """Phase 8: a 'what did NOT work' entry. Written when a later request proves
    an attempt did not fix the customer's problem (the repeat step / auto-review
    recurrence). Same table, success_signal.outcome='did_not_work' (no
    migration); one negative row per source spec (idempotent: a second call
    refreshes why/follow-up). Never raises."""
    if not spec_id:
        return None
    try:
        existing = db.fetch_one(
            "SELECT id FROM spec_templates WHERE source_spec_id = %s "
            "AND success_signal->>'outcome' = 'did_not_work' LIMIT 1", (spec_id,))
        spec = db.fetch_one(
            "SELECT id, tenant_id, user_message, analysis, state FROM specs WHERE id = %s", (spec_id,))
        if not spec:
            return None
        a = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        prs = sorted({str(x.get("url")) for x in ((a.get("success_gate") or {}).get("prs") or [])
                      if isinstance(x, dict) and x.get("url")})
        sig = {"outcome": "did_not_work", "why": (why or "")[:400], "followup": (followup or "")[:400],
               "followup_ref": followup_ref, "pr_urls": prs[:6], "state": spec.get("state")}
        if existing:
            db.execute("UPDATE spec_templates SET success_signal = %s::jsonb WHERE id = %s",
                       (json.dumps(sig, ensure_ascii=False), existing["id"]))
            return existing["id"]
        new_id = "tpl_" + uuid.uuid4().hex[:16]
        db.execute(
            "INSERT INTO spec_templates (id, source_spec_id, tenant_id, kind, title, description, "
            "scope_summary, todos_json, success_signal) VALUES (%s,%s,%s,'private',%s,%s,%s,'[]'::jsonb,%s::jsonb)",
            (new_id, spec_id, spec.get("tenant_id") or "", _truncate(spec.get("user_message"), 80),
             _truncate(a.get("intent") or spec.get("user_message"), 400),
             _truncate(spec.get("user_message"), 1200), json.dumps(sig, ensure_ascii=False)))
        _mh("negative_write", tenant_id=spec.get("tenant_id"), spec_id=spec_id)
        return new_id
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_library.negative.failed", spec_id=spec_id[:12], error=str(e)[:200])
        try:
            from v2 import memory_health as _m  # noqa: PLC0415
            _m.error("spec_library", e, spec_id=spec_id)
        except Exception as _swallowed:  # noqa: BLE001
            _log.debug("best_effort_swallowed", where="spec_library.py:122", error=type(_swallowed).__name__)
            pass
        return None


# ─────────────────────────────────────────────────────────────────────
# Auto-extract
# ─────────────────────────────────────────────────────────────────────


def extract_from_spec(
    spec_id: str,
    *,
    pr_url: str = "",
    triggered_by: str = "agent",
) -> Optional[str]:
    """Materialize a spec_templates row from a successfully-completed
    spec. Returns the new template id, or None on failure (which is
    swallowed; PR open MUST NOT fail because of templating).

    Skips if a template was already extracted for this source spec.
    Idempotent.
    """
    if not spec_id:
        return None
    try:
        # Already extracted?
        existing = db.fetch_one(
            "SELECT id FROM spec_templates WHERE source_spec_id = %s LIMIT 1",
            (spec_id,),
        )
        if existing:
            _log.info("spec_library.extract.skipped",
                      reason="already_extracted",
                      spec_id=spec_id[:12], template_id=existing["id"])
            return existing["id"]

        # Read the spec + its todos.  `specs` doesn't have title/summary
        # columns — derive them from user_message + analysis at extract
        # time. The schema uses: user_message (raw input), analysis
        # (LLM-produced narrative), acceptance_criteria, scope_hint.
        spec = db.fetch_one(
            """
            SELECT s.id, s.user_message, s.analysis, s.acceptance_criteria,
                   s.scope_hint, s.session_id,
                   COALESCE(s.tenant_id, v.tenant_id) AS tenant_id
              FROM specs s
              LEFT JOIN v2_sessions v ON v.id = s.session_id
             WHERE s.id = %s
            """,
            (spec_id,),
        )
        if not spec:
            return None
        tenant_id = spec.get("tenant_id") or ""
        title         = _truncate(spec.get("user_message"), 80)
        description   = _truncate(spec.get("analysis"), 400) or _truncate(spec.get("user_message"), 400)
        scope_summary = _truncate(spec.get("scope_hint"), 1200) or _truncate(spec.get("user_message"), 1200)

        todos = db.fetch_all(
            """
            SELECT id, description, project_ids, state
              FROM todos WHERE spec_id = %s ORDER BY order_idx, created_at
            """,
            (spec_id,),
        )
        # Generalise the todos: drop ids + tenant-specific data, keep
        # the description shape that worked. Customers see this when
        # accepting a remix, so it should read like a generic spec.
        todos_json = []
        for t in todos:
            if (t.get("state") or "") not in ("completed", "skipped"):
                # Don't lock in incomplete todos — they're not a
                # "working version" of anything.
                continue
            pids = t.get("project_ids") or []
            todos_json.append({
                "description": (t.get("description") or "")[:1000],
                "project_ids": pids if isinstance(pids, list) else [],
            })

        if not todos_json:
            _log.info("spec_library.extract.skipped",
                      reason="no_completed_todos", spec_id=spec_id[:12])
            return None

        success_signal = {
            "pr_url":       pr_url,
            "session_id":   spec.get("session_id") or "",
            "extracted_by": triggered_by,
        }

        new_id = "tpl_" + uuid.uuid4().hex[:16]
        db.execute(
            """
            INSERT INTO spec_templates
                (id, source_spec_id, tenant_id, kind,
                 title, description, scope_summary,
                 todos_json, success_signal)
            VALUES (%s, %s, %s, 'private',
                    %s, %s, %s,
                    %s::jsonb, %s::jsonb)
            """,
            (
                new_id, spec_id, tenant_id,
                title, description, scope_summary,
                json.dumps(todos_json),
                json.dumps(success_signal),
            ),
        )
        _log.info("spec_library.extracted",
                  template_id=new_id, spec_id=spec_id[:12],
                  tenant=tenant_id[:16], n_todos=len(todos_json))
        _mh("write", tenant_id=tenant_id, spec_id=spec_id, n=len(todos_json))
        return new_id
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_library.extract.failed",
                     spec_id=spec_id[:12], error=str(e)[:200])
        return None


def _truncate(s: Any, n: int) -> str:
    """Coerce to a flat string and truncate. Accepts str / dict / list /
    None — the JSONB columns on `specs` come back as dicts so we need
    to render them before slicing."""
    if s is None:
        return ""
    if isinstance(s, (dict, list)):
        try:
            s = json.dumps(s, ensure_ascii=False)
        except Exception:
            s = str(s)
    if not isinstance(s, str):
        s = str(s)
    s = s.strip()
    return s[:n]


# ─────────────────────────────────────────────────────────────────────
# Search at intake
# ─────────────────────────────────────────────────────────────────────


def search_for_intake(
    *,
    user_message: str,
    tenant_id: str,
    limit: int = 5,
) -> list[TemplateMatch]:
    """Return up to `limit` templates whose text matches the user's
    incoming task. Ordered by score descending. Empty result =
    no template above the threshold; caller should generate a fresh
    spec.

    Search scope:
      * tenant's own private templates
      * customer_shared templates from the same tenant
      * public templates (platform-wide; future: operator-curated)

    MVP uses Postgres FTS (ts_rank). When v2 ships embeddings, this
    function's signature stays the same — only the inner query
    swaps.
    """
    msg = (user_message or "").strip()
    if not msg or len(msg) < 4:
        return []
    if not tenant_id:
        return []
    # Phase 8: English-only FTS never matched an Arabic request. Rank the
    # tenant's templates (positive AND 'did not work') with the shared
    # Arabic-aware similarity; FTS stays as the fallback for an empty result.
    try:
        from v2 import text_sim as _ts  # noqa: PLC0415
        cand = db.fetch_all(
            "SELECT t.id, t.title, t.description, t.scope_summary, t.todos_json, t.success_signal "
            "FROM spec_templates t WHERE t.archived_at IS NULL AND ((t.kind IN ('private','customer_shared') "
            "AND t.tenant_id = %s) OR t.kind = 'public') ORDER BY t.created_at DESC LIMIT 500",
            (tenant_id,))
        ranked = []
        for r in cand or []:
            hay = " ".join(str(r.get(k) or "") for k in ("title", "description", "scope_summary"))
            s = _ts.similarity(msg, hay)
            if s >= _SIM_THRESHOLD:
                ranked.append((s, r))
        ranked.sort(key=lambda x: x[0], reverse=True)
        out_sim = [_to_match(r, s) for s, r in ranked[:limit]]
        _mh("read", tenant_id=tenant_id, n=len(cand or []), detail={"hits": len(out_sim)})
        if out_sim:
            return out_sim
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_library.search_sim.failed", error=str(e)[:200])

    try:
        rows = db.fetch_all(
            """
            SELECT
                t.id,
                t.title,
                t.description,
                t.todos_json,
                t.success_signal,
                ts_rank(
                    to_tsvector('english',
                        COALESCE(t.title,'') || ' ' ||
                        COALESCE(t.description,'') || ' ' ||
                        COALESCE(t.scope_summary,'')
                    ),
                    plainto_tsquery('english', %s)
                ) AS score
              FROM spec_templates t
             WHERE t.archived_at IS NULL
               AND (
                   (t.kind = 'private'         AND t.tenant_id = %s) OR
                   (t.kind = 'customer_shared' AND t.tenant_id = %s) OR
                   (t.kind = 'public')
               )
               AND to_tsvector('english',
                       COALESCE(t.title,'') || ' ' ||
                       COALESCE(t.description,'') || ' ' ||
                       COALESCE(t.scope_summary,'')
                   ) @@ plainto_tsquery('english', %s)
            ORDER BY score DESC
            LIMIT %s
            """,
            (msg, tenant_id, tenant_id, msg, limit),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_library.search.failed", error=str(e)[:200])
        return []

    out: list[TemplateMatch] = []
    for r in rows:
        score = float(r.get("score") or 0.0)
        if score < _MATCH_THRESHOLD:
            continue
        todos = r.get("todos_json") or []
        if isinstance(todos, str):
            try:
                todos = json.loads(todos)
            except Exception:
                todos = []
        sig = r.get("success_signal") or {}
        if isinstance(sig, str):
            try:
                sig = json.loads(sig)
            except Exception:
                sig = {}
        out.append(TemplateMatch(
            template_id=r["id"],
            title=r.get("title") or "",
            description=r.get("description") or "",
            todo_count=len(todos) if isinstance(todos, list) else 0,
            score=score,
            pr_url=str(sig.get("pr_url") or ""),
        ))
    return out


_SIM_THRESHOLD = 0.4


def _to_match(r: dict, score: float) -> TemplateMatch:
    todos = r.get("todos_json") or []
    if isinstance(todos, str):
        try:
            todos = json.loads(todos)
        except Exception as _swallowed:
            _log.debug("best_effort_swallowed", where="spec_library.py:388", error=type(_swallowed).__name__)
            todos = []
    sig = r.get("success_signal") or {}
    if isinstance(sig, str):
        try:
            sig = json.loads(sig)
        except Exception as _swallowed:
            _log.debug("best_effort_swallowed", where="spec_library.py:394", error=type(_swallowed).__name__)
            sig = {}
    neg = str(sig.get("outcome") or "") == "did_not_work"
    return TemplateMatch(
        template_id=r["id"], title=r.get("title") or "", description=r.get("description") or "",
        todo_count=len(todos) if isinstance(todos, list) else 0, score=float(score),
        pr_url=str(sig.get("pr_url") or ", ".join(sig.get("pr_urls") or [])),
        outcome="did_not_work" if neg else "worked", why=str(sig.get("why") or ""),
        followup=str(sig.get("followup") or ""))


def format_match_suggestion(matches: list[TemplateMatch]) -> str:
    """Human-readable nudge for the customer when we find a match.
    Plain prose, customer-facing, never exposes ids/tech details."""
    matches = [m for m in (matches or []) if m.outcome != "did_not_work"]
    if not matches:
        return ""
    top = matches[0]
    base = (
        f"💡 This looks similar to *{top.title or 'a previous spec'}* "
        f"— {top.todo_count} todos, you shipped it before"
    )
    if top.pr_url:
        base += f" ({top.pr_url})"
    base += ".\nReply *reuse* to start from that one, or just send your task as usual."
    return base


def reference_block(matches: list[TemplateMatch]) -> str:
    """Internal (spec-gen-facing) reference block from the top match — injected
    into the generator so it reuses a proven prior spec's shape instead of
    starting cold. Distinct from format_match_suggestion (customer-facing).
    Returns "" when there's no usable match."""
    if not matches:
        return ""
    pos = [m for m in matches if m.outcome != "did_not_work" and (m.title or m.description)]
    neg = [m for m in matches if m.outcome == "did_not_work" and (m.title or m.description)]
    lines: list = []
    if neg:
        lines.append("## WHAT DID NOT WORK — tried before on a similar request (do NOT repeat)")
        for m in neg[:3]:
            lines.append(f"- \"{m.title}\"" + (f" — {m.description[:200]}" if m.description else "")
                         + (f" [PRs {m.pr_url}]" if m.pr_url else "")
                         + (f" — why it failed: {m.why[:200]}" if m.why else "")
                         + (f" — the customer came back with: «{m.followup[:200]}»" if m.followup else ""))
        lines.append("Do not re-apply those approaches; find what they missed.")
    if pos:
        top = pos[0]
        if lines:
            lines.append("")
        lines += [
            "## Similar past spec (reuse where it fits)",
            f"You shipped a close match before: \"{top.title}\""
            + (f" — {top.description}" if top.description else "")
            + (f" ({top.todo_count} todos)" if top.todo_count else "")
            + (f" [PR {top.pr_url}]" if top.pr_url else "")
            + ".",
            "Prefer the approach/scope that already worked; only diverge where THIS "
            "request genuinely differs.",
        ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Read for an admin/inspection endpoint
# ─────────────────────────────────────────────────────────────────────


def list_templates(
    *,
    tenant_id: str = "",
    kind: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List templates filtered by tenant or kind. Used by admin UI."""
    where = ["archived_at IS NULL"]
    params: list[Any] = []
    if tenant_id:
        where.append("tenant_id = %s")
        params.append(tenant_id)
    if kind:
        where.append("kind = %s")
        params.append(kind)
    sql = (
        "SELECT id, source_spec_id, tenant_id, kind, title, description, "
        "       share_count, fork_count, created_at "
        "  FROM spec_templates WHERE " + " AND ".join(where) +
        " ORDER BY created_at DESC LIMIT %s"
    )
    params.append(limit)
    try:
        return db.fetch_all(sql, tuple(params))
    except Exception:
        return []
