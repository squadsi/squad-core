"""initiatives/test_guard.py — the project side of v2/test_policy (2026-11-03, Alex 06:55).

* requested(tenant, project): did the decision-maker's OWN words ask for tests? Sources:
  the kickoff turns he typed (charter_json.kickoff.turns role=user) and his answers to Squad's questions (decision_log outcome «answer: …»).
  Squad-written text (charter synthesis, risks, acceptance checks / measures, briefs)
  never counts.
* filter_plan / filter_specs: right after the planner / splitter — test-only steps are
  dropped and test sentences are stripped from briefs (dependencies re-pointed).
* on_dispatch: the last net for every path (old plans, re-plans, repairs): a planned
  test-only step is SKIPPED as the system (released — no dependants card), any other
  brief has its test work stripped (persisted + an audit event); every brief carries the
  machine mark the builder / spec generator read.
(v2/test_policy.on). Never raises.
"""
from __future__ import annotations

import json
import time
from typing import Optional

from observability.logging import get_logger
from v2 import test_policy as tp

log = get_logger(__name__)

EV_STRIPPED = "tests_stripped"
EV_SKIPPED = "tests_not_requested_skip"
_CACHE: dict = {}
_TTL_S = 120


def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def owner_texts(tenant_id: str, initiative_id: str) -> list:
    """The decision-maker's own words for this project (read-only)."""
    out: list = []
    ini = _db().fetch_one("SELECT charter_json FROM initiatives WHERE id = %s AND tenant_id = %s",
                          (initiative_id, tenant_id)) or {}
    cj = ini.get("charter_json") or {}
    if isinstance(cj, str):
        try:
            cj = json.loads(cj or "{}")
        except ValueError as e:
            log.warning("test_guard_charter_unreadable", initiative_id=initiative_id,
                        error=str(e)[:120])
            cj = {}
    ko = (cj or {}).get("kickoff") or {}
    out += [str(t.get("text") or "") for t in ko.get("turns") or []
            if isinstance(t, dict) and t.get("role") == "user"]
    for r in _db().fetch_all(
            "SELECT outcome FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
            "AND source LIKE 'question:%%' AND outcome LIKE 'answer:%%' "
            "AND COALESCE(decided_by, '') NOT IN ('', 'system', 'squad')",
            (tenant_id, initiative_id)) or []:
        out.append(str(r.get("outcome") or "")[len("answer:"):])
    return [x for x in out if x.strip()]


