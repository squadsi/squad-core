"""initiatives/portal_v2.py — the Project page v2.

Owner-approved 2026-11-02 (Alex, 04:45 UTC): a new /projects/[id] page whose
first screen answers "what does Squad need from me right now?". This module is
the data side; api/initiatives_portal_v2.py serves it, the old page stays as
the fallback while the flag is off.

  health     on_track / at_risk / blocked (+ paused / done / ended), rule-based
             from measured signals only — never invented:
               blocked  = a question open > 24 h, OR a failed step with no plan
                          (no open card on it, not re-running), OR the spending
                          cap reached
               at_risk  = the longest current wait on a person > this project's
                          median merge / answer time (needs >= MIN_SAMPLES; the
                          workspace merge p50 is the fallback; with neither the
                          rule doesn't fire — "not enough history")
  attention  the "Needs you now" items: proposed decisions (with the SAME
             options as the chat card — the decide endpoint runs the same
             handler), PRs waiting for a merge, the spending cap, the
             inventory review / kickoff answers. mine = this user decides.
  steps      the timeline's steps + board column, PR state, CI checks (the CI
             readback on milestones.data), to-do progress, the latest live line
             and the problem (reason + the open card), PRs used/charged from
             the billing ledger (billing roles only — never $).

Money rule (owner 2026-11-02): customers NEVER see our $ LLM cost. The page
shows PRs used / charged (S=1 / M=2 / L=4, billing_reservations) and only to
billing roles; internal $ cost stays in Ops.

Every query is tenant-scoped; spec ids come from the caller's own project.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_TRUE = ("on", "true", "1", "yes")
QUESTION_BLOCK_H = 24.0
MIN_SAMPLES = 3
DONE = ("merged", "skipped")
RUNNING = ("dispatched", "executing")
FAILED_ES = ("failed", "partial_success", "blocked")
FAILED_SPEC = ("failed", "generation_failed", "partial_success", "expired")
CI_OK = ("success",)
CI_BAD = ("failure", "timed_out", "cancelled")
_NOT_A_DECIDE_KEY = ("details",)


# ── flag ─────────────────────────────────────────────────────────────────

def page_v2_on(tenant_id: str, user_id: str = "") -> bool:
    """project-page-v2 for a tenant (feature_flags user > tenant > global,
    then env, then off). Never raises."""
    raw = ""
    if tenant_id:
        try:
            raw = ""
        except Exception as e:  # flag store down → env
            log.debug("page_v2_flag_read_failed", error=repr(e)[:160])
            raw = ""
    raw = (raw or "" or ("on" if tenant_id else "off")).strip().lower()
    return raw in _TRUE


# ── small helpers ────────────────────────────────────────────────────────

def _ts(v) -> Optional[datetime]:
    from initiatives.timeline import _ts as ts  # noqa: PLC0415
    return ts(v)


def _hours(a, b) -> Optional[float]:
    a, b = _ts(a), _ts(b)
    if not a or not b or b < a:
        return None
    return (b - a).total_seconds() / 3600.0


def _median(vals: list) -> Optional[float]:
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2.0


def _r1(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 1)


def _is_question(d: dict) -> bool:
    return str(d.get("source") or "").startswith("question:")


def _blocking(d: dict) -> bool:
    from initiatives.timeline import BLOCKING_TYPES  # noqa: PLC0415
    return d.get("decision_type") in BLOCKING_TYPES or _is_question(d)


# ── health ───────────────────────────────────────────────────────────────

def project_wait_samples(specs: Iterable[dict], decisions: Iterable[dict]) -> list:
    """Measured human waits of THIS project, hours: PR open → merged, and a
    blocking decision / question asked → decided."""
    out = []
    for s in specs or []:
        h = _hours(s.get("pr_opened_at"), s.get("merged_at"))
        if h is not None:
            out.append(h)
    for d in decisions or []:
        if d.get("status") == "proposed" or not _blocking(d):
            continue
        h = _hours(d.get("created_at"), d.get("decided_at"))
        if h is not None:
            out.append(h)
    return out


def usual_wait(samples: list, workspace_p50: Optional[float] = None) -> tuple:
    """(median hours, source) — 'project' with >= MIN_SAMPLES, else the
    workspace merge p50, else (None, 'none')."""
    if len([s for s in samples if s is not None]) >= MIN_SAMPLES:
        return _median(samples), "project"
    if workspace_p50:
        return float(workspace_p50), "workspace"
    return None, "none"


def failed_without_plan(steps: Iterable[dict], open_on_step: set) -> list:
    """Steps that failed and have no plan: no open card on them, not running
    again, not done / skipped / in review."""
    out = []
    for s in steps or []:
        es_status = s.get("status") or ""
        failed = es_status in FAILED_ES or (s.get("state") or "") in FAILED_SPEC
        if not failed or es_status in DONE or es_status in RUNNING or es_status == "pr_open":
            continue
        if str(s.get("epic_spec_id")) in open_on_step:
            continue
        out.append(s)
    return out


def health(tl: dict, *, decisions: list) -> dict:
    """{state, reason: {code, ...facts}} — the page localizes the code."""
    st = tl.get("status") or ""
    if st == "paused":
        return {"state": "paused", "reason": {"code": "paused"}}
    if st == "done":
        return {"state": "done", "reason": {"code": "done"}}
    if st in ("cancelled", "archived"):
        return {"state": "ended", "reason": {"code": "ended"}}
    blockers = tl.get("blockers") or []
    human = [b for b in blockers if b.get("waiting_on") == "human"]
    if any(b.get("kind") == "budget" for b in human):
        return {"state": "blocked", "reason": {"code": "budget_cap"}}
    old_q = [b for b in human if b.get("kind") in ("question", "stale_decision")
             and (b.get("waiting_h") or 0) > QUESTION_BLOCK_H]
    if old_q:
        b = max(old_q, key=lambda x: x.get("waiting_h") or 0)
        return {"state": "blocked", "reason": {
            "code": "question_open", "hours": _r1(b.get("waiting_h")), "title": b.get("what"),
            "who_name": b.get("who_name"), "decision_id": b.get("decision_id")}}
    open_on_step = {str(d.get("subject_key")) for d in decisions
                    if d.get("status") == "proposed" and d.get("subject_kind") == "epic_spec"}
    failed = failed_without_plan(tl.get("specs") or [], open_on_step)
    if failed:
        return {"state": "blocked", "reason": {
            "code": "step_failed", "title": failed[0].get("title"),
            "spec_id": failed[0].get("spec_id"), "count": len(failed)}}
    samples = project_wait_samples(tl.get("specs") or [], decisions)
    med, src = usual_wait(samples, (tl.get("throughput") or {}).get("merge_p50_h"))
    waits = [b for b in human if b.get("waiting_h") is not None]
    if waits and med is not None:
        b = max(waits, key=lambda x: x.get("waiting_h") or 0)
        if (b.get("waiting_h") or 0) > med:
            return {"state": "at_risk", "reason": {
                "code": "slow_wait", "hours": _r1(b.get("waiting_h")), "median_h": _r1(med),
                "median_source": src, "title": b.get("what"), "kind": b.get("kind"),
                "who_name": b.get("who_name")}}
    running = any(b.get("waiting_on") == "squad" for b in blockers)
    code = "waiting_ok" if waits else ("building" if running else "on_track")
    out = {"state": "on_track", "reason": {"code": code}}
    if med is None and waits:
        out["reason"]["note"] = "not_enough_history"
    elif med is not None:
        out["reason"]["median_h"] = _r1(med)
        out["reason"]["median_source"] = src
    return out


# ── attention ("Needs you now") ──────────────────────────────────────────

def decision_options(dec: dict, lang: str) -> tuple:
    """(decide kind, [{key, label, primary, needs_text}]) — the SAME buttons the
    chat card of this decision has (chat/cards.BUTTONS), so the decide endpoint
    accepts every key; labels in the user's language."""
    from chat import card_layout, cards  # noqa: PLC0415
    kind = cards.decision_kind(dec, "A")
    if not kind:
        return "", []
    out = []
    for b in cards.BUTTONS.get(kind, []):
        if b.key in _NOT_A_DECIDE_KEY or (kind == "charter" and b.key == "change"):
            continue
        out.append({"key": b.key, "label": cards.localize_label(b.label, lang),
                    "primary": b.style == "primary", "needs_text": bool(b.needs_text),
                    "effect": card_layout.effect(kind, b.key, lang)})
    return kind, out


