"""v2/followup_pr_reads.py — a same-PR thread follow-up reads, plans and commits
on the OPEN PR's branch (F2, Alex-approved 2026-11-08 08:58 UTC).

Forensic (Example v1API#416 → follow-up session 6b658ea4, spec S-DGHRAZ): the
customer pasted the CI compile error of PR #416. Discovery, diagnosis and both
planner tiers read the BASE clone (main), where APIService.cs:25827 is an
unrelated line and the PR's Tap code does not exist → BLOCKED twice → "couldn't
find a concrete change". Replaying the same planner on the PR head produced a
concrete plan at APIService.cs:25827.

For a session whose data.followup has a project in mode same_pr (the parent PR
is still open), (off | shadow | on, default on):
  * the v2 step state's branches_per_project is SEEDED with [project, PR branch]
    (spec_pipeline_v2), so the executor continues that branch (base = the PR
    branch) and the finalize keeps the SAME PR (thread_followup.before_pr_open);
  * discovery / diagnosis / planner reads of that project serve origin/<PR
    branch> (workspace/read_ref.py) — never the base clone;
  * the planner context starts with ONE short "this request continues PR #N —
    files this PR changed" block (from the PR's metadata), sized to survive the
    16k head clip.
shadow → one ``followup_pr_head_reads`` log line saying what would be read,
nothing changes. off → nothing. A session without data.followup (every
non-follow-up spec) → every helper returns the identity / "" → unchanged.
Never raises.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.followup_pr_reads")

MODES = ("off", "shadow", "on")
DEFAULT_MODE = "on"
_MAX_FILES = 40
_MAX_BLOCK = 2400
# The planner's "continues PR #N" block for the current planning scope; prepended
# by unified.run_unified_analysis next to the (never clipped) attachments block.
_BLOCK: ContextVar[str] = ContextVar("sq_followup_pr_block", default="")


def mode(tenant_id: str = "") -> str:
    m = "on"
    if m in ("0", "false", "no", "off"):
        return "off"
    if m in ("1", "true", "yes"):
        return "on"
    return m if m in MODES else DEFAULT_MODE


def _tenant(session: Optional[dict]) -> str:
    return str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""


def _followup_session(session: Optional[dict], sid: str = "") -> Optional[dict]:
    """The session carrying data.followup: the dict itself, else the pending
    follow-up of the current request, else (only when `sid` is passed — discovery,
    whose session dict may predate the stamp) the DB row. None = not a follow-up."""
    from v2 import thread_followup as _tfu  # noqa: PLC0415
    if _tfu.of_session(session):
        return session
    pend = _tfu.current()
    if pend and pend.get("parent_session_id"):
        return {"data": {"followup": pend}, "tenant_id": _tenant(session)}
    if sid:
        try:
            import db  # noqa: PLC0415
            row = db.get_v2_session_by_id(sid)
            if _tfu.of_session(row):
                return row
        except Exception as e:  # noqa: BLE001
            _log.debug("followup_pr_reads_session_fetch_failed", error=str(e)[:120])
    return None


def pr_branches(session: Optional[dict], project_ids: Optional[list] = None, *, sid: str = "",
                repos_of: Optional[Callable] = None) -> dict:
    """{project_id: {branch, number, pr_url, …}} — the open parent PRs this
    follow-up continues ({} = not a same-PR follow-up). Never raises."""
    try:
        s = _followup_session(session, sid)
        if not s:
            return {}
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        return _tfu.same_pr_branches(s, list(project_ids or []), repos_of=repos_of)
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_reads_lookup_failed", error=str(e)[:160])
        return {}


def _shadow_log(where: str, session: Optional[dict], prs: dict, m: str) -> None:
    _log.info("followup_pr_head_reads", where=where, mode=m,
              sid=str((session or {}).get("id") or "")[:12] if isinstance(session, dict) else "",
              tenant_id=_tenant(session),
              projects=",".join(sorted(prs))[:200],
              branches=",".join(str(v.get("branch") or "") for v in prs.values())[:300],
              enforced=(m == "on"))


# ── (a) seed the step's branch list ──────────────────────────────────────
def seed_branches(session: Optional[dict], branches: Optional[dict],
                  project_ids: Optional[list] = None, *, where: str = "seed") -> dict:
    """branches_per_project (dict form) with each open-PR project's branch filled
    in when the step has no branch for it yet. Identity otherwise. Never raises."""
    out = dict(branches or {})
    try:
        m = mode(_tenant(session))
        if m == "off":
            return out
        prs = pr_branches(session, project_ids)
        if not prs:
            return out
        if m == "shadow":
            _shadow_log(where, session, prs, m)
            return out
        seeded = []
        for pid, p in prs.items():
            if not out.get(pid) and p.get("branch"):
                out[pid] = str(p["branch"])
                seeded.append(pid)
        if seeded:
            _log.info("followup_pr_branch_seeded", where=where, projects=",".join(seeded)[:200],
                      branches=",".join(out[p] for p in seeded)[:300])
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_seed_failed", error=str(e)[:160])
    return out


def seed_v2(session: Optional[dict], v2: Optional[dict], where: str = "seed") -> dict:
    """The v2 blob's branches_per_project (dict form), seeded (identity otherwise)."""
    v2 = v2 if isinstance(v2, dict) else {}
    branches: dict = {}
    for pr in v2.get("branches_per_project") or []:
        if isinstance(pr, (list, tuple)) and len(pr) >= 2:
            branches[str(pr[0])] = str(pr[1] or "")
    pids = [str(p[0]) for p in v2.get("last_touch_per_project") or [] if isinstance(p, (list, tuple)) and p]
    return seed_branches(session, branches, pids, where=where)