def requested(tenant_id: str, initiative_id: str) -> bool:
    """True iff tests may be written for this project (flag off → always True)."""
    if not tenant_id or not initiative_id:
        return False
    k = (tenant_id, initiative_id)
    hit = _CACHE.get(k)
    if hit and time.time() - hit[0] < _TTL_S:
        return hit[1]
    try:
        v = tp.any_request(owner_texts(tenant_id, initiative_id))
    except Exception as e:  # noqa: BLE001 — unknown → the policy default (no tests)
        log.warning("test_guard_owner_texts_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return False
    _CACHE[k] = (time.time(), v)
    return v


REMOVE = "remove"


def requested_for_step(tenant_id: str, es: dict):
    """step_bounds: may this step's PR touch tests? None = unknown project (no check);
    REMOVE = an owner-requested removal step (delete / undo only)."""
    if tp.removal_only(es.get("brief")):
        return REMOVE
    try:
        iid = str(es.get("initiative_id") or "")
        if not iid and es.get("epic_id"):
            row = _db().fetch_one("SELECT initiative_id FROM epics WHERE id = %s AND "
                                  "tenant_id = %s", (int(es["epic_id"]), tenant_id)) or {}
            iid = str(row.get("initiative_id") or "")
        return requested(tenant_id, iid) if iid else None
    except Exception as e:  # noqa: BLE001
        log.warning("test_guard_step_lookup_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return None


def prompt_line(tenant_id: str, initiative_id: str) -> str:
    return tp.prompt_line(requested(tenant_id, initiative_id))


# ── PURE: plan / split filters ───────────────────────────────────────────

def filter_specs(specs: list, allowed: bool) -> tuple:
    """PURE. (specs without test-only steps and with test sentences stripped, report)."""
    if allowed:
        return list(specs or []), {"dropped": [], "stripped": []}
    kept, dropped, stripped = [], [], []
    for sp in specs or []:
        if not isinstance(sp, dict):
            kept.append(sp)
            continue
        if tp.is_test_only_step(sp.get("title"), sp.get("brief"), sp.get("files")):
            dropped.append(sp)
            continue
        brief, rem = tp.strip_tests(sp.get("brief") or "")
        if rem:
            stripped.append({"title": sp.get("title"), "removed": rem})
            sp = dict(sp, brief=brief or sp.get("title") or "")
        kept.append(sp)
    gone = {str(d.get("title") or "").strip().lower(): d for d in dropped}
    if gone:
        for sp in kept:
            if isinstance(sp, dict) and sp.get("depends_on"):
                deps: list = []
                for dep in sp["depends_on"]:
                    d = gone.get(str(dep).strip().lower())
                    for x in ([dep] if d is None else (d.get("depends_on") or [])):
                        if x not in deps:
                            deps.append(x)
                sp["depends_on"] = deps
    return kept, {"dropped": [d.get("title") for d in dropped], "stripped": stripped}


def filter_plan(plan: dict, allowed: bool) -> tuple:
    """PURE. The plan with every detailed milestone's specs filtered."""
    rep = {"dropped": [], "stripped": []}
    if allowed or not isinstance(plan, dict):
        return plan, rep
    for f in plan.get("features") or []:
        for m in f.get("milestones") or []:
            if m.get("specs"):
                m["specs"], r = filter_specs(m["specs"], False)
                rep["dropped"] += r["dropped"]
                rep["stripped"] += r["stripped"]
    return plan, rep


def brief_mark(allowed: bool, brief: str = "") -> str:
    """The block a dispatched brief carries (the builder / spec generator read the mark).
    An owner-requested removal brief carries the removal rule instead."""
    if tp.removal_only(brief):
        return tp.BUILDER_RULE_REMOVE
    return tp.BUILDER_RULE_ON if allowed else tp.BUILDER_RULE


# ── dispatch: the last net ───────────────────────────────────────────────

def on_dispatch(tenant_id: str, ini: dict, es: dict) -> dict:
    """{action: 'none'|'stripped'|'skipped', brief, removed}. A planned test-only step →
    skipped by the system (released, audit event); else the stored brief loses its test
    work. Never raises."""
    out = {"action": "none", "brief": es.get("brief") or "", "removed": []}
    try:
        if tp.removal_only(es.get("brief")) or requested(tenant_id, ini["id"]):
            return out          # an owner-requested removal step is never skipped / stripped
        from initiatives import plan_store, step_bounds  # noqa: PLC0415
        if tp.is_test_only_step(es.get("title"), es.get("brief"),
                                es.get("file_scopes") or es.get("files")):
            from initiatives import execution  # noqa: PLC0415
            why = ("Skipped by Squad: this step only writes tests and the decision-maker did "
                   "not ask for tests.")
            execution.mark_skipped(tenant_id, int(es["id"]), f"{es.get('brief') or ''}\n\n{why}")
            plan_store.event(es["epic_id"], step_bounds.EV_RELEASED, {
                "epic_spec": int(es["id"]), "question": "", "by": "system",
                "how": tp.VIOLATION, "spec_id": es.get("spec_id")})
            plan_store.event(es["epic_id"], EV_SKIPPED, {"epic_spec": int(es["id"]),
                                                         "title": es.get("title"),
                                                         "actor": "system"})
            log.warning("project_step_tests_not_requested_skipped", tenant_id=tenant_id,
                        initiative_id=ini["id"], epic_spec=int(es["id"]))
            return {**out, "action": "skipped"}
        brief, removed = tp.strip_tests(es.get("brief") or "")
        if removed:
            plan_store.update_epic_spec(tenant_id, int(es["id"]), brief=brief)
            plan_store.event(es["epic_id"], EV_STRIPPED, {"epic_spec": int(es["id"]),
                                                          "removed": removed[:10],
                                                          "actor": "system"})
            log.info("project_step_tests_stripped", tenant_id=tenant_id,
                     initiative_id=ini["id"], epic_spec=int(es["id"]), n=len(removed))
            return {"action": "stripped", "brief": brief, "removed": removed}
    except Exception as e:  # noqa: BLE001
        log.warning("test_guard_dispatch_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


def bounds_violations(changes: list, pr_url: str, allowed: Optional[bool]) -> list:
    """PURE. step_bounds: a PR touching test files when tests were not requested → NOT done.
    allowed None = unknown (old callers) → nothing. allowed "remove" = an owner-requested
    removal step: deleting / editing existing test files is the work; only a NEW test file
    (added / renamed / copied) is a breach."""
    if allowed is None or allowed is True:
        return []
    removal = allowed == REMOVE
    files = sorted({str(f.get("filename") or "") for f in changes or []
                    if tp.is_test_path(str(f.get("filename") or ""))
                    and (not removal or f.get("status") in ("added", "renamed", "copied"))})
    if removal:
        prod = sorted({str(f.get("filename") or "") for f in changes or []
                       if f.get("filename") and not tp.is_test_path(str(f.get("filename")))})
        out = [{"check": tp.VIOLATION, "pr": pr_url, "files": prod[:10],
                "en": f"a test-removal step changed non-test code ({', '.join(prod[:2])})",
                "ar": f"خطوة شيل اختبارات غيّرت كود مش اختبارات ({', '.join(prod[:2])})"}] \
            if prod else []
        if files:
            out.append({"check": tp.VIOLATION, "pr": pr_url, "files": files[:10],
                        "en": f"a test-removal step added new test files ({', '.join(files[:2])})",
                        "ar": f"خطوة شيل اختبارات زادت ملفات اختبارات جديدة "
                              f"({', '.join(files[:2])})"})
        return out
    if not files:
        return []
    more = f" (+{len(files) - 2})" if len(files) > 2 else ""
    return [{"check": tp.VIOLATION, "pr": pr_url, "files": files[:10],
             "en": f"added/changed test files nobody asked for ({', '.join(files[:2])}{more}) — "
                   "tests are written only when the decision-maker asks",
             "ar": f"كتبت/عدّلت ملفات اختبارات ما حدا طلبها ({', '.join(files[:2])}{more}) — "
                   "ما منكتب اختبارات إلا إذا طلبتها"}]