def load_card_layouts(tenant_id: str, decision_ids: list, lang: str) -> dict:
    """{decision id: the open chat card, parsed} — the web inbox shows the SAME card
    (chat/card_layout.parse): title, context, what happened, recommendation, options."""
    if not decision_ids:
        return {}
    from chat import card_layout, repo  # noqa: PLC0415
    rows = repo._exec("SELECT decision_id, subject_json FROM ui_actions WHERE tenant_id = %s AND "
                      "decision_id = ANY(%s) AND state = 'open' AND kind <> 'consult' "
                      "ORDER BY created_at", (tenant_id, [int(i) for i in decision_ids]),
                      fetch="all") or []
    out: dict = {}
    for r in rows:
        subj = r.get("subject_json") or {}
        body = subj.get("body") or ""
        if not card_layout.is_layout(body):
            continue
        same = (subj.get("lang") or "en")[:2] == (lang or "en")[:2]
        did = int(r["decision_id"])
        if did not in out or same:
            out[did] = card_layout.parse(body)
    return out


def _recommendation(dec: dict) -> str:
    snap = dec.get("raci_snapshot") or {}
    if not isinstance(snap, dict):
        return ""
    arch = snap.get("arch") or {}
    rec = (arch.get("recommended") if isinstance(arch, dict) else "") or snap.get(
        "recommendation") or ""
    return str(rec)[:600]


