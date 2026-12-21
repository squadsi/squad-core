"""initiatives/touch_alerts.py — cross-project touch alerts (R1.7).

When ANY spec of a tenant (project spec or not) changes code that is linked to
a project whose status is inventory_review / planning / executing, that
project's A — and the I of its code_ownership RACI cell — get a short notice.

HOOK (documented choice): the PR-opened point. v2/spec.update_milestone_status
already stamps specs.pr_opened_at the first time a milestone row is written
with a PR url (R5.5); right there we ENQUEUE a durable job
(initiative.touch_check) — the hot path pays one flag read + one insert. The
job reads the PR's real file list (GitHub App, GET /pulls/{n}/files, read
only) and falls back to the milestone's recorded files_changed. Why not the
plan: plan file lists are the planner's GUESS (prefixed paths, #514), the
plan stage lives in the ratcheted god-module, and a plan can change before
anything ships; the PR diff is the cheapest RELIABLE point and fires once per
PR. (A plan-time warning is a Phase 3 item, when specs are planned inside a
project.)

Matching: initiative_code_links rows of the spec's repo (project_id) whose
file_path is in the diff, status <> rejected, project status active; the
spec's own project is skipped. Dedupe: initiative_touch_alerts UNIQUE
(initiative_id, spec_id, atlas_key) — each item is announced once per spec,
a later PR of the same spec only announces NEW items. Delivery: notify.send
(approver chain Slack DM → WhatsApp → email) — flag-gated: tenant on, or
shadow AND the recipient is an opted user; everyone else is logged as
suppressed (shadow = log only).
"""
from __future__ import annotations

import re
import uuid
from collections import defaultdict
from typing import Iterable, Optional

from initiatives import flag
from initiatives.code_map import ACTIVE_STATUSES
from observability.logging import get_logger

log = get_logger(__name__)

JOB_TYPE = "initiative.touch_check"
_MAX_FILES = 3000
_PR_RX = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def enabled() -> bool:
    return True


# ── hot-path hook (never raises) ─────────────────────────────────────────

def schedule_for_milestone(row: Optional[dict]) -> Optional[dict]:
    """Called when a milestone row is written with a PR url. Enqueues the
    durable touch check when Projects is active for the tenant."""
    try:
        if not row or not (row.get("pr_url") or "").strip():
            return None
        tenant_id = (row.get("tenant_id") or "").strip()
        if not tenant_id or not flag.is_active(tenant_id):
            return None
        from job_queue import durable as dq  # noqa: PLC0415
        payload = {"tenant_id": tenant_id, "milestone_id": str(row.get("id") or ""),
                   "project_id": row.get("project_id") or "", "pr_url": row["pr_url"].strip(),
                   "parent_kind": row.get("parent_kind") or "",
                   "parent_id": row.get("parent_id") or "", "todo_id": row.get("todo_id") or ""}
        job = dq.enqueue(JOB_TYPE, payload,
                         idempotency_key=f"{JOB_TYPE}:{row.get('id')}:{row['pr_url'].strip()}",
                         tenant_id=tenant_id, max_attempts=3)
        log.info("touch_check_scheduled", tenant_id=tenant_id, milestone_id=row.get("id"),
                 job=(job or {}).get("id"), dedup=(job or {}).get("_dedup"))
        return job
    except Exception as e:
        log.warning("touch_check_schedule_failed", error=str(e)[:300])
        return None


def plan_paths(machine_plan: Optional[dict], repo_name: str = "") -> list[str]:
    """Repo-relative paths a planner's machine_plan will create/modify/delete.
    A leading '<repo name>/' prefix (#514) is stripped."""
    out: list[str] = []
    if not isinstance(machine_plan, dict):
        return out
    pref = f"{repo_name.strip().lower()}/" if repo_name else ""
    for bucket in ("files_to_create", "files_to_modify", "files_to_delete"):
        items = machine_plan.get(bucket) or []
        if not isinstance(items, list):
            continue
        for it in items[:400]:
            p = it if isinstance(it, str) else (
                (it.get("path") or it.get("file") or "") if isinstance(it, dict) else "")
            p = str(p or "").strip().lstrip("./")
            if pref and p.lower().startswith(pref):
                p = p[len(pref):]
            if p and p not in out:
                out.append(p)
    return out[:_MAX_FILES]