def seed_pairs(session: Optional[dict], pairs: Optional[list],
               project_ids: Optional[list] = None) -> list:
    """List-of-[pid, branch] form of seed_branches (the v2 on-wire shape)."""
    base: dict = {}
    for pr in pairs or []:
        if isinstance(pr, (list, tuple)) and len(pr) >= 2:
            base[str(pr[0])] = str(pr[1] or "")
    seeded = seed_branches(session, base, project_ids, where="v2_init")
    if seeded == base:
        return list(pairs or [])
    return [[k, v] for k, v in seeded.items()]


# ── (b) read scope ───────────────────────────────────────────────────────
def scope_refs(session: Optional[dict], project_ids: Optional[list] = None, *, sid: str = "",
               where: str = "read") -> dict:
    """{project_id: branch} for read_ref_scope ({} when off/shadow/not a follow-up)."""
    try:
        m = mode(_tenant(session))
        if m == "off":
            return {}
        prs = pr_branches(session, project_ids, sid=sid)
        if not prs:
            return {}
        _shadow_log(where, session, prs, m)
        if m != "on":
            return {}
        return {pid: str(p["branch"]) for pid, p in prs.items() if p.get("branch")}
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_scope_failed", error=str(e)[:160])
        return {}


def in_scope() -> bool:
    try:
        from workspace.read_ref import current_read_refs  # noqa: PLC0415
        return bool(current_read_refs())
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_pr_in_scope_failed", error=str(e)[:120])
        return False


@contextmanager
def read_scope(refs: Optional[dict]):
    """workspace.local_repo.read_ref_scope, tolerant of an import failure."""
    try:
        from workspace.read_ref import read_ref_scope  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_scope_import_failed", error=str(e)[:120])
        yield
        return
    with read_ref_scope(refs or {}):
        yield