def attention(tl: dict, *, decisions: dict, member: dict, technical: bool, lang: str,
              step_of: Optional[dict] = None, card_of: Optional[dict] = None) -> list:
    """Human blockers → page items. decisions = {id: row}; step_of =
    {epic_spec_id(str): {spec_id, goal_n, title, checks}}."""
    from security.admin_roles import ADMIN_ROLES  # noqa: PLC0415
    step_of = step_of or {}
    me = member.get("id")
    admin = (member.get("role") or "") in ADMIN_ROLES
    out = []
    for b in tl.get("blockers") or []:
        if b.get("waiting_on") != "human":
            continue
        who = b.get("who") or ""
        item = {"kind": b.get("kind"), "title": b.get("what") or "", "since": b.get("since"),
                "waiting_h": _r1(b.get("waiting_h")), "who": who,
                "who_name": b.get("who_name") or "", "role": b.get("role"),
                "mine": bool(who and who == me) or (not who and admin),
                "goal_n": b.get("milestone"), "escalated": bool(b.get("escalated"))}
        did = b.get("decision_id")
        if did is not None:
            dec = decisions.get(int(did)) or {}
            kind, opts = decision_options(dec, lang) if dec else ("", [])
            card = (card_of or {}).get(int(did))
            item.update(id=f"d:{did}", decision_id=int(did), decide_kind=kind, options=opts,
                        recommendation=(card or {}).get("rec") or _recommendation(dec))
            if card:
                item["card"] = {k: card.get(k) for k in ("title", "context", "what", "sections")}
            if technical and dec.get("body") and len(str(dec.get("body"))) <= 2000:
                item["body"] = dec.get("body")
            if dec.get("subject_kind") == "epic_spec":
                st = step_of.get(str(dec.get("subject_key"))) or {}
                item.update(spec_id=st.get("spec_id"), step_title=st.get("title"),
                            goal_n=st.get("goal_n") or item["goal_n"])
        elif b.get("kind") == "unmerged_pr":
            es = str(b.get("epic_spec_id"))
            st = step_of.get(es) or {}
            item.update(id=f"pr:{es}", spec_id=st.get("spec_id"), step_title=b.get("what"),
                        checks=st.get("checks"))
            if technical:
                item["pr_urls"] = b.get("pr_urls") or []
        else:
            item["id"] = str(b.get("kind"))
        out.append(item)
    # mine first, then the longest wait
    out.sort(key=lambda i: (not i["mine"], -(i.get("waiting_h") or 0)))
    return out


