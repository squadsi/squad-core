"""api/initiatives.py — Projects API (Phase 1), tenant-scoped.

  POST /api/initiatives                      create {name, kind, goal?, description?, repos?}
  GET  /api/initiatives                      list (archived hidden; ?archived=1 = only those)
  GET  /api/initiatives/repos                the tenant's repos to pick from
  GET  /api/initiatives/{id}                 one project (+ repos, charter versions)
  POST /api/initiatives/{id}/repos           {repos: [...]} link more repos
  GET  /api/initiatives/{id}/decisions       decision log
  GET  /api/initiatives/{id}/raci            R/A/C/I per decision type
  POST /api/initiatives/{id}/raci            {user, template} assign a fixed template
  POST /api/initiatives/{id}/charter/approve the A approves the pending sheet
  POST /api/initiatives/{id}/charter/reject  {note} the A sends it back
  GET  /api/initiatives/{id}/inventory        latest inventory report (?version=N);
                                             plain audiences get the summary only
  GET  /api/initiatives/{id}/inventory/runs   inventory versions (+ stats)
  POST /api/initiatives/{id}/inventory        (re)run the inventory sweep
  GET  /api/initiatives/{id}/review           the review walk (current topic, pending)
  POST /api/initiatives/{id}/review           {restart?} start / resume the walk
  POST /api/initiatives/{id}/review/reply     {text} one reply → messages
  POST /api/initiatives/{id}/corrections      {item, action, note?} one correction
  GET  /api/initiatives/{id}/corrections      pending (proposed) corrections
  POST /api/initiatives/{id}/corrections/confirm  {ids?, approve} the A decides
  POST /api/initiatives/{id}/review/done      close the review → planning
  GET  /api/initiatives/{id}/code             the project's code map
  GET  /api/initiatives/touching?path=&repo=&key=   which projects own X

Gate: initiatives.flag.user_live(tenant, user) — off (and shadow for users who
are not opted in) answers 404 exactly like an unknown route (R9.2). Every
query is filtered by the caller's tenant (R9.3).
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.auth import require_auth
from observability.logging import get_logger

log = get_logger(__name__)
router = APIRouter(prefix="/api/initiatives", tags=["initiatives"])


class CreateBody(BaseModel):
    name: str
    kind: str = "continuation"
    goal: str = ""
    description: str = ""
    repos: list[str] = []


class ReposBody(BaseModel):
    repos: list[str]


class RaciBody(BaseModel):
    user: str
    template: str
    replace_a: bool = False


class NoteBody(BaseModel):
    note: str = ""


class EditBody(BaseModel):
    name: Optional[str] = None
    goal: Optional[str] = None
    description: Optional[str] = None


class AnswerBody(BaseModel):
    answer: str


class ReviewBody(BaseModel):
    restart: bool = False


class ReplyBody(BaseModel):
    text: str


class CorrectionBody(BaseModel):
    item: str
    action: str
    note: str = ""


class ConfirmBody(BaseModel):
    ids: list[int] = []
    approve: bool = True


def _ctx(user: dict) -> tuple[str, dict]:
    """(tenant_id, member row) or 404 when Projects is not visible."""
    from initiatives import flag, store  # noqa: PLC0415
    tenant_id = (user or {}).get("tenant_id") or ""
    uid = str((user or {}).get("user_id") or "")  # session row: "id" is the SESSION id
    if not tenant_id or not flag.user_live(tenant_id, uid):
        raise HTTPException(status_code=404, detail="Not Found")
    member = store.get_user(uid, tenant_id)
    if not member:
        raise HTTPException(status_code=404, detail="Not Found")
    from security import decision_actor  # noqa: PLC0415 — Phase 6 / 19
    decision_actor.bind_request_owner(member["id"], "portal")   # the user's own request
    return tenant_id, member


def _ini(tenant_id: str, iid: str, *, write: bool = False) -> dict:
    """write=True: a change -> 409 on an archived project (read-only, alembic 101)."""
    from initiatives import store  # noqa: PLC0415
    ini = store.get(tenant_id, iid)
    if not ini:
        raise HTTPException(status_code=404, detail="project not found")
    if write and ini.get("archived_at"):
        raise HTTPException(status_code=409, detail="project_archived")
    return ini


def _bad(e: Exception) -> HTTPException:
    msg = str(e)
    return HTTPException(status_code=403 if msg == "not_accountable" else 400, detail=msg)


@router.post("")
async def create(body: CreateBody, user: dict = Depends(require_auth)) -> dict:
    from initiatives import store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    try:
        ini = store.create(tenant_id=tenant_id, name=body.name, kind=body.kind, creator=member,
                           goal=body.goal, description=body.description, repo_refs=body.repos)
    except store.StoreError as e:
        raise _bad(e) from e
    return {"id": ini["id"], "name": ini["name"], "kind": ini["kind"], "status": ini["status"],
            "repos": ini.get("repos") or []}


@router.get("")
async def list_projects(archived: bool = False,
                        user: dict = Depends(require_auth)) -> list[dict]:
    """Archived projects are hidden; ?archived=1 lists only them (alembic 101)."""
    from initiatives import store  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    if archived:
        return store.list_archived(tenant_id)
    return store.list_for_tenant(tenant_id)


@router.get("/repos")
async def repos(user: dict = Depends(require_auth)) -> list[dict]:
    from initiatives import store  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    return store.tenant_repos(tenant_id)


@router.get("/touching")
async def touching(path: str = "", repo: str = "", key: str = "",
                   user: dict = Depends(require_auth)) -> list[dict]:
    from initiatives import code_map  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    return code_map.projects_touching(tenant_id, path=path, repo=repo, key=key)


@router.get("/{iid}")
async def get_project(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import store  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    ini = _ini(tenant_id, iid)
    cj = ini.get("charter_json") or {}
    kickoff = cj.get("kickoff") or {}
    return {"id": ini["id"], "name": ini["name"], "kind": ini["kind"], "status": ini["status"],
            "goal": ini.get("goal"), "description": ini.get("description"),
            "charter_version": ini.get("charter_version"),
            "charter_versions": cj.get("versions") or [],
            "kickoff_stage": kickoff.get("stage"),
            "repos": store.initiative_repos(tenant_id, iid)}


@router.patch("/{iid}")
async def edit_project(iid: str, body: EditBody, user: dict = Depends(require_auth)) -> dict:
    from initiatives import store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid, write=True)
    if not store.can_edit(tenant_id, iid, member):
        raise HTTPException(status_code=403, detail="not_accountable")
    n = store.update_fields(tenant_id=tenant_id, initiative_id=iid, name=body.name,
                            goal=body.goal, description=body.description)
    return {"updated": bool(n)}


@router.post("/{iid}/decisions/{did}/answer")
async def answer(iid: str, did: int, body: AnswerBody,
                 user: dict = Depends(require_auth)) -> dict:
    from initiatives import store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    dec = store.get_decision(tenant_id, did)
    if dec and dec.get("initiative_id") == iid:
        # 2026-10-26: a question back is answered by Squad, never saved as the answer
        from initiatives import clarify  # noqa: PLC0415
        out = await clarify.clarify_decision_reply(
            tenant_id=tenant_id, ini=ini, dec=dec, text=body.answer, user_id=member["id"],
            lang=_lang_of(member), where="portal_answer")
        if out is not None:
            return {"status": "proposed", "clarify": True, "decision_id": did,
                    "message": out["message"]}
    try:
        return store.answer_question(tenant_id=tenant_id, initiative_id=iid, decision_id=did,
                                     user_id=member["id"], answer=body.answer)
    except store.StoreError as e:
        raise _bad(e) from e


@router.post("/{iid}/repos")
async def add_repos(iid: str, body: ReposBody, user: dict = Depends(require_auth)) -> dict:
    from initiatives import store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid, write=True)
    try:
        linked = store.set_repos(tenant_id=tenant_id, initiative_id=iid, refs=body.repos,
                                 added_by=member["id"])
    except store.StoreError as e:
        raise _bad(e) from e
    return {"linked": linked}


@router.get("/{iid}/decisions")
async def decisions(iid: str, user: dict = Depends(require_auth)) -> list[dict]:
    from initiatives import store  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    _ini(tenant_id, iid)
    return store.list_decisions(tenant_id, iid)


@router.get("/{iid}/raci")
async def get_raci(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import raci, store  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    _ini(tenant_id, iid)
    return {t: store.resolve_cell(tenant_id, "initiative", iid, t) for t in raci.DECISION_TYPES}


@router.post("/{iid}/raci")
async def set_raci(iid: str, body: RaciBody, user: dict = Depends(require_auth)) -> dict:
    from identity.permissions import ROLE_PERMISSIONS  # noqa: PLC0415
    from initiatives import raci, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid, write=True)
    if body.template not in raci.TEMPLATES:
        raise HTTPException(status_code=400, detail="unknown template")
    cell = store.resolve_cell(tenant_id, "initiative", iid, "charter_approval")
    if cell.get("A") != member["id"] and "assign_roles" not in ROLE_PERMISSIONS.get(
            member.get("role") or "", ()):
        raise HTTPException(status_code=403, detail="not_accountable")
    target = store.find_user(tenant_id, body.user)
    if not target:
        raise HTTPException(status_code=404, detail="user not found")
    from initiatives import handoff  # noqa: PLC0415 — Phase 4 (R8.8): logged + brief
    try:
        res = await handoff.assign(tenant_id=tenant_id, ini=_ini(tenant_id, iid, write=True), actor=member,
                                   target=target, template=body.template,
                                   replace_a=body.replace_a, lang=_lang_of(member), source="api")
    except (raci.RaciError, store.StoreError) as e:
        raise _bad(e) from e
    return {"user_id": target["id"], "template": body.template, "notes": res["plan"].notes,
            "decision_id": res.get("decision_id"),
            "brief_sent": bool((res.get("brief") or {}).get("sent"))}


async def _decide(iid: str, user: dict, approve: bool, note: str = "") -> dict:
    from initiatives import approvals, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    pending = store.pending_charter(tenant_id, iid)
    if not pending:
        raise HTTPException(status_code=409, detail="nothing waiting for approval")
    try:
        res = store.decide_charter(tenant_id=tenant_id, initiative_id=iid,
                                   decision_id=pending["id"], user_id=member["id"],
                                   approve=approve, note=note)
    except store.StoreError as e:
        raise _bad(e) from e
    lang = (member.get("lang") or "en")
    await approvals.inform_after(tenant_id=tenant_id, initiative=ini, decision_id=pending["id"],
                                 decider_id=member["id"], approved=approve, lang=lang)
    return {"status": res["status"], "decision_id": res["decision_id"],
            "next_status": res.get("next_status")}


@router.post("/{iid}/charter/approve")
async def approve(iid: str, user: dict = Depends(require_auth)) -> dict:
    return await _decide(iid, user, True)


@router.post("/{iid}/charter/reject")
async def reject(iid: str, body: Optional[NoteBody] = None,
                 user: dict = Depends(require_auth)) -> dict:
    return await _decide(iid, user, False, (body.note if body else ""))


@router.get("/{iid}/inventory")
async def get_inventory(iid: str, version: Optional[int] = None,
                        user: dict = Depends(require_auth)) -> dict:
    from initiatives import inventory_report as rep  # noqa: PLC0415
    from initiatives import inventory_store as istore  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid)
    run = istore.get_run(tenant_id, iid, version)
    if not run or not run.get("report_json"):
        running = istore.running_run(tenant_id, iid)
        raise HTTPException(status_code=404 if not running else 409,
                            detail="inventory running" if running else "no inventory yet")
    report = run["report_json"]
    report.setdefault("initiative_id", iid)
    technical = not is_plain_audience(member)
    out = rep.public_view(report, technical=technical)
    out["text"] = rep.render(report, technical=False, lang=member.get("lang") or "en")
    return out


@router.get("/{iid}/inventory/runs")
async def inventory_runs(iid: str, user: dict = Depends(require_auth)) -> list[dict]:
    from initiatives import inventory_store as istore  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    _ini(tenant_id, iid)
    return istore.list_runs(tenant_id, iid)


@router.post("/{iid}/inventory")
async def run_inventory(iid: str, user: dict = Depends(require_auth)) -> dict:
    from identity.permissions import ROLE_PERMISSIONS  # noqa: PLC0415
    from initiatives import inventory, store  # noqa: PLC0415
    from initiatives import inventory_store as istore  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    if ini.get("kind") != "continuation" or ini.get("status") in ("draft", "kickoff"):
        raise HTTPException(status_code=409, detail="inventory needs an approved continuation project")
    cell = store.resolve_cell(tenant_id, "initiative", iid, "charter_approval")
    if not (cell.get("A") == member["id"]
            or store.user_templates(tenant_id, iid, member["id"]) & {"owner", "lead"}
            or "assign_roles" in ROLE_PERMISSIONS.get(member.get("role") or "", ())):
        raise HTTPException(status_code=403, detail="not_accountable")
    if istore.running_run(tenant_id, iid):
        raise HTTPException(status_code=409, detail="inventory running")
    job = inventory.schedule(tenant_id=tenant_id, initiative_id=iid, trigger="rerun",
                             requested_by=member["id"])
    if not job:
        raise HTTPException(status_code=503, detail="could not enqueue")
    return {"job_id": job.get("id"), "dedup": bool(job.get("_dedup"))}



# ── Phase 2b: second discussion (review), corrections, code map ─────────

def _lang_of(member: dict) -> str:
    return (member.get("lang") or "en")


@router.get("/{iid}/review")
async def get_review(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import corrections, review  # noqa: PLC0415
    from initiatives import review_state as rs  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid)
    st = review.load_state(ini)
    _run, report = corrections.overlaid_report(tenant_id, iid)
    text = rs.render_topic(st, report, technical=review._technical(member)) \
        if st and report else ""
    return {"status": ini.get("status"), "stage": st.get("stage"), "idx": st.get("idx"),
            "topics": len(st.get("topics") or []), "current": text,
            "pending": corrections.pending(tenant_id, iid),
            "review": (report or {}).get("review")}


@router.post("/{iid}/review")
async def start_review(iid: str, body: Optional[ReviewBody] = None,
                       user: dict = Depends(require_auth)) -> dict:
    from initiatives import review  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    return {"messages": review.start(tenant_id=tenant_id, user=member, ini=ini,
                                     lang=_lang_of(member), restart=bool(body and body.restart))}


@router.post("/{iid}/review/reply")
async def review_reply(iid: str, body: ReplyBody, user: dict = Depends(require_auth)) -> dict:
    from initiatives import review  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    if ini.get("status") != "inventory_review":
        raise HTTPException(status_code=409, detail="not in inventory review")
    try:
        msgs = await review.handle(tenant_id=tenant_id, user=member, ini=ini, text=body.text,
                                   lang=_lang_of(member))
    except Exception as e:
        from initiatives import store  # noqa: PLC0415
        if isinstance(e, store.StoreError):
            raise _bad(e) from e
        raise
    return {"messages": msgs}


@router.get("/{iid}/corrections")
async def list_corrections(iid: str, user: dict = Depends(require_auth)) -> list[dict]:
    from initiatives import corrections  # noqa: PLC0415
    tenant_id, _m = _ctx(user)
    _ini(tenant_id, iid)
    return corrections.pending(tenant_id, iid)


@router.post("/{iid}/corrections")
async def add_correction(iid: str, body: CorrectionBody,
                         user: dict = Depends(require_auth)) -> dict:
    from initiatives import corrections, review, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    _run, report = corrections.overlaid_report(tenant_id, iid)
    if not report:
        raise HTTPException(status_code=404, detail="no inventory yet")
    corr, err = review.build_correction(body.item, body.action, body.note, report,
                                        review.load_state(ini))
    if not corr:
        raise HTTPException(status_code=400, detail=err or "bad correction")
    active = corrections.is_accountable(tenant_id, iid, member["id"])
    try:
        ids = corrections.record(tenant_id=tenant_id, initiative_id=iid, corrections=[corr],
                                 actor_id=member["id"], source="review:api", active=active,
                                 report=report)
    except store.StoreError as e:
        raise _bad(e) from e
    if not active:
        await review._ask_a(tenant_id, ini, ids, [corr], _lang_of(member))
    return {"decision_ids": ids, "status": "active" if active else "proposed",
            "correction": corr}


@router.post("/{iid}/corrections/confirm")
async def confirm_corrections(iid: str, body: ConfirmBody,
                              user: dict = Depends(require_auth)) -> dict:
    from initiatives import corrections, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid, write=True)
    _run, report = corrections.overlaid_report(tenant_id, iid)
    try:
        return corrections.decide(tenant_id=tenant_id, initiative_id=iid, user_id=member["id"],
                                  approve=body.approve, decision_ids=body.ids or None,
                                  report=report)
    except store.StoreError as e:
        raise _bad(e) from e


@router.post("/{iid}/review/done")
async def done_review(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import corrections, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid, write=True)
    _run, report = corrections.overlaid_report(tenant_id, iid)
    thr = float(((report or {}).get("summary") or {}).get("threshold") or 0.5)
    try:
        return corrections.finish(tenant_id=tenant_id, initiative_id=iid, user_id=member["id"],
                                  threshold=thr)
    except store.StoreError as e:
        if str(e) == "pending_corrections":
            raise HTTPException(status_code=409, detail="pending corrections") from e
        if str(e) == "focus_undecided":   # 2026-10-29: the key items need a decision each
            raise HTTPException(status_code=409, detail="key items undecided — POST "
                                                        "/review/focus first") from e
        raise _bad(e) from e


class FocusBody(BaseModel):
    decisions: dict = {}


@router.post("/{iid}/review/focus")
async def review_focus(iid: str, body: FocusBody, user: dict = Depends(require_auth)) -> dict:
    """2026-10-29: the explicit decision per key inventory item ({"1": "extend",
    "2": "reuse", "3": "avoid", "4": "ok"}) — the portal's path to the same gate."""
    from initiatives import corrections, inventory_focus, store  # noqa: PLC0415
    from initiatives import review as rv  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    if not corrections.is_accountable(tenant_id, iid, member["id"]):
        raise HTTPException(status_code=403, detail="not accountable")
    state = rv.load_state(ini)
    focus = state.get("focus")
    if not focus:
        _run, report = corrections.overlaid_report(tenant_id, iid)
        focus = inventory_focus.new_focus(report or {})
        state["focus"] = focus
    word = {"ok": "accept", "accept": "accept", "extend": "extend", "reuse": "reuse",
            "avoid": "avoid"}
    parsed = {int(k): word.get(str(v).lower(), "") for k, v in (body.decisions or {}).items()
              if str(k).isdigit() and word.get(str(v).lower())}
    done = inventory_focus.apply(focus, parsed, user_id=member["id"])
    left = inventory_focus.undecided(focus)
    if not left and done:
        inventory_focus.record(tenant_id, iid, focus, member["id"])
    rv.save_state(tenant_id, iid, state)
    return {"decided": done, "undecided": left, "items": focus.get("items") or []}