# ── (c) "files this PR changed" block ────────────────────────────────────
def _pr_files_api(pr_url: str, *, token_for: Optional[Callable] = None,
                  http_get: Optional[Callable] = None) -> Optional[list]:
    """[(path, status, additions, deletions)] from the PR's metadata; None = unreadable."""
    from v2.orchestration.success_gate import parse_pr  # noqa: PLC0415
    parsed = parse_pr(pr_url)
    if not parsed:
        return None
    repo, num = parsed
    if token_for is None:
        from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
    if http_get is None:
        import httpx  # noqa: PLC0415

        def http_get(url, headers):
            return httpx.get(url, headers=headers, timeout=20).json()
    tok = token_for(repo) or ""
    if not tok:
        return None
    hdr = {"Accept": "application/vnd.github+json", "Authorization": "token " + tok}
    out: list = []
    for page in (1, 2, 3):
        rows = http_get(f"https://api.github.com/repos/{repo}/pulls/{num}/files?per_page=100&page={page}",
                        hdr)
        if not isinstance(rows, list):
            return out or None
        for f in rows:
            if isinstance(f, dict) and f.get("filename"):
                out.append((str(f["filename"]), str(f.get("status") or ""),
                            int(f.get("additions") or 0), int(f.get("deletions") or 0)))
        if len(rows) < 100:
            break
    return out


def render_pr_block(number: int, branch: str, files: list) -> str:
    """PURE. The planner block; capped at _MAX_BLOCK chars."""
    head = (f"## This request continues open pull request #{number} (branch `{branch}`)\n"
            "The customer replied in the thread of that PR. Your read tools (read_file / "
            "search_codebase / list_directory) already read THAT branch — the PR's code is "
            "what you see, not the base branch. Plan the change on this branch; it is "
            "committed to the same pull request.")
    if not files:
        return head
    lines = [head, f"Files this PR changed ({len(files)}):"]
    for path, status, add, dele in files[:_MAX_FILES]:
        lines.append(f"- `{path}` ({status or 'modified'}, +{add}/-{dele})")
    if len(files) > _MAX_FILES:
        lines.append(f"- … and {len(files) - _MAX_FILES} more")
    out = "\n".join(lines)
    return out if len(out) <= _MAX_BLOCK else out[:_MAX_BLOCK - 2].rsplit("\n", 1)[0] + "\n…"


async def pr_block(session: Optional[dict], project_id: str, *,
                   files_of: Optional[Callable] = None) -> str:
    """The block for this milestone's project ('' = not a same-PR follow-up /
    flag not on). Never raises."""
    try:
        if not project_id or mode(_tenant(session)) != "on":
            return ""
        p = pr_branches(session, [project_id]).get(project_id) or {}
        if not p.get("branch"):
            return ""
        import asyncio  # noqa: PLC0415
        files = None
        try:
            files = await asyncio.wait_for(asyncio.to_thread(files_of or _pr_files_api,
                                                             str(p.get("pr_url") or "")), 25)
        except Exception as e:  # noqa: BLE001
            _log.warning("followup_pr_files_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        block = render_pr_block(int(p.get("number") or 0), str(p["branch"]), files or [])
        _log.info("followup_pr_block", project=project_id[:20], pr=int(p.get("number") or 0),
                  files=len(files or []), chars=len(block))
        return block
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_pr_block_failed", error=str(e)[:160])
        return ""


def current_block() -> str:
    """The planner PR block of the current scope + newline, '' outside one."""
    b = _BLOCK.get()
    return f"{b}\n" if b else ""


async def scoped(coro: Any, session: Optional[dict], project_ids: Optional[list], *, sid: str = "",
                 where: str = "planner") -> Any:
    """Await `coro` inside the same-PR follow-up read scope (planner: plus the PR
    block). Not a follow-up / flag off / already in a scope → just `await coro`."""
    refs = {} if in_scope() else scope_refs(session, project_ids, sid=sid, where=where)
    if not refs:
        return await coro
    block = await pr_block(session, next(iter(refs))) if where == "planner" else ""
    tok = _BLOCK.set(block)
    try:
        with read_scope(refs):
            return await coro
    finally:
        _BLOCK.reset(tok)


def prepend(context: str, block: str) -> str:
    """PURE. The block goes FIRST so the planner's 16k head clip keeps it."""
    return f"{block}\n\n{context}" if block else context


__all__ = ["mode", "pr_branches", "seed_branches", "seed_v2", "seed_pairs", "scope_refs",
           "in_scope", "read_scope", "render_pr_block", "pr_block", "prepend", "scoped", "current_block"]