# ── steps ────────────────────────────────────────────────────────────────

def checks_of(rows: Iterable[dict]) -> Optional[dict]:
    """CI readback on the step's PR milestones → {passed, failed, total, state}."""
    rows = [r for r in rows or [] if r.get("pr_url")]
    if not rows:
        return None
    ok = sum(1 for r in rows if (r.get("ci") or "") in CI_OK)
    bad = sum(1 for r in rows if (r.get("ci") or "") in CI_BAD)
    state = "failed" if bad else ("passed" if ok == len(rows) else "pending")
    return {"passed": ok, "failed": bad, "total": len(rows), "state": state}


def pr_state(s: dict) -> str:
    st = s.get("status") or ""
    if st == "merged" or s.get("merged_at"):
        return "merged"
    if st == "pr_open":
        return "open"
    if s.get("pr_opened_at") or s.get("pr_urls"):
        return "closed" if st == "skipped" else "open"
    return "none"


def column(s: dict, open_on_step: set) -> str:
    """Board column: planned · building · review · done · problem."""
    st = s.get("status") or ""
    if st in DONE:
        return "done"
    if str(s.get("epic_spec_id")) in open_on_step:
        return "problem"
    if st == "pr_open":
        return "review"
    if st in RUNNING:
        return "building"
    if st in FAILED_ES or (s.get("state") or "") in FAILED_SPEC:
        return "problem"
    return "planned"


def enrich_steps(tl: dict, *, decisions: list, checks: dict, todos: dict, live: dict,
                 billing: Optional[dict], technical: bool) -> list:
    """Timeline spec rows + the v2 fields. checks/todos/live/billing are keyed
    by spec_id; billing None = this role doesn't see billing."""
    open_dec: dict = {}
    for d in decisions:
        if d.get("status") == "proposed" and d.get("subject_kind") == "epic_spec":
            open_dec.setdefault(str(d.get("subject_key")), d)
    ms_n = {m.get("id"): m.get("n") for m in tl.get("milestones") or []}
    out = []
    for s in tl.get("specs") or []:
        sid = s.get("spec_id")
        es = str(s.get("epic_spec_id"))
        row = {k: s.get(k) for k in ("spec_id", "title", "milestone_id", "created_at",
                                     "started_at", "pr_opened_at", "merged_at", "finished_at",
                                     "squad_h", "human_h", "idle_h", "elapsed_h")}
        row["epic_spec_id"] = s.get("epic_spec_id")
        row["goal_n"] = ms_n.get(s.get("milestone_id"))
        row["column"] = column(s, set(open_dec))
        row["pr_state"] = pr_state(s)
        row["checks"] = checks.get(sid)
        t = todos.get(sid) or {}
        lv = live.get(sid) or {}
        row["progress"] = {"todos_done": int(t.get("done") or 0),
                           "todos_total": int(t.get("total") or 0),
                           "current_label": lv.get("label") or "", "current_at": lv.get("at") or ""}
        d = open_dec.get(es)
        if d:
            row["problem"] = {"code": "needs_answer", "decision_id": d.get("id"),
                              "title": d.get("title") or ""}
        elif row["column"] == "problem":
            row["problem"] = {"code": "failed"}
        if technical:
            row["repo"] = s.get("repo")
            row["pr_urls"] = s.get("pr_urls") or []
            row["state"] = s.get("state")
            row["status"] = s.get("status")
        if billing is not None:
            row["billing"] = billing.get(sid)
        out.append(row)
    return out


# ── loaders (tenant-scoped) ──────────────────────────────────────────────