@router.get("/{iid}/code")
async def code(iid: str, include_rejected: bool = False,
               user: dict = Depends(require_auth)) -> dict:
    from initiatives import code_map  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid)
    rows = code_map.code_list(tenant_id, iid, include_rejected=include_rejected)
    out = {"summary": code_map.code_summary(rows)}
    if not is_plain_audience(member):
        out["items"] = rows
    return out


# ── Phase 3: plan, gates, next goal ─────────────────────────────────────

@router.get("/{iid}/plan")
async def get_plan(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives import plan_store  # noqa: PLC0415
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    _ini(tenant_id, iid)
    gate = plan_store.pending(tenant_id, iid, ("plan_approval",))
    draft = None
    if gate:
        body = gate.get("body_json") or {}
        draft = {"decision_id": gate["id"], "plan": pl.normalize_plan(body.get("plan") or {}),
                 "validation": body.get("validation")}
    ms = plan_store.tree(tenant_id, iid)
    if is_plain_audience(member):
        ms = [{k: m.get(k) for k in ("n", "feature_title", "outcome", "status", "acceptance")}
              for m in ms]
    return {"draft": draft, "milestones": ms}


@router.post("/{iid}/plan")
async def draft_plan(iid: str, body: NoteBody, user: dict = Depends(require_auth)) -> dict:
    import uuid  # noqa: PLC0415

    from initiatives import gates, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    if ini.get("status") != "planning":
        raise HTTPException(status_code=409, detail=f"status {ini.get('status')}")
    cell = store.resolve_cell(tenant_id, "initiative", iid, "plan_approval")
    if cell.get("A") != member["id"] and not store.can_edit(tenant_id, iid, member):
        raise HTTPException(status_code=403, detail="not_accountable")
    job = gates.schedule_plan(tenant_id, iid, requested_by=member["id"], note=body.note,
                              key=uuid.uuid4().hex[:10], trigger="owner")
    return {"job": (job or {}).get("id")}


@router.get("/{iid}/status")
async def status(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import plan as pl  # noqa: PLC0415
    from initiatives import plan_store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid)
    ms = plan_store.tree(tenant_id, iid)
    nxt = plan_store.next_milestone(ms)
    specs = (nxt or {}).get("specs") or []
    done = sum(1 for s in specs if s.get("status") == "merged")
    gate = plan_store.pending(tenant_id, iid)
    lang = _lang_of(member)
    return {"status": ini.get("status"),
            "next_goal": pl.next_goal_text(nxt, done, len(specs), lang),
            "goals_done": sum(1 for m in ms if m["status"] == "complete"), "goals": len(ms),
            "waiting_for": gate["decision_type"] if gate else None}


@router.post("/{iid}/gate/approve")
async def gate_approve(iid: str, user: dict = Depends(require_auth)) -> dict:
    from initiatives import gates, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    try:
        msg = await gates.approve(tenant_id, ini, member, _lang_of(member))
    except store.StoreError as e:
        raise _bad(e) from e
    if msg is None:
        raise HTTPException(status_code=404, detail="nothing is waiting")
    return {"message": msg}


@router.post("/{iid}/gate/change")
async def gate_change(iid: str, body: NoteBody, user: dict = Depends(require_auth)) -> dict:
    from initiatives import gates, store  # noqa: PLC0415
    tenant_id, member = _ctx(user)
    ini = _ini(tenant_id, iid, write=True)
    if not body.note.strip():
        raise HTTPException(status_code=400, detail="note required")
    from commands.handlers.project_clarify import gate_decision  # noqa: PLC0415
    from initiatives import clarify  # noqa: PLC0415
    out = await clarify.clarify_decision_reply(
        tenant_id=tenant_id, ini=ini, dec=gate_decision(tenant_id, iid), text=body.note,
        user_id=member["id"], lang=_lang_of(member), where="portal_change")
    if out is not None:   # 2026-10-26: a question about the plan — answered, nothing redrafted
        return {"message": out["message"], "clarify": True}
    try:
        msg = await gates.change(tenant_id, ini, member, body.note, _lang_of(member))
    except store.StoreError as e:
        raise _bad(e) from e
    if msg is None:
        raise HTTPException(status_code=404, detail="nothing is waiting")
    return {"message": msg}


# ── Phase 4: portal pages API ────────────────
# (customer-portal pages API lives in the hosted product)
