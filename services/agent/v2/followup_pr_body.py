"""v2/followup_pr_body.py — a follow-up that keeps working on the request's OPEN PRs rewrites their bodies for the WHOLE
change.

Owner, 2026-11-25 (spec_79a55c5f7c6e454f continuing request #1902 on acmeapp#153 / acmev1#156,
v2/thread_followup + spec-continue): the follow-up added the coupons page, the coupon reports and VAT as an academy
setting to the SAME two PRs, but before_pr_open kept «title/body untouched» and only commented. The bodies kept
describing the first run: #153 listed 6 of its 19 files, #156 17 of 27 (none of the three new migration files), «What
it changes» named only the checkout fixes, and the stale merge-order / How-to-use text stayed mixed English/Arabic.

Here (default on; "off" = the body is left as it was, only the comment):
  * refresh() re-renders the body of each same-PR follow-up PR from the whole PR: the files from GitHub's PR files
    API (paged, never a step's own list), the steps of the parent request on this PR AND the follow-up's steps (one
    «What changed» with every step), the grounded «How to use» from the whole diff, the owner's original request;
  * every «<!-- sq:<name>:start --> … <!-- sq:<name>:end -->» section of the current body that the new body does
    not carry (db-deploy, draft-hold, merge-plan, journey, visual …) is kept verbatim (keep_marker_blocks) — their
    writers keep updating them in place; the database-deploy section (v2/migration_deploy.pr_body_section) is added
    when it applies;
  * the body is then written through pr_chrome_lang.for_write, and the
    owner summary («ماذا يغيّر / كيف تجرّبه») is made again from the new source (its hash changed).
PURE: keep_marker_blocks / step_ids. I/O: pr_files / refresh. Never raises.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.followup_pr_body")

_OFF = ("0", "off", "false", "no")
_START_RX = re.compile(r"<!-- sq:([a-z0-9][a-z0-9-]*):start -->")
_OWN = ("v2-top", "v2-tech", "v2-dev")      # pr_body_v2's own wrappers: re-rendered, never copied
_GH = "https://api.github.com"
_MAX_PAGES = 30


def enabled(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── PURE ──────────────────────────────────────────────────────────────────────────────────────────────────────
def marker_blocks(body: str) -> dict:
    """PURE. {name: '<!-- sq:name:start -->…<!-- sq:name:end -->'} for every named section, nested ones included
    (pr_body_v2 carries merge-plan inside its technical details and journey / visual inside the developer notes)."""
    out: dict = {}
    b = str(body or "")
    for m in _START_RX.finditer(b):
        name = m.group(1)
        if name in _OWN or name in out:
            continue
        end = f"<!-- sq:{name}:end -->"
        j = b.find(end, m.end())
        if j >= 0:
            out[name] = b[m.start():j + len(end)]
    return out


def keep_marker_blocks(new_body: str, old_body: str, *, drop: tuple = ()) -> str:
    """PURE. new_body + every named section of old_body that new_body does not carry (in their old order)."""
    new = str(new_body or "")
    have = set(marker_blocks(new))
    keep = [blk for name, blk in marker_blocks(old_body).items() if name not in have and name not in drop]
    if not keep:
        return new
    return new.rstrip("\n") + "\n\n" + "\n\n".join(keep) + "\n"


def step_ids(parent_rows: list, own_ids: list) -> list:
    """PURE. The PR's steps in order: the parent request's finished steps on this PR, then the follow-up's own."""
    out: list = []
    for r in parent_rows or []:
        mid = str((r or {}).get("id") or "")
        st = str((r or {}).get("status") or "").lower()
        if mid and mid not in out and st in ("complete", "completed", "done", ""):
            out.append(mid)
    for mid in own_ids or []:
        if mid and str(mid) not in out:
            out.append(str(mid))
    return out


# ── I/O ───────────────────────────────────────────────────────────────────────────────────────────────────────
async def pr_files(repo_full: str, number: int, token: str, *, get: Optional[Callable] = None) -> list:
    """Every file of the PR from GitHub's PR files API ([{filename, status, additions, deletions, patch}]), paged.
    [] on failure (the caller then keeps the executor list)."""
    if not (repo_full and number and token):
        return []
    try:
        if get is None:
            from pr_lifecycle.pr import _gh_get as get  # noqa: PLC0415
        out: list = []
        for page in range(1, _MAX_PAGES + 1):
            data = await get(f"{_GH}/repos/{repo_full}/pulls/{int(number)}/files?per_page=100&page={page}", token)
            rows = [f for f in (data or []) if isinstance(f, dict) and f.get("filename")]
            out += [{"filename": str(f["filename"]), "status": str(f.get("status") or ""),
                     "additions": int(f.get("additions") or 0), "deletions": int(f.get("deletions") or 0),
                     "patch": f.get("patch") or ""} for f in rows]
            if len(rows) < 100:
                break
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.files_failed", repo=repo_full, error=type(e).__name__)
        return []