def schedule_for_plan(*, spec: Optional[dict], project: Optional[dict],
                      milestone: Optional[dict] = None, session: Optional[dict] = None,
                      machine_plan: Optional[dict] = None) -> Optional[dict]:
    """Phase 3f plan-time hook (approval gate, per todo × repo plan): enqueue
    a touch check with the PLANNED files (source 'plan'). Never raises."""
    try:
        if not isinstance(machine_plan, dict):
            return None
        spec, project = spec or {}, project or {}
        tenant_id = ((milestone or {}).get("tenant_id") or (session or {}).get("tenant_id")
                     or spec.get("tenant_id") or project.get("tenant_id") or "").strip()
        spec_id = spec.get("id") or spec.get("spec_id") or ""
        project_id = project.get("id") or (milestone or {}).get("project_id") or ""
        if not tenant_id or not spec_id or not project_id or not flag.is_active(tenant_id):
            return None
        files = plan_paths(machine_plan, project.get("name") or "")
        if not files:
            return None
        from job_queue import durable as dq  # noqa: PLC0415
        digest = uuid.uuid5(uuid.NAMESPACE_URL, "|".join(sorted(files))).hex[:12]
        return dq.enqueue(JOB_TYPE, {"tenant_id": tenant_id, "source": "plan", "spec_id": spec_id,
                                     "project_id": project_id, "files": files},
                          idempotency_key=f"{JOB_TYPE}:plan:{spec_id}:{project_id}:{digest}",
                          tenant_id=tenant_id, max_attempts=2)
    except Exception as e:
        log.warning("touch_plan_schedule_failed", error=str(e)[:300])
        return None


def epic_alias(tenant_id: str, spec_id: str) -> Optional[str]:
    """The planned epic-spec id ('es_<id>') a real spec came from — its plan-time
    alerts count as already sent (dedupe)."""
    try:
        r = _db().fetch_one("SELECT s.id FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
                            "WHERE s.spec_id = %s AND e.tenant_id = %s LIMIT 1",
                            (spec_id, tenant_id))
        return f"es_{r['id']}" if r else None
    except Exception as e:
        log.debug("touch_epic_alias_failed", error=str(e)[:200])
        return None


# ── job ───────────────────────────────────────────────────────────────────

def spec_of(tenant_id: str, payload: dict) -> dict:
    """{id, initiative_id} of the spec behind a milestone (parent spec, or the
    todo's spec)."""
    sid = ""
    if (payload.get("parent_kind") or "") == "spec":
        sid = payload.get("parent_id") or ""
    if not sid and payload.get("todo_id"):
        r = _db().fetch_one("SELECT spec_id FROM todos WHERE id = %s", (payload["todo_id"],))
        sid = (r or {}).get("spec_id") or ""
    if not sid and payload.get("milestone_id"):
        r = _db().fetch_one("SELECT parent_kind, parent_id, todo_id FROM milestones "
                            "WHERE id = %s AND tenant_id = %s",
                            (payload["milestone_id"], tenant_id))
        if r and r.get("parent_kind") == "spec":
            sid = r.get("parent_id") or ""
        elif r and r.get("todo_id"):
            t = _db().fetch_one("SELECT spec_id FROM todos WHERE id = %s", (r["todo_id"],))
            sid = (t or {}).get("spec_id") or ""
    if not sid:
        return {"id": payload.get("milestone_id") or "", "initiative_id": None}
    s = _db().fetch_one("SELECT id, initiative_id FROM specs WHERE id = %s AND tenant_id = %s",
                        (sid, tenant_id))
    return s or {"id": sid, "initiative_id": None}


def pr_files(tenant_id: str, pr_url: str, *, getter=None, token=None) -> Optional[list[str]]:
    """Repo-relative paths changed by a PR (GitHub App, GET only). None when
    unavailable."""
    m = _PR_RX.search(pr_url or "")
    if not m:
        return None
    full, num = m.group(1), m.group(2)
    try:
        if token is None:
            from identity.github_token import get_github_token  # noqa: PLC0415
            token = get_github_token(tenant_id, full) or ""
        if not token:
            return None
        if getter is None:
            from initiatives.inventory_signals import _gh_get as getter  # noqa: PLC0415
        out: list[str] = []
        for page in range(1, 31):
            r = getter(f"https://api.github.com/repos/{full}/pulls/{num}/files", token,
                       {"per_page": 100, "page": page})
            if getattr(r, "status_code", 0) != 200:
                return out or None
            batch = r.json() or []
            out += [f.get("filename") for f in batch if isinstance(f, dict) and f.get("filename")]
            out += [f.get("previous_filename") for f in batch
                    if isinstance(f, dict) and f.get("previous_filename")]
            if len(batch) < 100 or len(out) >= _MAX_FILES:
                break
        return out[:_MAX_FILES]
    except Exception as e:
        log.info("touch_pr_files_failed", pr=pr_url[:200], error=str(e)[:200])
        return None