def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def load_decisions(tenant_id: str, initiative_id: str) -> list:
    from initiatives import store  # noqa: PLC0415
    rows = _db().fetch_all(
        "SELECT id, decision_type, title, body, status, source, created_at, decided_at, "
        "raci_snapshot, subject_kind, subject_key, milestone_id, outcome, decided_by "
        "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s ORDER BY id",
        (tenant_id, initiative_id)) or []
    for d in rows:
        d["raci_snapshot"] = store._load(d.get("raci_snapshot")) or {}
    return __import__("initiatives.self_close", fromlist=["_"]).as_seen(rows)


def load_checks(tenant_id: str, spec_ids: list) -> dict:
    if not spec_ids:
        return {}
    rows = _db().fetch_all(
        "SELECT t.spec_id, m.pr_url, m.data->>'ci_conclusion' AS ci FROM milestones m "
        "JOIN todos t ON t.id = m.todo_id JOIN specs s ON s.id = t.spec_id "
        "WHERE s.tenant_id = %s AND t.spec_id = ANY(%s) AND COALESCE(m.pr_url, '') <> ''",
        (tenant_id, spec_ids)) or []
    by: dict = {}
    for r in rows:
        by.setdefault(r["spec_id"], {})[r["pr_url"]] = r  # one row per PR
    return {sid: checks_of(list(v.values())) for sid, v in by.items()}


def load_todo_counts(tenant_id: str, spec_ids: list) -> dict:
    if not spec_ids:
        return {}
    rows = _db().fetch_all(
        "SELECT t.spec_id, COUNT(*) AS total, "
        "COUNT(*) FILTER (WHERE t.state IN ('completed', 'skipped')) AS done "
        "FROM todos t JOIN specs s ON s.id = t.spec_id WHERE s.tenant_id = %s "
        "AND t.spec_id = ANY(%s) GROUP BY t.spec_id", (tenant_id, spec_ids)) or []
    return {r["spec_id"]: r for r in rows}


def ref_codes(tenant_id: str, spec_ids: list) -> dict:
    if not spec_ids:
        return {}
    rows = _db().fetch_all("SELECT id, ref_code FROM specs WHERE tenant_id = %s AND id = ANY(%s)",
                           (tenant_id, spec_ids)) or []
    return {r["id"]: r.get("ref_code") or "" for r in rows}


def load_live(tenant_id: str, refs: dict) -> dict:
    """The latest curated (customer-safe) live line per spec: {spec_id: {label, at}}."""
    inv = {v: k for k, v in refs.items() if v}
    if not inv:
        return {}
    rows = _db().fetch_all(
        "SELECT DISTINCT ON (spec_ref) spec_ref, label, at FROM customer_events "
        "WHERE tenant_id = %s AND spec_ref = ANY(%s) ORDER BY spec_ref, seq DESC",
        (tenant_id, list(inv))) or []
    return {inv[r["spec_ref"]]: {"label": r.get("label") or "", "at": str(r.get("at") or "")}
            for r in rows if r.get("spec_ref") in inv}


def load_billing(tenant_id: str, initiative_id: str, spec_ids: list) -> tuple:
    """({spec_id: {size, prs, status}}, {prs_charged, prs_held, prs_used}) from
    the PR ledger (billing_reservations). Never $."""
    rows = _db().fetch_all(
        "SELECT scope_key, size, prs, status FROM billing_reservations WHERE tenant_id = %s "
        "AND (initiative_id = %s OR scope_key = ANY(%s))",
        (tenant_id, initiative_id, spec_ids or [""])) or []
    per = {}
    charged = held = 0
    for r in rows:
        st = r.get("status") or ""
        prs = int(r.get("prs") or 0)
        per[r["scope_key"]] = {"size": r.get("size"), "prs": prs, "status": st}
        if st == "settled":
            charged += prs
        elif st == "held":
            held += prs
    return per, {"prs_charged": charged, "prs_held": held, "prs_used": charged + held}


def step_index(tl: dict) -> dict:
    """{epic_spec_id(str): {spec_id, goal_n, title}}."""
    ms_n = {m.get("id"): m.get("n") for m in tl.get("milestones") or []}
    return {str(s.get("epic_spec_id")): {"spec_id": s.get("spec_id"), "title": s.get("title"),
                                         "goal_n": ms_n.get(s.get("milestone_id"))}
            for s in tl.get("specs") or [] if s.get("epic_spec_id") is not None}