def parent_rows(session: dict, project_id: str, pr_url: str, *, fetch: Optional[Callable] = None) -> list:
    """The milestones already on this PR (the parent request's, and any earlier follow-up's), oldest first."""
    try:
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        fu = _tfu.of_session(session)
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_all
        return fetch("SELECT id, status FROM milestones WHERE (lower(rtrim(pr_url, '/')) = lower(rtrim(%s, '/')) "
                     "OR (session_id = %s AND project_id = %s)) AND session_id <> %s ORDER BY added_at",
                     (pr_url, fu.get("parent_session_id") or "", project_id, session.get("id") or "")) or []
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.parent_rows_failed", error=type(e).__name__)
        return []


def db_deploy_section(session: dict, pr_url: str, lang: str) -> str:
    """Lane A's database-deploy section for this PR ('' when not applicable / not available)."""
    try:
        from v2 import migration_deploy as _md  # noqa: PLC0415
    except ImportError as e:
        _log.debug("followup_pr_body.db_deploy_unavailable", error=type(e).__name__)
        return ""
    try:
        from v2.spec import list_specs_for_session  # noqa: PLC0415
        specs = list_specs_for_session(str(session.get("id") or "")) or []
        an = (specs[0] if specs else {}).get("analysis") or {}
        if isinstance(an, str):
            import json  # noqa: PLC0415
            an = json.loads(an)
        return str(_md.pr_body_section(an if isinstance(an, dict) else {}, pr_url, lang) or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.db_deploy_failed", error=type(e).__name__)
        return ""


async def refresh(*, session: dict, project_id: str, repo_full: str, number: int, pr_url: str, token: str,
                  own_ids: list, build_body: Callable, lang: str = "", get: Optional[Callable] = None,
                  patch: Optional[Callable] = None, rows: Optional[list] = None,
                  after: Optional[Callable] = None) -> bool:
    """Rewrite the follow-up PR's body for the whole PR (see the module doc). build_body(ids, files) → the legacy
    body (spec_pipeline's own renderer). Returns True when the body was written. Never raises."""
    try:
        tid = str((session or {}).get("tenant_id") or "")
        if not enabled(tid) or not (repo_full and number and token):
            return False
        if get is None:
            from pr_lifecycle.pr import _gh_get as get  # noqa: PLC0415
        if patch is None:
            from pr_lifecycle.pr import _gh_patch as patch  # noqa: PLC0415
        api = f"{_GH}/repos/{repo_full}/pulls/{int(number)}"
        pr = await get(api, token) or {}
        if pr.get("merged") or pr.get("state") not in (None, "open"):
            return False
        files = await pr_files(repo_full, number, token, get=get)
        if not files:
            return False
        ids = step_ids(rows if rows is not None else parent_rows(session, project_id, pr_url), own_ids)
        body = str(await build_body(ids, files) or "")
        if not body.strip():
            return False
        old = str(pr.get("body") or "")
        sec = db_deploy_section(session, pr_url, lang)
        if sec and "<!-- sq:db-deploy:start -->" not in body:
            body = body.rstrip("\n") + "\n\n" + sec.strip("\n") + "\n"
        body = keep_marker_blocks(body, old)
        try:
            import asyncio  # noqa: PLC0415

            from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415 — MSA chrome + pr-body-v2 layout
            body = await asyncio.to_thread(_pcl.for_write, body, lang, tid, pr_url)
        except Exception as e:  # noqa: BLE001
            _log.warning("followup_pr_body.for_write_failed", error=type(e).__name__)
        if body.strip() == old.strip():
            return False
        status, _ = await patch(api, token, {"body": body})
        ok = int(status or 500) < 300
        _log.info("followup_pr_body.refreshed", pr=f"{repo_full}#{number}", ok=ok, files=len(files), steps=len(ids))
        if ok and after is not None:
            await after(pr_url)
        return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.refresh_failed", pr=str(pr_url)[-60:], error=type(e).__name__)
        return False


async def summarize_again(pr_url: str) -> None:
    """The owner summary made again from the refreshed body."""
    try:
        import asyncio  # noqa: PLC0415

        from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
        if _pbv2.enabled():
            await asyncio.to_thread(_pbv2.rerender, pr_url)
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.summary_failed", error=type(e).__name__)


def own_ids(session: dict, project_id: str, *, fetch: Optional[Callable] = None) -> list:
    """The follow-up's own steps on this project (not failed / cancelled / skipped), oldest first."""
    try:
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_all
        rows = fetch("SELECT id, status FROM milestones WHERE session_id = %s AND project_id = %s ORDER BY added_at",
                     (session.get("id") or "", project_id)) or []
        return [str(r["id"]) for r in rows if r.get("id")
                and str(r.get("status") or "").lower() not in ("failed", "cancelled", "skipped")]
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.own_ids_failed", error=type(e).__name__)
        return []


def _spec_title(session: dict, fallback: str) -> str:
    try:
        from v2.spec import list_specs_for_session  # noqa: PLC0415
        specs = list_specs_for_session(str(session.get("id") or "")) or []
        return str((specs[0] if specs else {}).get("title") or fallback or "")[:70]
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_pr_body.title_failed", error=type(e).__name__)
        return fallback


def builder(session: dict, project_id: str, repo_full: str, branch: str, token: str, title: str) -> Callable:
    """build_body(ids, files) with spec_pipeline's own renderer (the same body a new PR gets), for the whole PR."""
    async def _build(ids: list, files: list) -> str:
        from pr_lifecycle import render_pr_body  # noqa: PLC0415
        from security import superadmin_deploy as _sa  # noqa: PLC0415
        from v2 import product_register as _preg  # noqa: PLC0415
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        from v2.orchestration import coverage_honesty as _cov  # noqa: PLC0415
        from v2.orchestration import followups_honesty as _fuh  # noqa: PLC0415
        from v2.orchestration import pr_how_to_use as _hwu  # noqa: PLC0415
        from v2.orchestration import spec_pipeline as _sp  # noqa: PLC0415
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        names = [str(f.get("filename") or "") for f in files if f.get("filename")]
        summary = _fuh.append_pr_section(_cov.append_pr_section(
            _sp._milestone_technical_brief(ids, actual_files_changed=names), session), session)
        req_name, own_task = _sp._pr_provenance(session, ids)
        parent: dict = {}
        pid = _tfu.of_session(session).get("parent_session_id")
        if pid:
            try:
                import db  # noqa: PLC0415
                parent = db.get_v2_session_by_id(pid) or {}
            except Exception as e:  # noqa: BLE001
                _log.warning("followup_pr_body.parent_failed", error=type(e).__name__)
        orig = _sp._pr_provenance(parent, ids)[1] if parent else ""
        body = render_pr_body(
            spec_title=title, spec_id=str(session.get("id") or ""), change_summary=summary,
            requested_by_name=req_name, original_task=orig or own_task,
            todos=[{"index": 0, "title": title, "files_changed": len(names), "commits": 1, "status": "approved"}],
            final=True, build_verified=_sg.build_green_for_session(session, project_id),
            how_to_use=await _hwu.section_for_pr(session=session, repo_full=repo_full, branch=branch, token=token,
                                                 files=files, milestone_ids=ids))
        body = _sa.prepend_warning(body, _sa.pr_warning_for_session(session, names))
        return _preg.append_pr_note(body, files, str(session.get("tenant_id") or ""))
    return _build


async def refresh_for_followup(session: dict, *, project_id: str, repo_full: str, branch: str, token: str,
                               pr_url: str, number: int, title: str = "") -> bool:
    """thread_followup.before_pr_open: the follow-up's commits reached the request's open PR → its body is
    re-rendered for the whole PR. Never raises."""
    try:
        if not enabled(str((session or {}).get("tenant_id") or "")):
            return False
        from v2 import closed_note_i18n as _cni  # noqa: PLC0415
        t = _spec_title(session, title)
        return await refresh(session=session, project_id=project_id, repo_full=repo_full, number=number,
                             pr_url=pr_url, token=token, own_ids=own_ids(session, project_id),
                             build_body=builder(session, project_id, repo_full, branch, token, t),
                             lang=_cni.stored_lang(session), after=summarize_again)
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_body.followup_failed", error=type(e).__name__)
        return False


__all__ = ["builder", "db_deploy_section", "enabled", "own_ids", "refresh_for_followup", "keep_marker_blocks", "marker_blocks", "parent_rows", "pr_files",
           "refresh", "step_ids", "summarize_again"]