def milestone_files(tenant_id: str, milestone_id: str) -> list[str]:
    r = _db().fetch_one("SELECT data FROM milestones WHERE id = %s AND tenant_id = %s",
                        (milestone_id, tenant_id)) or {}
    data = r.get("data") or {}
    if isinstance(data, str):
        import json  # noqa: PLC0415
        try:
            data = json.loads(data)
        except ValueError:
            log.debug("touch_milestone_data_unparsable", milestone_id=milestone_id)
            data = {}
    files = data.get("files_changed") if isinstance(data, dict) else None
    return [str(f) for f in files or [] if f][:_MAX_FILES]


def matches(tenant_id: str, project_id: str, files: Iterable[str],
            exclude_initiative: Optional[str] = None) -> list[dict]:
    paths = sorted({str(f).strip().lstrip("./") for f in files or [] if f})
    if not paths or not project_id:
        return []
    rows = _db().fetch_all(
        "SELECT l.initiative_id, l.atlas_key, l.project_id, l.repo_name, l.file_path, "
        "l.item_kind, l.item_name, i.name AS initiative_name, i.status AS initiative_status "
        "FROM initiative_code_links l JOIN initiatives i ON i.id = l.initiative_id "
        "AND i.tenant_id = l.tenant_id WHERE l.tenant_id = %s AND l.project_id = %s "
        "AND l.file_path = ANY(%s) AND l.status <> 'rejected' AND i.status = ANY(%s) "
        "AND i.archived_at IS NULL "
        "ORDER BY l.initiative_id, l.file_path, l.item_name",
        (tenant_id, project_id, paths, list(ACTIVE_STATUSES)))
    return [r for r in rows if r["initiative_id"] != (exclude_initiative or "")]


def record_new(tenant_id: str, spec_id: str, rows: list[dict], *, source: str, ref: str,
               batch_id: str, alias: Optional[str] = None) -> list[dict]:
    """Insert alert rows; return only the NEW ones (dedupe per initiative/spec/item;
    an item already announced for the spec's planned epic-spec alias is skipped)."""
    new = []
    with _db().get_cursor() as cur:
        for r in rows:
            if alias:
                cur.execute("SELECT 1 FROM initiative_touch_alerts WHERE initiative_id = %s "
                            "AND spec_id = %s AND atlas_key = %s",
                            (r["initiative_id"], alias, r["atlas_key"]))
                if cur.fetchone():
                    continue
            cur.execute(
                "INSERT INTO initiative_touch_alerts (tenant_id, initiative_id, spec_id, atlas_key, "
                "project_id, file_path, source, ref, batch_id) VALUES (%s, %s, %s, %s, %s, %s, %s, "
                "%s, %s) ON CONFLICT (initiative_id, spec_id, atlas_key) DO NOTHING RETURNING id",
                (tenant_id, r["initiative_id"], spec_id, r["atlas_key"], r["project_id"],
                 r["file_path"], source, (ref or "")[:500], batch_id))
            if cur.fetchone():
                new.append(r)
    return new


def message(initiative_name: str, spec_ref: str, rows: list[dict], *, ref: str) -> tuple:
    files = sorted({r["file_path"] for r in rows})
    apps = sorted({r.get("repo_name") or r["project_id"] for r in rows})
    # the spec ref is an internal id → the technical suffix only (2026-10-27)
    en = (f"Heads-up for project '{initiative_name}': a change in {', '.join(apps)} "
          f"touches {len(rows)} part(s) that belong to this project. "
          "Nothing to do unless it conflicts with the project's plans.")
    ar = (f"تنبيه لمشروع «{initiative_name}»: في تعديل بـ{', '.join(apps)} "
          f"بيلمس {len(rows)} جزء تابعين لهالمشروع. ما في شي مطلوب إلا إذا بيتعارض مع خطط المشروع.")
    tech = (f"{spec_ref} · " if spec_ref else "") + "files: " + ", ".join(files[:8]) \
        + (f" +{len(files) - 8}" if len(files) > 8 else "")
    if ref:
        tech += f"\n{ref}"
    return en, ar, tech


