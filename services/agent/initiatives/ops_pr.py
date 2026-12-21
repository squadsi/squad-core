"""initiatives/ops_pr.py — a PR the Squad TEAM opens on a customer repo outside
the step pipeline gets the same checks as a step's PR before it is handed over
(Phase 6 / 21).

2026-10-28 17:34: our design-system remediation PR funnelsfront#7 went to Alex
straight from a script; our local check (ng build + 24 tests) could not see
that it left out admin-colors.generated.css, so every button rendered as bare
text after he merged it.

  * which PRs: author = one of the GitHub logins in SQ_SQUAD_BOT_LOGIN (comma list, e.g.
    "my-squad[bot]"; empty by default = no ops PRs are detected) on a repo linked to a project, NOT produced by a step /
    spec (epic_specs.pr_urls, v2_sessions.pr_url) — detected on the GitHub
    pull_request webhook (opened / reopened / ready_for_review / synchronize)
    and registered (audit ops_pr.registered); ops can also call open_draft().
  * the check (durable job initiative.ops_pr_check, once per head sha):
      - the end-of-goal REAL RUN (initiatives/goal_run.py, Phase 1) of the
        project's latest goal with acceptance criteria, with THIS PR's head in
        place of its repo's default branch (record=False — the goal's own record
        is untouched);
      - the DESIGN CHECK (initiatives/design_check.py, Phase 4) on the PR head
        when the project inherits a parent design system.
    verdict ok = run PASSED (or no runnable goal yet AND the design check ran
    clean) and no design violation. Anything else = not ok.
  * handover: ok → the project's owner(s) get «🔧 PR من فريق Squad … ✅» with the
    run + design result; not ok → the owner is NOT handed the PR, ops is told
    the findings (ops channel), the PR stays as it is (never closed, never
    commented on, never pushed to — ops fix it and the next push re-checks).
    Every result: audit ops_pr.checked.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Optional

from initiatives import threads
from observability.logging import get_logger

log = get_logger(__name__)

JOB = "initiative.ops_pr_check"
REGISTERED = "ops_pr.registered"
CHECKED = "ops_pr.checked"
_PR_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def _db():
    import db  # noqa: PLC0415 — late: tests monkeypatch db
    return db


def enabled() -> bool:
    return True


def bot_logins() -> set:
    raw = os.getenv("SQ_SQUAD_BOT_LOGIN") or ""
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def from_pipeline(pr_url: str) -> bool:
    """Opened by a step / spec → the step's own checks already run on it."""
    url = (pr_url or "").strip()
    if not url:
        return False
    r = _db().fetch_one(
        "SELECT 1 AS hit FROM epic_specs WHERE pr_urls::text LIKE %s "
        "UNION ALL SELECT 1 FROM v2_sessions WHERE pr_url = %s LIMIT 1",
        (f'%"{url}"%', url))
    return bool(r)


def projects_for_repo(repo_full: str) -> list:
    """[(tenant_id, initiative_id, status)] of live projects that change this repo."""
    rows = _db().fetch_all(
        "SELECT DISTINCT ir.tenant_id, ir.initiative_id, i.status FROM initiative_repos ir "
        "JOIN projects p ON p.id = ir.project_id JOIN initiatives i ON i.id = ir.initiative_id "
        "WHERE lower(p.repos::text) LIKE %s AND coalesce(ir.role, 'target') = 'target' "
        "AND i.status NOT IN ('cancelled', 'archived') AND i.archived_at IS NULL",
        (f'%{repo_full.lower()}%',)) or []
    return [(r["tenant_id"], r["initiative_id"], r.get("status") or "") for r in rows]


def is_ops_pr(pr: dict) -> bool:
    """The webhook's pull_request object: our bot, not a step's PR."""
    login = str(((pr or {}).get("user") or {}).get("login") or "").lower()
    return login in bot_logins() and not from_pipeline(str(pr.get("html_url") or ""))


def register(*, tenant_id: str, initiative_id: str, pr_url: str, head_ref: str, head_sha: str,
             opened_by: str = "", reason: str = "", run: bool = True) -> Optional[str]:
    """Record the ops PR and queue its check (once per head sha). Job id or None.
    run=False (a PAUSED project): recorded only — nothing runs while it is paused;
    the PR must not be handed over until it is checked."""
    from job_queue import durable as dq  # noqa: PLC0415
    from security import audit  # noqa: PLC0415
    audit.record(REGISTERED, tenant_id=tenant_id, actor=f"ops:{opened_by or 'github'}"[:200],
                 target=pr_url[:300], project_id=initiative_id, channel="github",
                 details={"head_ref": head_ref, "head_sha": head_sha, "reason": reason[:400],
                          "check": "queued" if run else "held: project paused"})
    if not run:
        log.info("ops_pr_registered_paused", initiative_id=initiative_id, pr=pr_url)
        return None
    sig = hashlib.sha1(f"{pr_url}|{head_sha}".encode()).hexdigest()[:12]
    try:
        job = dq.enqueue(JOB, {"tenant_id": tenant_id, "initiative_id": initiative_id,
                               "pr_url": pr_url, "head_ref": head_ref, "head_sha": head_sha},
                         idempotency_key=f"{JOB}:{sig}", tenant_id=tenant_id, max_attempts=2)
        return (job or {}).get("id")
    except Exception as e:  # noqa: BLE001
        log.warning("ops_pr_enqueue_failed", pr=pr_url, error=str(e)[:200])
        return None