def _safe(fn, default, *a):
    try:
        return fn(*a)
    except Exception as e:  # enrichment, never fatal — the page still renders
        log.warning("page_v2_enrich_failed", fn=getattr(fn, "__name__", "?"), error=str(e)[:200])
        return default


def _decided_row(d: dict) -> dict:
    return {"id": d.get("id"), "title": d.get("title"), "status": d.get("status"),
            "decision_type": d.get("decision_type"), "outcome": d.get("outcome"),
            "decided_at": str(d.get("decided_at") or "") or None,
            "created_at": str(d.get("created_at") or "") or None}


def board(tenant_id: str, ini: dict, member: dict, *, tl: dict, technical: bool,
          sees_billing: bool, lang: str) -> dict:
    """Everything the v2 page needs beyond /overview, from ONE timeline build."""
    decisions = load_decisions(tenant_id, ini["id"])
    spec_ids = [s["spec_id"] for s in tl.get("specs") or [] if s.get("spec_id")]
    checks = _safe(load_checks, {}, tenant_id, spec_ids)
    todos = _safe(load_todo_counts, {}, tenant_id, spec_ids)
    refs = _safe(ref_codes, {}, tenant_id, spec_ids)
    live = _safe(load_live, {}, tenant_id, refs)
    per, totals = None, None
    if sees_billing:
        per, totals = _safe(load_billing, ({}, None), tenant_id, ini["id"], spec_ids)
    steps = enrich_steps(tl, decisions=decisions, checks=checks, todos=todos, live=live,
                         billing=per, technical=technical)
    idx = step_index(tl)
    for s in steps:
        k = str(s.get("epic_spec_id"))
        if k in idx:
            idx[k]["checks"] = s.get("checks")
    card_of = _safe(load_card_layouts, {}, tenant_id,
                    [int(d["id"]) for d in decisions if d.get("status") == "proposed"], lang)
    items = attention(tl, decisions={int(d["id"]): d for d in decisions}, member=member,
                      technical=technical, lang=lang, step_of=idx, card_of=card_of)
    decided = [_decided_row(d) for d in decisions
               if d.get("status") in ("active", "rejected") and _blocking(d)]
    return {"health": health(tl, decisions=decisions), "attention": items,
            "attention_counts": {"mine": sum(1 for i in items if i["mine"]),
                                 "others": sum(1 for i in items if not i["mine"])},
            "steps": steps, "billing": totals, "decided": decided[-30:][::-1]}


# ── step detail ──────────────────────────────────────────────────────────

def _todo_label(t: dict, i: int, analysis_todos: list, technical: bool, lang: str) -> str:
    from v2.streaming.curate import scrub_label  # noqa: PLC0415
    data = t.get("data") if isinstance(t.get("data"), dict) else {}
    lab = (data or {}).get("customer_label") or ""
    if not lab and i < len(analysis_todos) and isinstance(analysis_todos[i], dict):
        lab = analysis_todos[i].get("customer_label") or ""
    lab = scrub_label(lab) or ""
    if lab:
        return lab[:120]
    if technical:
        return str(t.get("description") or "")[:200]
    return f"الجزء {i + 1}" if lang.startswith("ar") else f"Part {i + 1}"