async def alert(*, tenant_id: str, spec: dict, project_id: str, files: list[str],
                source: str = "pr", ref: str = "", alias: Optional[str] = None) -> dict:
    """Match → dedupe → notify A + I of every touched project."""
    from initiatives import notify, store  # noqa: PLC0415
    out = {"matched": 0, "new": 0, "projects": [], "deliveries": []}
    rows = matches(tenant_id, project_id, files, exclude_initiative=spec.get("initiative_id"))
    out["matched"] = len(rows)
    if not rows:
        return out
    by_ini: dict = defaultdict(list)
    for r in rows:
        by_ini[r["initiative_id"]].append(r)
    for iid, its in by_ini.items():
        batch = uuid.uuid4().hex[:12]
        new = record_new(tenant_id, spec["id"], its, source=source, ref=ref, batch_id=batch,
                         alias=alias)
        if not new:
            continue
        out["new"] += len(new)
        out["projects"].append(iid)
        cell = store.resolve_cell(tenant_id, "initiative", iid, "code_ownership")
        targets = [cell.get("A")] + [u for u in cell.get("I") or [] if u != cell.get("A")]
        en, ar, tech = message(new[0]["initiative_name"], f"spec {spec['id']}", new, ref=ref)
        delivered = []
        for uid in [u for u in targets if u]:
            res = await notify.send(tenant_id, store.get_user(uid, tenant_id), en, ar,
                                    kind="touch_alert", initiative_id=iid, tech_suffix=tech)
            delivered.append(notify.record(res))
        _db().execute("UPDATE initiative_touch_alerts SET delivery_json = %s WHERE tenant_id = %s "
                      "AND batch_id = %s", (_json(delivered), tenant_id, batch))
        out["deliveries"] += delivered
        if source == "pr":  # R6.4: another project's spec CHANGED this code → ask the A
            from initiatives import memory  # noqa: PLC0415
            await memory.flag_stale(tenant_id, [x["atlas_key"] for x in new], initiative_id=iid,
                                    reason=f"was changed by another change ({spec['id']})")
        log.info("touch_alert", tenant_id=tenant_id, initiative_id=iid, spec_id=spec["id"],
                 items=len(new), recipients=len(delivered),
                 sent=sum(1 for d in delivered if d.get("sent")),
                 suppressed=sum(1 for d in delivered if d.get("suppressed")))
    return out


def _json(v):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


async def run(job: dict, ctx) -> None:
    """durable_runner entry for job type initiative.touch_check."""
    import asyncio  # noqa: PLC0415
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tenant_id = (p.get("tenant_id") or "").strip()
    if not tenant_id or not flag.is_active(tenant_id):
        log.info("touch_check_skipped", tenant_id=tenant_id)
        return
    exists = _db().fetch_one("SELECT 1 AS x FROM initiative_code_links WHERE tenant_id = %s "
                             "AND project_id = %s LIMIT 1", (tenant_id, p.get("project_id") or ""))
    if not exists:
        return
    if p.get("source") == "plan":  # Phase 3f: planned files (approval-gate hook)
        spec = await asyncio.to_thread(spec_of, tenant_id, {"parent_kind": "spec",
                                                            "parent_id": p.get("spec_id")})
        files, src, ref = list(p.get("files") or []), "plan", "planned change"
    else:
        spec = await asyncio.to_thread(spec_of, tenant_id, p)
        files = await asyncio.to_thread(pr_files, tenant_id, p.get("pr_url") or "")
        src, ref = "pr", p.get("pr_url") or ""
        if files is None:
            files = await asyncio.to_thread(milestone_files, tenant_id,
                                            p.get("milestone_id") or "")
    alias = await asyncio.to_thread(epic_alias, tenant_id, spec.get("id") or "")
    res = await alert(tenant_id=tenant_id, spec=spec, project_id=p.get("project_id") or "",
                      files=files or [], source=src, ref=ref, alias=alias)
    log.info("touch_check_done", tenant_id=tenant_id, spec_id=spec.get("id"),
             files=len(files or []), **{k: v for k, v in res.items() if k != "deliveries"})