async def on_webhook(payload: dict, *, signed: bool) -> list:
    """GitHub pull_request webhook → register ops PRs. Never raises."""
    try:
        if not signed:
            return []
        if (payload or {}).get("action") not in ("opened", "reopened", "ready_for_review",
                                                 "synchronize"):
            return []
        pr = payload.get("pull_request") or {}
        repo = str((payload.get("repository") or {}).get("full_name") or "")
        if not repo or not is_ops_pr(pr):
            return []
        out = []
        for tid, iid, status in projects_for_repo(repo):
            jid = register(tenant_id=tid, initiative_id=iid, pr_url=str(pr.get("html_url") or ""),
                           head_ref=str((pr.get("head") or {}).get("ref") or ""),
                           head_sha=str((pr.get("head") or {}).get("sha") or ""),
                           opened_by="github-webhook", reason="Squad-authored PR outside a step",
                           run=status != "paused")
            out.append(jid)
        if out:
            log.info("ops_pr_registered", repo=repo, pr=pr.get("number"), projects=len(out))
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("ops_pr_webhook_failed", error=str(e)[:300])
        return []


def latest_goal(tenant_id: str, initiative_id: str) -> Optional[dict]:
    """The project's newest goal that has acceptance criteria (the one a change
    must not break)."""
    from initiatives import plan_store  # noqa: PLC0415
    best = None
    for m in plan_store.tree(tenant_id, initiative_id) or []:
        if not (m.get("acceptance") or []):
            continue
        if m.get("status") in ("active", "complete") or m.get("checkin_state") == "confirmed":
            if best is None or int(m.get("order_idx") or 0) >= int(best.get("order_idx") or 0):
                best = m
    return best


def verdict(run: Optional[dict], design: Optional[dict]) -> tuple:
    """(ok, reasons[])."""
    from initiatives import goal_run  # noqa: PLC0415
    reasons = []
    v = (run or {}).get("verdict")
    if run is None:
        if not design or not design.get("ran"):
            reasons.append("nothing could be run: no goal with acceptance criteria and no "
                           "design check")
    elif v != goal_run.PASSED:
        reasons.append(f"real run {v or 'not run'}: {str((run or {}).get('reason') or '')[:200]}"
                       .rstrip(": "))
    for x in (design or {}).get("violations") or []:
        reasons.append(f"design: {x.get('en') or x.get('check')}")
    if design and design.get("error") and not design.get("violations"):
        reasons.append(f"design check error: {str(design['error'])[:160]}")
    return (not reasons), reasons


async def check(tenant_id: str, ini: dict, pr_url: str, head_ref: str, *, runner=None,
                design_runner=None) -> dict:
    """Run the Phase-1 goal run + Phase-4 design check on the PR head."""
    from initiatives import design_check, design_inherit, design_sources, goal_run  # noqa: PLC0415
    m = _PR_RE.search(pr_url or "")
    repo = m.group(1) if m else ""
    rec: dict = {"pr": pr_url, "repo": repo, "head_ref": head_ref}
    goal = latest_goal(tenant_id, ini["id"])
    run = None
    if goal and repo and head_ref:
        run = await goal_run.run_for_milestone(tenant_id, ini, goal, runner=runner,
                                               heads={repo: head_ref}, record=False)
        rec["goal"] = {"milestone": goal.get("id"), "title": goal.get("title")}
    design = None
    try:
        req = design_inherit.requirement(tenant_id, ini["id"])
        srcs = design_sources.resolve_for(tenant_id, ini["id"], req, ini=ini)
    except Exception as e:  # noqa: BLE001
        log.info("ops_pr_design_sources_failed", error=str(e)[:200])
        srcs = []
    if srcs:
        design = await design_check.check_step(
            tenant_id, ini, {"id": 0, "title": f"ops PR {pr_url}", "pr_urls": [pr_url]}, srcs,
            runner=design_runner)
    ok, reasons = verdict(run, design)
    rec.update(ok=ok, reasons=reasons,
               run={k: (run or {}).get(k) for k in ("verdict", "reason", "run_id", "criteria")}
               if run else None,
               design={k: (design or {}).get(k) for k in ("ok", "ran", "violations", "shots",
                                                         "error", "skipped")} if design else None)
    return rec


def _owners(tenant_id: str, ini: dict) -> list:
    from initiatives import store  # noqa: PLC0415
    ids = []
    try:
        ids = store.resolve_cell(tenant_id, "initiative", ini["id"], "plan_approval").get("A") or []
    except Exception as e:  # noqa: BLE001
        log.info("ops_pr_owner_unresolved", error=str(e)[:160])
    if not ids and ini.get("created_by"):
        ids = [ini["created_by"]]
    return [u for u in (store.get_user(i, tenant_id) for i in ids) if u]