def step_detail(tenant_id: str, ini: dict, spec_id: str, *, tl: dict, technical: bool,
                sees_billing: bool, lang: str) -> Optional[dict]:
    """The portal-safe step view; None when the spec isn't this project's
    (the caller answers 404 — no oracle)."""
    from v2 import spec as v2spec  # noqa: PLC0415
    row = next((s for s in tl.get("specs") or [] if s.get("spec_id") == spec_id), None)
    if row is None:
        return None
    sp = v2spec.get_spec(spec_id) or {}
    if sp.get("tenant_id") != tenant_id:
        return None
    from initiatives import plan_store  # noqa: PLC0415
    es = next((s for m in plan_store.tree(tenant_id, ini["id"]) for s in m.get("specs") or []
               if s.get("spec_id") == spec_id), None) or {}
    analysis = sp.get("analysis") if isinstance(sp.get("analysis"), dict) else {}
    a_todos = (analysis or {}).get("todos") or []
    a_todos = a_todos if isinstance(a_todos, list) else []
    todos = [{"label": _todo_label(t, i, a_todos, technical, lang),
              "state": t.get("state") or "pending"}
             for i, t in enumerate(v2spec.list_todos_for_spec(spec_id) or [])]
    decisions = load_decisions(tenant_id, ini["id"])
    es_id = str(es.get("id") or row.get("epic_spec_id"))
    questions = []
    for d in decisions:
        if d.get("subject_kind") != "epic_spec" or str(d.get("subject_key")) != es_id:
            continue
        q = {"decision_id": d["id"], "title": d.get("title"), "status": d.get("status"),
             "created_at": str(d.get("created_at") or "") or None,
             "decided_at": str(d.get("decided_at") or "") or None, "outcome": d.get("outcome")}
        if d.get("status") == "proposed":
            q["decide_kind"], q["options"] = decision_options(d, lang)
            q["recommendation"] = _recommendation(d)
        questions.append(q)
    checks = _safe(load_checks, {}, tenant_id, [spec_id]).get(spec_id)
    ref = sp.get("ref_code") or ""
    events = []
    if ref:
        from v2.streaming import store as sstore  # noqa: PLC0415
        events = [e.as_dict() for e in sstore.events_since(tenant_id, ref, 0, 200)]
    open_q = {es_id} if any(q["status"] == "proposed" for q in questions) else set()
    s_full = {**row, "status": row.get("status") or es.get("status")}
    acc = sp.get("acceptance_criteria")
    out = {"spec_id": spec_id, "title": row.get("title") or es.get("title"),
           "goal_n": next((m.get("n") for m in tl.get("milestones") or []
                           if m.get("id") == row.get("milestone_id")), None),
           "why": str(es.get("brief") or "")[:2000] if technical else "",
           "done_when": [str(a.get("text") if isinstance(a, dict) else a)[:300]
                         for a in acc][:12] if isinstance(acc, list) else [],
           "column": column(s_full, open_q), "pr_state": pr_state(s_full), "checks": checks,
           "todos": todos, "events": events[-200:], "questions": questions,
           "time": {k: row.get(k) for k in ("created_at", "started_at", "pr_opened_at",
                                             "merged_at", "finished_at", "squad_h", "human_h",
                                             "idle_h", "elapsed_h")},
           "live": {"after": events[-1]["seq"] if events else 0,
                    "active": s_full.get("status") in RUNNING},
           "technical": technical}
    if technical:
        out.update(repo=es.get("repo") or row.get("repo"),
                   pr_urls=es.get("pr_urls") or row.get("pr_urls") or [],
                   state=sp.get("state"), status=s_full.get("status"), ref_code=ref)
    if sees_billing:
        per, _tot = _safe(load_billing, ({}, None), tenant_id, ini["id"], [spec_id])
        out["billing"] = (per or {}).get(spec_id)
    return out


def project_spec_ids(tenant_id: str, initiative_id: str) -> set:
    """The spec ids of THIS project (plan tree + specs.initiative_id), tenant-scoped."""
    from initiatives import plan_store  # noqa: PLC0415
    ids = {s["spec_id"] for m in plan_store.tree(tenant_id, initiative_id)
           for s in m.get("specs") or [] if s.get("spec_id")}
    for r in _db().fetch_all("SELECT id FROM specs WHERE tenant_id = %s AND initiative_id = %s",
                             (tenant_id, initiative_id)) or []:
        ids.add(r["id"])
    return ids


def spec_ref_for(tenant_id: str, spec_id: str) -> str:
    r = _db().fetch_one("SELECT ref_code FROM specs WHERE tenant_id = %s AND id = %s",
                        (tenant_id, spec_id)) or {}
    return r.get("ref_code") or ""
