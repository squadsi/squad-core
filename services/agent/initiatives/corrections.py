"""initiatives/corrections.py — owner corrections of the inventory become decisions (R4.6).

Every correction is ONE decision_log row (decision_type inventory_correction,
subject_kind/subject_key = the item it is about, body = the structured
correction, Jev verdict/confidence/evidence when Jev mapped the reply):

    proposed  → the reply was interpreted (Jev / rules) or came from a C;
                nothing changed yet. The A confirms ("yes" / /project confirm).
    active    → applied to initiative_code_links as HUMAN-SET rows:
                  exclude          status rejected
                  include          status confirmed (row created from the report
                                   when the item was below the threshold)
                  health           status confirmed + health_override
                  resolve_conflict decision only (subject = conflict key);
                                   'primary' → the others get health_override
                                   partial + note "superseded"; 'exclude' →
                                   that place rejected
                  note             decision only
    rejected  → the A said no.

Reruns respect all of it: the sweep upsert never touches status /
health_override / note, never deletes human_set rows, and the report is
overlaid with these decisions (review_state.overlay).

Mapping a free-text reply: initiatives.review_state.rules_parse for explicit
replies, else Jev — jev.decide("inventory_correction", kind=choice) over the
topic's candidate corrections, evidence = the topic items + the reply. In
shadow (the default mode) Jev never acts: its pick is only a PROPOSAL the A
must confirm. Jev down / unclear → Squad asks the owner to rephrase or use
/project correct (R7.7 fail-safe).

Tenant-scoped like store.py; callers gate on initiatives.flag.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from initiatives import flag, store
from initiatives import review_state as rs
from observability.logging import get_logger

log = get_logger(__name__)

DECISION_TYPE = "inventory_correction"
SEAM = "review.correction"  # jev.decide seam name (inventoried in test_projects_guards)
_SUBJECT = {"exclude": "code_link", "include": "code_link", "health": "code_link",
            "resolve_conflict": "conflict", "note": "initiative"}


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def _json(v: Any):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


def _load(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            log.debug("corrections_json_parse_failed", raw=v[:80])
            return None
    return v


def validate(c: dict) -> Optional[str]:
    if not isinstance(c, dict) or c.get("action") not in rs.ACTIONS:
        return "bad action"
    if c["action"] in ("exclude", "include", "health") and not c.get("keys"):
        return "no items"
    if c["action"] == "health" and c.get("health") not in rs.HEALTH_VALUES:
        return "bad health"
    if c["action"] == "resolve_conflict" and not (c.get("conflict") or {}).get("key"):
        return "no conflict"
    return None


# ── reads ─────────────────────────────────────────────────────────────────

def human_links(tenant_id: str, initiative_id: str) -> list[dict]:
    return _db().fetch_all(
        "SELECT atlas_key, status, health_override, note, decision_id, decided_by "
        "FROM initiative_code_links WHERE tenant_id = %s AND initiative_id = %s "
        "AND human_set IS TRUE", (tenant_id, initiative_id))


def resolutions(tenant_id: str, initiative_id: str) -> dict:
    rows = _db().fetch_all(
        "SELECT id, subject_key, title, body FROM decision_log WHERE tenant_id = %s "
        "AND initiative_id = %s AND decision_type = %s AND subject_kind = 'conflict' "
        "AND status = 'active' ORDER BY id", (tenant_id, initiative_id, DECISION_TYPE))
    out: dict = {}
    for r in rows:
        body = _load(r.get("body")) or {}
        out[r["subject_key"]] = {"decision_id": r["id"], "label": r.get("title"),
                                 "resolution": (body.get("conflict") or {}).get("resolution")}
    return out


def pending(tenant_id: str, initiative_id: str) -> list[dict]:
    rows = _db().fetch_all(
        "SELECT id, title, body, source, raci_snapshot, created_at FROM decision_log "
        "WHERE tenant_id = %s AND initiative_id = %s AND decision_type = %s "
        "AND status = 'proposed' ORDER BY id", (tenant_id, initiative_id, DECISION_TYPE))
    for r in rows:
        r["body"] = _load(r.get("body")) or {}
        r["raci_snapshot"] = _load(r.get("raci_snapshot")) or {}
    return rows


def overlaid_report(tenant_id: str, initiative_id: str, version: Optional[int] = None):
    """(run, report-with-corrections) — (None, None) without a finished run."""
    from initiatives import inventory_store as istore  # noqa: PLC0415
    run = istore.get_run(tenant_id, initiative_id, version)
    if not run or not run.get("report_json"):
        return run, None
    report = run["report_json"]
    report.setdefault("initiative_id", initiative_id)
    try:
        human, decided = human_links(tenant_id, initiative_id), resolutions(tenant_id, initiative_id)
    except Exception as e:  # corrections unreadable → show the raw report, never fail
        log.warning("inventory_corrections_unreadable", initiative_id=initiative_id,
                    error=str(e)[:200])
        human, decided = [], {}
    return run, rs.overlay(report, human, decided)


# ── who decides ───────────────────────────────────────────────────────────

def snapshot(tenant_id: str, initiative_id: str) -> dict:
    from initiatives import raci  # noqa: PLC0415
    cell = store.resolve_cell(tenant_id, "initiative", initiative_id, DECISION_TYPE)
    return raci.snapshot(cell, level="initiative", scope_id=initiative_id,
                         decision_type=DECISION_TYPE)


def is_accountable(tenant_id: str, initiative_id: str, user_id: str) -> bool:
    return bool(user_id) and snapshot(tenant_id, initiative_id).get("A") == user_id


# ── writes ────────────────────────────────────────────────────────────────

def record(*, tenant_id: str, initiative_id: str, corrections: Iterable[dict], actor_id: str,
           source: str, active: bool, jev: Optional[dict] = None,
           report: Optional[dict] = None) -> list[int]:
    """One decision row per correction (proposed, or active + applied when the
    A gave it explicitly). Returns the decision ids."""
    snap = snapshot(tenant_id, initiative_id)
    if active and snap.get("A") != actor_id:
        raise store.StoreError("not_accountable")
    ids: list[int] = []
    with _db().get_cursor() as cur:
        store._require(cur, tenant_id, initiative_id)
        for c in corrections:
            err = validate(c)
            if err:
                raise store.StoreError(f"bad correction: {err}")
            did = store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=initiative_id,
                decision_type=DECISION_TYPE, title=c.get("label_en") or c["action"], body=c,
                source=source, snapshot=dict(snap, proposed_by=actor_id),
                status="active" if active else "proposed",
                decided_by=actor_id if active else None,
                outcome="applied" if active else None, jev=jev)
            subj = ((c.get("conflict") or {}).get("key") if c["action"] == "resolve_conflict"
                    else (c.get("keys") or [None])[0])
            cur.execute("UPDATE decision_log SET subject_kind = %s, subject_key = %s "
                        "WHERE id = %s AND tenant_id = %s",
                        (_SUBJECT[c["action"]], subj, did, tenant_id))
            if active:
                _supersede_conflict(cur, tenant_id, initiative_id, c, did)
                apply(cur, tenant_id=tenant_id, initiative_id=initiative_id, correction=c,
                      decision_id=did, user_id=actor_id, report=report)
            ids.append(did)
    log.info("inventory_corrections_recorded", tenant_id=tenant_id, initiative_id=initiative_id,
             n=len(ids), active=active, source=source)
    return ids


def _supersede_conflict(cur, tenant_id: str, initiative_id: str, c: dict, did: int) -> None:
    if c["action"] != "resolve_conflict":
        return
    cur.execute("UPDATE decision_log SET status = 'superseded', supersedes_id = NULL, "
                "updated_at = now() WHERE tenant_id = %s AND initiative_id = %s "
                "AND decision_type = %s AND subject_kind = 'conflict' AND subject_key = %s "
                "AND status = 'active' AND id <> %s",
                (tenant_id, initiative_id, DECISION_TYPE, c["conflict"]["key"], did))


_SET_LINK = ("UPDATE initiative_code_links SET status = COALESCE(%s, status), "
             "health_override = COALESCE(%s, health_override), "
             "note = COALESCE(%s, note), human_set = true, decision_id = %s, decided_by = %s, "
             "updated_at = now() WHERE tenant_id = %s AND initiative_id = %s "
             "AND atlas_key = ANY(%s) RETURNING atlas_key")
_NEW_LINK = ("INSERT INTO initiative_code_links (initiative_id, tenant_id, atlas_key, project_id, "
             "repo_name, item_kind, item_name, file_path, source, status, confidence, "
             "evidence_json, health, health_override, note, human_set, decision_id, decided_by, "
             "line_start) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'manual', %s, %s, %s, %s, %s, "
             "%s, true, %s, %s, %s) ON CONFLICT (initiative_id, atlas_key) DO NOTHING")


def _set(cur, tenant_id, initiative_id, keys, *, status=None, health=None, note=None,
         decision_id: int, user_id: str, report: Optional[dict]) -> int:
    if not keys:
        return 0
    cur.execute(_SET_LINK, (status, health, (note or None) and note[:1000], decision_id, user_id,
                            tenant_id, initiative_id, list(keys)))
    done = {r["atlas_key"] for r in (cur.fetchall() or [])}
    missing = [k for k in keys if k not in done]
    n = len(done)
    if missing and report:
        by_key = {i.get("key"): i for i in report.get("items") or []}
        for k in missing:
            it = by_key.get(k)
            if not it or not it.get("project_id"):
                continue
            cur.execute(_NEW_LINK, (
                initiative_id, tenant_id, k, it["project_id"], it.get("repo"),
                it.get("item_kind") or "file", str(it.get("item_name") or it.get("file"))[:500],
                it.get("file") or "", status or "confirmed",
                it.get("relevance") if it.get("relevance") is not None else None,
                _json({"evidence": (it.get("evidence") or [])[:5],
                       "providers": it.get("providers") or [], "level": it.get("level"),
                       "added_by_review": True}),
                it.get("health_computed") or it.get("health"), health,
                (note or None) and note[:1000], decision_id, user_id, it.get("line")))
            n += cur.rowcount or 0
    return n


def apply(cur, *, tenant_id: str, initiative_id: str, correction: dict, decision_id: int,
          user_id: str, report: Optional[dict] = None) -> int:
    """Apply one ACTIVE correction to initiative_code_links. Returns rows touched."""
    c = correction
    note = c.get("note") or ""
    a = c["action"]
    kw = {"decision_id": decision_id, "user_id": user_id, "report": report}
    if a == "exclude":
        return _set(cur, tenant_id, initiative_id, c["keys"], status="rejected", note=note, **kw)
    if a == "include":
        return _set(cur, tenant_id, initiative_id, c["keys"], status="confirmed", note=note, **kw)
    if a == "health":
        return _set(cur, tenant_id, initiative_id, c["keys"], status="confirmed",
                    health=c["health"], note=note, **kw)
    if a == "resolve_conflict":
        cf = c.get("conflict") or {}
        n = 0
        if cf.get("resolution") == "primary":
            n += _set(cur, tenant_id, initiative_id, cf.get("primary_keys") or [],
                      status="confirmed", health="working", note=note, **kw)
            n += _set(cur, tenant_id, initiative_id, cf.get("old_keys") or [], status="confirmed",
                      health="partial", note=("superseded — " + note)[:1000], **kw)
        elif cf.get("resolution") == "exclude":
            n += _set(cur, tenant_id, initiative_id, cf.get("excluded_keys") or [],
                      status="rejected", note=note, **kw)
        else:
            n += _set(cur, tenant_id, initiative_id, c.get("keys") or [], status="confirmed",
                      note=note, **kw)
        return n
    return 0


def decide(*, tenant_id: str, initiative_id: str, user_id: str, approve: bool,
           decision_ids: Optional[Iterable[int]] = None, report: Optional[dict] = None) -> dict:
    """The A confirms (or rejects) proposed corrections — all pending ones by
    default. Confirmed rows become active and are applied in one transaction."""
    want = {int(d) for d in decision_ids} if decision_ids else None
    done, skipped = [], []
    with _db().get_cursor() as cur:
        store._require(cur, tenant_id, initiative_id)
        cur.execute("SELECT * FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
                    "AND decision_type = %s AND status = 'proposed' ORDER BY id FOR UPDATE",
                    (tenant_id, initiative_id, DECISION_TYPE))
        rows = [dict(r) for r in (cur.fetchall() or [])]
        for r in rows:
            if want is not None and r["id"] not in want:
                continue
            r["raci_snapshot"] = _load(r.get("raci_snapshot")) or {}
            if not store.may_decide(r, user_id):
                skipped.append(r["id"])
                continue
            if not approve:
                cur.execute("UPDATE decision_log SET status = 'rejected', decided_by = %s, "
                            "decided_at = now(), outcome = 'rejected by owner', updated_at = now() "
                            "WHERE id = %s", (user_id, r["id"]))
                done.append(r["id"])
                continue
            c = _load(r.get("body")) or {}
            if validate(c):
                skipped.append(r["id"])
                continue
            cur.execute("UPDATE decision_log SET status = 'active', decided_by = %s, "
                        "decided_at = now(), outcome = 'applied', updated_at = now() "
                        "WHERE id = %s", (user_id, r["id"]))
            _supersede_conflict(cur, tenant_id, initiative_id, c, r["id"])
            apply(cur, tenant_id=tenant_id, initiative_id=initiative_id, correction=c,
                  decision_id=r["id"], user_id=user_id, report=report)
            done.append(r["id"])
    if skipped and not done:
        raise store.StoreError("not_accountable")
    log.info("inventory_corrections_decided", tenant_id=tenant_id, initiative_id=initiative_id,
             approve=approve, done=len(done), skipped=len(skipped))
    return {"decided": done, "skipped": skipped, "approved": approve}


def finish(*, tenant_id: str, initiative_id: str, user_id: str, threshold: float) -> dict:
    """End of the second discussion (A only): no proposal may be pending; every
    still-proposed inventory link at/above the threshold is accepted as the
    project's code (one active decision covers it, R4.7); status → planning."""
    if not is_accountable(tenant_id, initiative_id, user_id):
        raise store.StoreError("not_accountable")
    # 2026-10-29 (forensics §1.1): the key items need an explicit decision each before the
    # rest is accepted — every path (chat, command, API, guide) ends here (inventory_focus)
    from initiatives import inventory_focus  # noqa: PLC0415
    ini0 = store.get(tenant_id, initiative_id) or {}
    rstate = dict(((ini0.get("charter_json") or {}).get("review")) or {})
    if ini0.get("status") == "inventory_review" and rstate.get("focus") is None:
        _run, report = overlaid_report(tenant_id, initiative_id)
        focus = inventory_focus.new_focus(report or {})
        if focus["items"]:
            rstate["focus"] = focus
            store.save_charter_key(tenant_id, initiative_id, "review", rstate)
    # 2026-10-31 (owner live, blocked at this gate): finishing is ALWAYS allowed — a key
    # item without a decision takes Squad's recommendation (recorded as such, said on the card)
    focus_defaulted = inventory_focus.finish_gate(rstate, user_id=user_id)
    snap = snapshot(tenant_id, initiative_id)
    with _db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        if ini.get("status") != "inventory_review":
            raise store.StoreError(f"the project is in status '{ini.get('status')}', "
                                   "not in inventory review")
        cur.execute("SELECT COUNT(*) AS n FROM decision_log WHERE tenant_id = %s "
                    "AND initiative_id = %s AND decision_type = %s AND status = 'proposed'",
                    (tenant_id, initiative_id, DECISION_TYPE))
        if int((cur.fetchone() or {}).get("n") or 0):
            raise store.StoreError("pending_corrections")
        did = store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=initiative_id, decision_type=DECISION_TYPE,
            title="Inventory review finished — the confirmed list is the project's code",
            body={"action": "finish_review", "threshold": threshold}, source="review:done",
            snapshot=snap, status="active", decided_by=user_id, outcome="approved")
        cur.execute("UPDATE initiative_code_links SET status = 'confirmed', human_set = true, "
                    "decision_id = %s, decided_by = %s, updated_at = now() WHERE tenant_id = %s "
                    "AND initiative_id = %s AND status = 'proposed' "
                    "AND COALESCE(confidence, 0) >= %s", (did, user_id, tenant_id, initiative_id,
                                                          float(threshold)))
        accepted = cur.rowcount or 0
        # > 50 items accepted < 30 s after the review started = not a review: recorded
        # as 'unreviewed' and surfaced on the plan (inventory_focus.unreviewed_line)
        uv = inventory_focus.speed(rstate.get("started_at") or "", accepted)
        if uv:
            from security.secret_redactor import redact_obj  # noqa: PLC0415
            cur.execute("UPDATE decision_log SET body = %s, updated_at = now() WHERE id = %s",
                        (json.dumps(redact_obj({"action": "finish_review", "threshold": threshold,
                                                "unreviewed": uv})), did))
            cur.execute("UPDATE initiatives SET charter_json = COALESCE(charter_json, '{}'::jsonb) "
                        "|| jsonb_build_object('inventory_unreviewed', %s::jsonb), updated_at = "
                        "now() WHERE id = %s AND tenant_id = %s",
                        (json.dumps(uv), initiative_id, tenant_id))
        cur.execute("SELECT status, COUNT(*) AS n FROM initiative_code_links WHERE tenant_id = %s "
                    "AND initiative_id = %s GROUP BY status", (tenant_id, initiative_id))
        counts = {r["status"]: int(r["n"]) for r in (cur.fetchall() or [])}
        cur.execute("UPDATE initiatives SET status = 'planning', updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (initiative_id, tenant_id))
    log.info("inventory_review_finished", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=did, accepted=accepted, counts=counts)
    if focus_defaulted:
        try:
            cur_state = dict(((store.get(tenant_id, initiative_id) or {}).get("charter_json")
                              or {}).get("review") or {})
            cur_state["focus"] = rstate["focus"]
            store.save_charter_key(tenant_id, initiative_id, "review", cur_state)
            inventory_focus.record(tenant_id, initiative_id, rstate["focus"], user_id)
        except Exception as e:  # the review is closed either way; the plan reads the decisions
            log.warning("inventory_focus_default_save_failed", initiative_id=initiative_id,
                        error=str(e)[:200])
    from initiatives import gates  # noqa: PLC0415 — Phase 3a: Squad drafts the plan next
    job = gates.schedule_plan(tenant_id, initiative_id, requested_by=user_id)
    return {"decision_id": did, "accepted": accepted, "links": counts, "next_status": "planning",
            "plan_job": (job or {}).get("id"), "unreviewed": uv,
            "focus_defaulted": focus_defaulted}


# ── interpretation (Jev, shadow) ─────────────────────────────────────────

def _evidence(topic: dict, text: str) -> list[str]:
    ev = [f"owner reply: {text[:600]}"]
    for e in (topic or {}).get("items") or []:
        ev.append(f"item {e['n']}: {e.get('repo')}/{e.get('file')}"
                  + (f" <{e.get('item_name')}>" if e.get("level") == "symbol" else "")
                  + f" providers={','.join(e.get('providers') or []) or '-'} "
                  f"health={e.get('health')}")
    for p in (topic or {}).get("places") or []:
        ev.append(f"place {p['n']}: {p['place'][:200]}")
    return ev[:20]


def interpret(*, tenant_id: str, initiative_id: str, topic: dict, question_text: str,
              text: str, report_items: list[dict], threshold: float, jev=None) -> dict:
    """Free-text reply → {"corrections": [...], "source": rules|jev|none, "jev": {...}}.
    Explicit replies use the deterministic rules; everything else asks Jev to
    pick among the topic's candidate corrections. Never raises."""
    out: dict = {"corrections": [], "source": "none", "jev": None}
    try:
        ruled = rs.rules_parse(text, topic, report_items, threshold)
    except Exception as e:  # a parser bug must never break the chat
        log.warning("review_rules_failed", error=str(e)[:200])
        ruled = []
    if not flag.is_active(tenant_id):          # projects off → no Jev seam at all
        if ruled:
            out.update(corrections=ruled, source="rules")
        return out
    cands = rs.candidates(topic, text, report_items, threshold)
    if jev is None:
        from v2 import jev  # noqa: PLC0415
    criteria = {k: v[0] for k, v in cands.items()}
    state = (f"Squad (an assistant) is reviewing an inventory of the customer's code with the "
             f"project owner, one topic at a time.\nSquad asked:\n{question_text[:2500]}\n\n"
             f"The owner replied:\n{text[:1200]}")
    res = jev.decide(DECISION_TYPE, state, _evidence(topic, text), kind="choice",
                     criteria=criteria, tenant_id=tenant_id, seam=SEAM,
                     initiative_id=initiative_id, timeout=8.0,
                     question=("Which option best captures what the owner's reply says about "
                               "the listed code? Pick 'unclear' when the reply does not clearly "
                               "say one of them. The reply may be in Arabic or English."))
    out["jev"] = {"verdict": res.get("verdict"), "confidence": res.get("confidence"),
                  "outcome": res.get("outcome"), "mode": res.get("mode"),
                  "evidence": res.get("evidence")}
    if ruled:
        out.update(corrections=ruled, source="rules")
        out["agree"] = res.get("verdict") in {k for k, v in cands.items()
                                              if v[1] and any(v[1]["keys"] == r["keys"]
                                                              for r in ruled)}
        return out
    pick = cands.get(res.get("verdict") or "")
    if pick and pick[1] and res.get("outcome") in ("confident", "abstain") \
            and float(res.get("confidence") or 0) >= 0.5:
        out.update(corrections=[pick[1]], source="jev")
    return out