def card_text(rec: dict, name: str, lang: str) -> str:
    ar = (lang or "en").startswith("ar")
    run = rec.get("run") or {}
    des = rec.get("design") or {}
    lines = [("🔧 PR من فريق Squad (مش من خطوة بالمشروع «" + name + "»):") if ar else
             (f"🔧 A PR from the Squad team (not from a step of '{name}'):"), rec.get("pr") or ""]
    if run:
        lines.append(("• التشغيل الفعلي للهدف: " if ar else "• Real run of the goal: ")
                     + str(run.get("verdict")))
    if des:
        lines.append(("• التصميم: " if ar else "• Design: ")
                     + ("✅" if des.get("ok") else "❌") + (" (" + str(len(des.get("violations") or []))
                                                         + ")" if des.get("violations") else ""))
        for s in (des.get("shots") or [])[:3]:
            lines.append("📸 " + s)
    if rec.get("ok"):
        lines.append("✅ نجح بنفس فحوصات الخطوات — جاهز تراجعه وتدمجه." if ar else
                     "✅ Passed the same checks as a step's PR — ready for your review.")
    else:
        lines.append("⛔ ما نجح — ما رح نسلّمك ياه لحتى نصلّحه:" if ar else
                     "⛔ It did not pass — we won't hand it to you until it's fixed:")
        lines += [f"  – {r}" for r in rec.get("reasons") or []][:8]
    return "\n".join(lines)


@threads.scoped(iid_arg="ini", needs_owner=True)   # 2026-10-30: in the project's thread
async def handover(tenant_id: str, ini: dict, rec: dict) -> dict:
    """ok → the owner(s) get the PR with the results; not ok → ops only."""
    from chat import direct  # noqa: PLC0415
    from security import audit  # noqa: PLC0415
    name = ini.get("name") or ini["id"]
    out = {"told_owner": [], "told_ops": False}
    audit.record(CHECKED, tenant_id=tenant_id, actor="system", target=str(rec.get("pr"))[:300],
                 project_id=ini["id"], channel="github",
                 details={"ok": rec.get("ok"), "reasons": rec.get("reasons"), "run": rec.get("run"),
                          "design": rec.get("design"), "head_ref": rec.get("head_ref")})
    if rec.get("ok"):
        for u in _owners(tenant_id, ini):
            lang = direct.lang_of(u)
            r = await direct.send_text(tenant_id, u, card_text(rec, name, "en"),
                                       card_text(rec, name, "ar"), lang=lang, kind="ops_pr")
            if r.get("sent"):
                out["told_owner"].append(u["id"])
    else:
        try:
            from ops_notify import OpsEvent, _send_ops  # noqa: PLC0415
            await _send_ops(OpsEvent(event_type="ops_pr_blocked",
                                     reason=card_text(rec, name, "en")[:1500], tenant_name=name))
            out["told_ops"] = True
        except Exception as e:  # noqa: BLE001
            log.warning("ops_pr_ops_notice_failed", error=str(e)[:200])
    log.info("ops_pr_handover", initiative_id=ini["id"], pr=rec.get("pr"), ok=rec.get("ok"),
             owners=len(out["told_owner"]), ops=out["told_ops"])
    return out


async def run_job(job: dict, ctx) -> None:
    """Durable job initiative.ops_pr_check. Never raises."""
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tid, iid = p.get("tenant_id") or "", p.get("initiative_id") or ""
    try:
        from initiatives import store  # noqa: PLC0415
        ini = store.get(tid, iid) or {}
        if not ini:
            return
        rec = await check(tid, ini, p.get("pr_url") or "", p.get("head_ref") or "")
        await handover(tid, ini, rec)
    except Exception as e:  # noqa: BLE001
        log.warning("ops_pr_check_failed", initiative_id=iid, error=f"{type(e).__name__}: "
                    f"{str(e)[:300]}")


async def open_draft(*, tenant_id: str, initiative_id: str, repo: str, head: str, base: str,
                     title: str, body: str, opened_by: str, http=None) -> dict:
    """For ops: open the PR as a DRAFT and register it — it reaches the owner only
    through handover() once the checks pass."""
    from identity.github_token import get_github_token  # noqa: PLC0415
    if http is None:
        import httpx  # noqa: PLC0415
        http = httpx.AsyncClient(timeout=30)
    tok = get_github_token(tenant_id, repo) or ""
    r = await http.post(f"https://api.github.com/repos/{repo}/pulls",
                        headers={"Authorization": f"Bearer {tok}",
                                 "Accept": "application/vnd.github+json"},
                        json={"title": title, "head": head, "base": base, "draft": True,
                              "body": body + "\n\n_Opened by the Squad team outside a project "
                                             "step — checked like a step's PR before review._"})
    data = r.json() if r.status_code in (200, 201) else {}
    if not data.get("html_url"):
        raise RuntimeError(f"GitHub {r.status_code}")
    jid = register(tenant_id=tenant_id, initiative_id=initiative_id, pr_url=data["html_url"],
                   head_ref=head, head_sha=str((data.get("head") or {}).get("sha") or ""),
                   opened_by=opened_by, reason=title)
    return {"pr": data["html_url"], "job": jid}
